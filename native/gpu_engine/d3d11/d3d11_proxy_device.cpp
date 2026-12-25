#include "d3d11_proxy_device.h"

#include "d3d11_proxy_context.h"
#include "d3d11_safe_mem.h"

#include <d3d11_4.h>
#include <dxgi1_5.h>
#include <dxgi1_6.h>

#include <atomic>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>
#include <system_error>
#include <unordered_map>
#include <vector>

namespace perfcattle {
namespace {

/* Slot counts of each interface level (from the Windows SDK vtable layouts).
 * The runtime object's vtable is sized for the highest interface level it
 * supports, which is determined per object via QueryInterface rather than
 * assuming the newest interface is always present. */
constexpr size_t kDeviceBaseVtableSlots = 43u;
constexpr size_t kSwapChainBaseVtableSlots = 18u;

const InterfaceVtableLevel kDeviceLevels[] = {
    {"ID3D11Device5", IID_ID3D11Device5, 69u},
    {"ID3D11Device4", IID_ID3D11Device4, 67u},
    {"ID3D11Device3", IID_ID3D11Device3, 65u},
    {"ID3D11Device2", IID_ID3D11Device2, 54u},
    {"ID3D11Device1", IID_ID3D11Device1, 50u},
    {"ID3D11Device", IID_ID3D11Device, 43u},
};

const InterfaceVtableLevel kSwapChainLevels[] = {
    {"IDXGISwapChain4", IID_IDXGISwapChain4, 41u},
    {"IDXGISwapChain3", IID_IDXGISwapChain3, 40u},
    {"IDXGISwapChain2", IID_IDXGISwapChain2, 36u},
    {"IDXGISwapChain1", IID_IDXGISwapChain1, 29u},
    {"IDXGISwapChain", IID_IDXGISwapChain, 18u},
};

constexpr size_t kFactoryBaseVtableSlots = 12u;
const InterfaceVtableLevel kFactoryLevels[] = {
    {"IDXGIFactory7", IID_IDXGIFactory7, 32u},
    {"IDXGIFactory6", IID_IDXGIFactory6, 30u},
    {"IDXGIFactory5", IID_IDXGIFactory5, 29u},
    {"IDXGIFactory4", IID_IDXGIFactory4, 28u},
    {"IDXGIFactory3", IID_IDXGIFactory3, 26u},
    {"IDXGIFactory2", IID_IDXGIFactory2, 25u},
    {"IDXGIFactory1", IID_IDXGIFactory1, 14u},
    {"IDXGIFactory", IID_IDXGIFactory, 12u},
};

constexpr size_t kSlotCreateBuffer = 3u;
constexpr size_t kSlotCreateTexture2D = 5u;
constexpr size_t kSlotCreateShaderResourceView = 7u;
constexpr size_t kSlotCreateRenderTargetView = 9u;
constexpr size_t kSlotCreateDepthStencilView = 10u;
constexpr size_t kSlotCreateInputLayout = 11u;
constexpr size_t kSlotCreateVertexShader = 12u;
constexpr size_t kSlotCreatePixelShader = 15u;
constexpr size_t kSlotCreateComputeShader = 18u;
constexpr size_t kSlotGetImmediateContext = 40u;

constexpr size_t kSlotSwapChainPresent = 8u;
constexpr size_t kSlotFactoryCreateSwapChain = 10u;
constexpr size_t kSlotFactoryCreateSwapChainForHwnd = 15u;
constexpr size_t kSlotFactoryCreateSwapChainForComposition = 24u;

std::mutex g_install_mutex;
std::mutex g_vtable_mutex;
std::mutex g_teardown_warning_mutex;
std::vector<std::string> g_teardown_warnings;
std::atomic<bool> g_hooks_enabled{true};
thread_local int g_internal_call_depth = 0;

template <typename T>
struct ComDeleter {
  void operator()(T* pointer) const noexcept {
    if (pointer != nullptr) {
      pointer->Release();
    }
  }
};
template <typename T>
using ComPtr = std::unique_ptr<T, ComDeleter<T>>;

struct VtablePatch {
  void** hooked_vtable = nullptr;
  void* original_vtable = nullptr;
};

std::unordered_map<const void*, VtablePatch> g_patched_vtables;

uint64_t pointer_key(const void* pointer) {
  return static_cast<uint64_t>(reinterpret_cast<uintptr_t>(pointer));
}

std::string pointer_text(const void* pointer) {
  char buffer[32];
  std::snprintf(buffer, sizeof(buffer), "0x%llx",
                static_cast<unsigned long long>(
                    reinterpret_cast<uintptr_t>(pointer)));
  return std::string(buffer);
}

void record_teardown_warning_internal(const std::string& warning) {
  std::lock_guard<std::mutex> lock(g_teardown_warning_mutex);
  g_teardown_warnings.push_back(warning);
}

using CreateBufferFn = HRESULT(STDMETHODCALLTYPE*)(ID3D11Device*,
                                                   const D3D11_BUFFER_DESC*,
                                                   const D3D11_SUBRESOURCE_DATA*,
                                                   ID3D11Buffer**);
using CreateTexture2DFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, const D3D11_TEXTURE2D_DESC*, const D3D11_SUBRESOURCE_DATA*,
    ID3D11Texture2D**);
using CreateShaderResourceViewFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, ID3D11Resource*, const D3D11_SHADER_RESOURCE_VIEW_DESC*,
    ID3D11ShaderResourceView**);
using CreateRenderTargetViewFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, ID3D11Resource*, const D3D11_RENDER_TARGET_VIEW_DESC*,
    ID3D11RenderTargetView**);
using CreateDepthStencilViewFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, ID3D11Resource*, const D3D11_DEPTH_STENCIL_VIEW_DESC*,
    ID3D11DepthStencilView**);
using CreateInputLayoutFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, const D3D11_INPUT_ELEMENT_DESC*, UINT, const void*, SIZE_T,
    ID3D11InputLayout**);
using CreateVertexShaderFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, const void*, SIZE_T, ID3D11ClassLinkage*,
    ID3D11VertexShader**);
using CreatePixelShaderFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, const void*, SIZE_T, ID3D11ClassLinkage*,
    ID3D11PixelShader**);
using CreateComputeShaderFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D11Device*, const void*, SIZE_T, ID3D11ClassLinkage*,
    ID3D11ComputeShader**);
using GetImmediateContextFn = void(STDMETHODCALLTYPE*)(ID3D11Device*,
                                                       ID3D11DeviceContext**);
using SwapChainPresentFn = HRESULT(STDMETHODCALLTYPE*)(IDXGISwapChain*, UINT,
                                                       UINT);
using FactoryCreateSwapChainFn = HRESULT(STDMETHODCALLTYPE*)(
    IDXGIFactory*, IUnknown*, DXGI_SWAP_CHAIN_DESC*, IDXGISwapChain**);
using FactoryCreateSwapChainForHwndFn = HRESULT(STDMETHODCALLTYPE*)(
    IDXGIFactory2*, IUnknown*, HWND, const DXGI_SWAP_CHAIN_DESC1*,
    const DXGI_SWAP_CHAIN_FULLSCREEN_DESC*, IDXGIOutput*, IDXGISwapChain1**);
using FactoryCreateSwapChainForCompositionFn = HRESULT(STDMETHODCALLTYPE*)(
    IDXGIFactory2*, IUnknown*, const DXGI_SWAP_CHAIN_DESC1*, IDXGIOutput*,
    IDXGISwapChain1**);

CreateBufferFn g_orig_create_buffer = nullptr;
CreateTexture2DFn g_orig_create_texture2d = nullptr;
CreateShaderResourceViewFn g_orig_create_srv = nullptr;
CreateRenderTargetViewFn g_orig_create_rtv = nullptr;
CreateDepthStencilViewFn g_orig_create_dsv = nullptr;
CreateInputLayoutFn g_orig_create_input_layout = nullptr;
CreateVertexShaderFn g_orig_create_vertex_shader = nullptr;
CreatePixelShaderFn g_orig_create_pixel_shader = nullptr;
CreateComputeShaderFn g_orig_create_compute_shader = nullptr;
GetImmediateContextFn g_orig_get_immediate_context = nullptr;
SwapChainPresentFn g_orig_swapchain_present = nullptr;
FactoryCreateSwapChainFn g_orig_factory_create_swapchain = nullptr;
FactoryCreateSwapChainForHwndFn g_orig_factory_create_swapchain_for_hwnd =
    nullptr;
FactoryCreateSwapChainForCompositionFn
    g_orig_factory_create_swapchain_for_composition = nullptr;

UINT view_dimension_enum(const D3D11_RENDER_TARGET_VIEW_DESC& desc) {
  return static_cast<UINT>(desc.ViewDimension);
}

UINT view_dimension_enum(const D3D11_DEPTH_STENCIL_VIEW_DESC& desc) {
  return static_cast<UINT>(desc.ViewDimension);
}

UINT view_dimension_enum(const D3D11_SHADER_RESOURCE_VIEW_DESC& desc) {
  return static_cast<UINT>(desc.ViewDimension);
}

void fill_texture_descriptor(ResourceRecord& record,
                             const D3D11_TEXTURE2D_DESC& desc) {
  record.width = desc.Width;
  record.height = desc.Height;
  record.depth = 1u;
  record.format = dxgi_format_name(desc.Format);
  record.details = nlohmann::json::object();
  record.details["format_code"] = static_cast<uint32_t>(desc.Format);
  record.details["mip_levels"] = desc.MipLevels;
  record.details["array_size"] = desc.ArraySize;
  record.details["sample_count"] = desc.SampleDesc.Count;
  record.details["sample_quality"] = desc.SampleDesc.Quality;
  record.details["usage"] = desc.Usage;
  record.details["bind_flags"] = desc.BindFlags;
  record.details["cpu_access_flags"] = desc.CPUAccessFlags;
  record.details["misc_flags"] = desc.MiscFlags;
}

void fill_buffer_descriptor(ResourceRecord& record,
                            const D3D11_BUFFER_DESC& desc) {
  record.length = desc.ByteWidth;
  record.stride = desc.StructureByteStride;
  record.details = nlohmann::json::object();
  record.details["usage"] = desc.Usage;
  record.details["bind_flags"] = desc.BindFlags;
  record.details["cpu_access_flags"] = desc.CPUAccessFlags;
  record.details["misc_flags"] = desc.MiscFlags;
}

ResourceRecord make_texture_record(const D3D11_TEXTURE2D_DESC& desc) {
  ResourceRecord record;
  record.kind = "texture2d";
  fill_texture_descriptor(record, desc);
  return record;
}

ResourceRecord make_buffer_record(const D3D11_BUFFER_DESC& desc) {
  ResourceRecord record;
  record.kind = "buffer";
  fill_buffer_descriptor(record, desc);
  return record;
}

void record_created_rtv(ID3D11RenderTargetView* view, ID3D11Resource* resource) {
  if (view == nullptr) {
    return;
  }
  D3D11_RENDER_TARGET_VIEW_DESC view_desc{};
  view->GetDesc(&view_desc);
  ResourceRecord record;
  record.kind = "rtv";
  record.format = dxgi_format_name(view_desc.Format);
  const uint32_t resource_id = ensure_resource_for(resource);
  if (resource != nullptr) {
    ID3D11Texture2D* texture = nullptr;
    if (SUCCEEDED(resource->QueryInterface(
            IID_ID3D11Texture2D, reinterpret_cast<void**>(&texture))) &&
        texture != nullptr) {
      D3D11_TEXTURE2D_DESC texture_desc{};
      texture->GetDesc(&texture_desc);
      record.width = texture_desc.Width;
      record.height = texture_desc.Height;
      texture->Release();
    }
  }
  record.details = nlohmann::json::object();
  record.details["texture_id"] = resource_id;
  record.details["view_dimension"] = view_dimension_enum(view_desc);
  record.details["format_code"] = static_cast<uint32_t>(view_desc.Format);
  global_d3d11_capture_state().register_resource(pointer_key(view), record);
}

void record_created_dsv(ID3D11DepthStencilView* view,
                        ID3D11Resource* resource) {
  if (view == nullptr) {
    return;
  }
  D3D11_DEPTH_STENCIL_VIEW_DESC view_desc{};
  view->GetDesc(&view_desc);
  ResourceRecord record;
  record.kind = "dsv";
  record.format = dxgi_format_name(view_desc.Format);
  const uint32_t resource_id = ensure_resource_for(resource);
  if (resource != nullptr) {
    ID3D11Texture2D* texture = nullptr;
    if (SUCCEEDED(resource->QueryInterface(
            IID_ID3D11Texture2D, reinterpret_cast<void**>(&texture))) &&
        texture != nullptr) {
      D3D11_TEXTURE2D_DESC texture_desc{};
      texture->GetDesc(&texture_desc);
      record.width = texture_desc.Width;
      record.height = texture_desc.Height;
      texture->Release();
    }
  }
  record.details = nlohmann::json::object();
  record.details["texture_id"] = resource_id;
  record.details["view_dimension"] = view_dimension_enum(view_desc);
  record.details["flags"] = view_desc.Flags;
  record.details["format_code"] = static_cast<uint32_t>(view_desc.Format);
  global_d3d11_capture_state().register_resource(pointer_key(view), record);
}

void record_created_srv(ID3D11ShaderResourceView* view,
                        ID3D11Resource* resource) {
  if (view == nullptr) {
    return;
  }
  D3D11_SHADER_RESOURCE_VIEW_DESC view_desc{};
  view->GetDesc(&view_desc);
  ResourceRecord record;
  record.kind = "srv";
  record.format = dxgi_format_name(view_desc.Format);
  const uint32_t resource_id = ensure_resource_for(resource);
  if (resource != nullptr) {
    ID3D11Texture2D* texture = nullptr;
    if (SUCCEEDED(resource->QueryInterface(
            IID_ID3D11Texture2D, reinterpret_cast<void**>(&texture))) &&
        texture != nullptr) {
      D3D11_TEXTURE2D_DESC texture_desc{};
      texture->GetDesc(&texture_desc);
      record.width = texture_desc.Width;
      record.height = texture_desc.Height;
      texture->Release();
    }
  }
  record.details = nlohmann::json::object();
  record.details["resource_id"] = resource_id;
  record.details["view_dimension"] = view_dimension_enum(view_desc);
  record.details["format_code"] = static_cast<uint32_t>(view_desc.Format);
  global_d3d11_capture_state().register_resource(pointer_key(view), record);
}

void record_created_input_layout(ID3D11InputLayout* layout,
                                 const D3D11_INPUT_ELEMENT_DESC* elements,
                                 UINT element_count) {
  if (layout == nullptr) {
    return;
  }
  ResourceRecord record;
  record.kind = "input_layout";
  nlohmann::json element_array = nlohmann::json::array();
  if (elements != nullptr) {
    for (UINT i = 0; i < element_count; ++i) {
      nlohmann::json element = nlohmann::json::object();
      element["semantic"] =
          elements[i].SemanticName != nullptr ? elements[i].SemanticName : "";
      element["semantic_index"] = elements[i].SemanticIndex;
      element["format"] = dxgi_format_name(elements[i].Format);
      element["input_slot"] = elements[i].InputSlot;
      element["aligned_byte_offset"] = elements[i].AlignedByteOffset;
      element_array.push_back(std::move(element));
    }
  }
  record.details = nlohmann::json::object();
  record.details["element_count"] = element_count;
  record.details["elements"] = std::move(element_array);
  global_d3d11_capture_state().register_resource(pointer_key(layout), record);
}

void record_created_shader(void* shader, const char* stage,
                           const void* /*bytecode*/, SIZE_T bytecode_length) {
  if (shader == nullptr) {
    return;
  }
  ResourceRecord record;
  record.kind = "shader";
  record.length = static_cast<uint64_t>(bytecode_length);
  record.details = nlohmann::json::object();
  record.details["stage"] = stage;
  record.details["bytecode_length"] = static_cast<uint64_t>(bytecode_length);
  global_d3d11_capture_state().register_resource(pointer_key(shader), record);
}

HRESULT STDMETHODCALLTYPE Hook_CreateBuffer(
    ID3D11Device* self, const D3D11_BUFFER_DESC* desc,
    const D3D11_SUBRESOURCE_DATA* initial_data, ID3D11Buffer** ppBuffer) {
  if (g_orig_create_buffer == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr =
      g_orig_create_buffer(self, desc, initial_data, ppBuffer);
  if (SUCCEEDED(hr) && ppBuffer != nullptr && *ppBuffer != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      register_buffer_resource(*ppBuffer, desc);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateTexture2D(
    ID3D11Device* self, const D3D11_TEXTURE2D_DESC* desc,
    const D3D11_SUBRESOURCE_DATA* initial_data, ID3D11Texture2D** ppTexture) {
  if (g_orig_create_texture2d == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr =
      g_orig_create_texture2d(self, desc, initial_data, ppTexture);
  if (SUCCEEDED(hr) && ppTexture != nullptr && *ppTexture != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      register_texture2d_resource(*ppTexture, desc);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateShaderResourceView(
    ID3D11Device* self, ID3D11Resource* resource,
    const D3D11_SHADER_RESOURCE_VIEW_DESC* desc,
    ID3D11ShaderResourceView** ppView) {
  if (g_orig_create_srv == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_create_srv(self, resource, desc, ppView);
  if (SUCCEEDED(hr) && ppView != nullptr && *ppView != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      record_created_srv(*ppView, resource);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateRenderTargetView(
    ID3D11Device* self, ID3D11Resource* resource,
    const D3D11_RENDER_TARGET_VIEW_DESC* desc,
    ID3D11RenderTargetView** ppView) {
  if (g_orig_create_rtv == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_create_rtv(self, resource, desc, ppView);
  if (SUCCEEDED(hr) && ppView != nullptr && *ppView != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      record_created_rtv(*ppView, resource);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateDepthStencilView(
    ID3D11Device* self, ID3D11Resource* resource,
    const D3D11_DEPTH_STENCIL_VIEW_DESC* desc,
    ID3D11DepthStencilView** ppView) {
  if (g_orig_create_dsv == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_create_dsv(self, resource, desc, ppView);
  if (SUCCEEDED(hr) && ppView != nullptr && *ppView != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      record_created_dsv(*ppView, resource);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateInputLayout(
    ID3D11Device* self, const D3D11_INPUT_ELEMENT_DESC* elements,
    UINT element_count, const void* shader_bytecode,
    SIZE_T shader_bytecode_length, ID3D11InputLayout** ppLayout) {
  if (g_orig_create_input_layout == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_create_input_layout(
      self, elements, element_count, shader_bytecode, shader_bytecode_length,
      ppLayout);
  if (SUCCEEDED(hr) && ppLayout != nullptr && *ppLayout != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      record_created_input_layout(*ppLayout, elements, element_count);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateVertexShader(
    ID3D11Device* self, const void* bytecode, SIZE_T bytecode_length,
    ID3D11ClassLinkage* class_linkage, ID3D11VertexShader** ppShader) {
  if (g_orig_create_vertex_shader == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_create_vertex_shader(
      self, bytecode, bytecode_length, class_linkage, ppShader);
  if (SUCCEEDED(hr) && ppShader != nullptr && *ppShader != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      record_created_shader(*ppShader, "vertex", bytecode, bytecode_length);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreatePixelShader(
    ID3D11Device* self, const void* bytecode, SIZE_T bytecode_length,
    ID3D11ClassLinkage* class_linkage, ID3D11PixelShader** ppShader) {
  if (g_orig_create_pixel_shader == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_create_pixel_shader(
      self, bytecode, bytecode_length, class_linkage, ppShader);
  if (SUCCEEDED(hr) && ppShader != nullptr && *ppShader != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      record_created_shader(*ppShader, "pixel", bytecode, bytecode_length);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateComputeShader(
    ID3D11Device* self, const void* bytecode, SIZE_T bytecode_length,
    ID3D11ClassLinkage* class_linkage, ID3D11ComputeShader** ppShader) {
  if (g_orig_create_compute_shader == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_create_compute_shader(
      self, bytecode, bytecode_length, class_linkage, ppShader);
  if (SUCCEEDED(hr) && ppShader != nullptr && *ppShader != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      record_created_shader(*ppShader, "compute", bytecode, bytecode_length);
    } catch (...) {
    }
  }
  return hr;
}

void STDMETHODCALLTYPE Hook_GetImmediateContext(
    ID3D11Device* self, ID3D11DeviceContext** ppContext) {
  if (g_orig_get_immediate_context == nullptr) {
    if (ppContext != nullptr) {
      *ppContext = nullptr;
    }
    return;
  }
  g_orig_get_immediate_context(self, ppContext);
  if (ppContext != nullptr && *ppContext != nullptr &&
      !d3d11_internal_call_suppressed()) {
    try {
      install_context_hooks(*ppContext);
    } catch (...) {
    }
  }
}

/* Reads back the swapchain backbuffer into a top-down RGBA8 thumbnail before
 * the real Present call. All internal D3D11 calls are made under
 * ScopedD3D11InternalCall so the staging texture / device calls are never
 * recorded as resources/events or re-enter the hook installers. Never throws;
 * failures are recorded as a capture warning via the capture state. */
void capture_swapchain_thumbnail(IDXGISwapChain* swapchain) {
  D3D11CaptureState& state = global_d3d11_capture_state();
  if (swapchain == nullptr || !state.thumbnail_due()) {
    return;
  }
  try {
    ScopedD3D11InternalCall internal_guard;
    auto skip = [&state](const std::string& reason) {
      state.note_thumbnail_unavailable(reason);
    };

    ID3D11Device* raw_device = nullptr;
    if (FAILED(swapchain->GetDevice(
            IID_ID3D11Device, reinterpret_cast<void**>(&raw_device))) ||
        raw_device == nullptr) {
      skip("swapchain device is unavailable");
      return;
    }
    ComPtr<ID3D11Device> device(raw_device);

    UINT buffer_index = 0u;
    IDXGISwapChain3* swapchain3 = nullptr;
    if (SUCCEEDED(swapchain->QueryInterface(
            IID_IDXGISwapChain3,
            reinterpret_cast<void**>(&swapchain3))) &&
        swapchain3 != nullptr) {
      buffer_index = swapchain3->GetCurrentBackBufferIndex();
      swapchain3->Release();
    }

    ID3D11Texture2D* raw_backbuffer = nullptr;
    HRESULT buffer_hr = swapchain->GetBuffer(
        buffer_index, IID_ID3D11Texture2D,
        reinterpret_cast<void**>(&raw_backbuffer));
    if ((FAILED(buffer_hr) || raw_backbuffer == nullptr) &&
        buffer_index != 0u) {
      buffer_hr = swapchain->GetBuffer(
          0u, IID_ID3D11Texture2D, reinterpret_cast<void**>(&raw_backbuffer));
      buffer_index = 0u;
    }
    if (FAILED(buffer_hr) || raw_backbuffer == nullptr) {
      skip("swapchain backbuffer is unavailable");
      return;
    }
    ComPtr<ID3D11Texture2D> backbuffer(raw_backbuffer);

    D3D11_TEXTURE2D_DESC desc{};
    backbuffer->GetDesc(&desc);
    if (desc.Width == 0u || desc.Height == 0u) {
      skip("backbuffer has zero dimensions");
      return;
    }
    if (desc.SampleDesc.Count != 1u) {
      skip("MSAA backbuffer (sample_count=" +
           std::to_string(desc.SampleDesc.Count) + ") is not supported");
      return;
    }
    bool swizzle_bgra = false;
    switch (desc.Format) {
      case DXGI_FORMAT_B8G8R8A8_UNORM:
      case DXGI_FORMAT_B8G8R8A8_UNORM_SRGB:
        swizzle_bgra = true;
        break;
      case DXGI_FORMAT_R8G8B8A8_UNORM:
      case DXGI_FORMAT_R8G8B8A8_UNORM_SRGB:
        swizzle_bgra = false;
        break;
      default:
        skip("unsupported backbuffer format " +
             std::string(dxgi_format_name(desc.Format)));
        return;
    }

    ID3D11DeviceContext* raw_context = nullptr;
    device->GetImmediateContext(&raw_context);
    if (raw_context == nullptr) {
      skip("immediate context is unavailable");
      return;
    }
    ComPtr<ID3D11DeviceContext> context(raw_context);

    D3D11_TEXTURE2D_DESC staging_desc{};
    staging_desc.Width = desc.Width;
    staging_desc.Height = desc.Height;
    staging_desc.MipLevels = 1u;
    staging_desc.ArraySize = 1u;
    staging_desc.Format = desc.Format;
    staging_desc.SampleDesc.Count = 1u;
    staging_desc.SampleDesc.Quality = 0u;
    staging_desc.Usage = D3D11_USAGE_STAGING;
    staging_desc.BindFlags = 0u;
    staging_desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    staging_desc.MiscFlags = 0u;
    ID3D11Texture2D* raw_staging = nullptr;
    HRESULT hr =
        device->CreateTexture2D(&staging_desc, nullptr, &raw_staging);
    if (FAILED(hr) || raw_staging == nullptr) {
      skip("failed to create backbuffer staging texture");
      return;
    }
    ComPtr<ID3D11Texture2D> staging(raw_staging);

    context->CopyResource(staging.get(), backbuffer.get());
    D3D11_MAPPED_SUBRESOURCE mapped{};
    hr = context->Map(staging.get(), 0u, D3D11_MAP_READ, 0u, &mapped);
    if (FAILED(hr) || mapped.pData == nullptr) {
      skip("failed to map backbuffer staging texture");
      return;
    }

    std::vector<uint8_t> rgba;
    try {
      const size_t row_bytes = static_cast<size_t>(desc.Width) * 4u;
      rgba.resize(row_bytes * static_cast<size_t>(desc.Height));
      for (UINT y = 0u; y < desc.Height; ++y) {
        const uint8_t* src = static_cast<const uint8_t*>(mapped.pData) +
                             static_cast<size_t>(y) * mapped.RowPitch;
        uint8_t* dst = rgba.data() + static_cast<size_t>(y) * row_bytes;
        if (swizzle_bgra) {
          for (UINT x = 0u; x < desc.Width; ++x) {
            dst[x * 4u + 0u] = src[x * 4u + 2u];
            dst[x * 4u + 1u] = src[x * 4u + 1u];
            dst[x * 4u + 2u] = src[x * 4u + 0u];
            dst[x * 4u + 3u] = src[x * 4u + 3u];
          }
        } else {
          std::memcpy(dst, src, row_bytes);
        }
      }
    } catch (...) {
      context->Unmap(staging.get(), 0u);
      skip("failed to allocate thumbnail pixel buffer");
      return;
    }
    context->Unmap(staging.get(), 0u);

    state.record_thumbnail_rgba(desc.Width, desc.Height, rgba);
  } catch (...) {
    // Thumbnail capture is strictly best-effort; never fail Present.
  }
}

HRESULT STDMETHODCALLTYPE Hook_SwapChainPresent(IDXGISwapChain* self,
                                                UINT sync_interval,
                                                UINT flags) {
  if (g_orig_swapchain_present == nullptr) {
    return E_FAIL;
  }
  try {
    if (global_d3d11_capture_state().thumbnail_due()) {
      capture_swapchain_thumbnail(self);
    }
  } catch (...) {
  }
  const HRESULT hr = g_orig_swapchain_present(self, sync_interval, flags);
  try {
    const uint32_t swapchain_id = resource_id_for_pointer(self);
    global_d3d11_capture_state().record_present(swapchain_id, sync_interval,
                                                flags);
  } catch (...) {
  }
  return hr;
}

bool is_d3d11_creation_device(IUnknown* device) {
  if (device == nullptr) {
    return false;
  }
  ID3D11Device* d3d_device = nullptr;
  if (SUCCEEDED(device->QueryInterface(
          IID_ID3D11Device, reinterpret_cast<void**>(&d3d_device))) &&
      d3d_device != nullptr) {
    d3d_device->Release();
    return true;
  }
  return false;
}

HRESULT STDMETHODCALLTYPE Hook_FactoryCreateSwapChain(
    IDXGIFactory* self, IUnknown* device, DXGI_SWAP_CHAIN_DESC* desc,
    IDXGISwapChain** ppSwapChain) {
  if (g_orig_factory_create_swapchain == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr =
      g_orig_factory_create_swapchain(self, device, desc, ppSwapChain);
  if (SUCCEEDED(hr) && ppSwapChain != nullptr && *ppSwapChain != nullptr &&
      is_d3d11_creation_device(device)) {
    try {
      install_swapchain_hooks(*ppSwapChain);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_FactoryCreateSwapChainForHwnd(
    IDXGIFactory2* self, IUnknown* device, HWND hwnd,
    const DXGI_SWAP_CHAIN_DESC1* desc,
    const DXGI_SWAP_CHAIN_FULLSCREEN_DESC* fullscreen_desc,
    IDXGIOutput* restrict_output, IDXGISwapChain1** ppSwapChain) {
  if (g_orig_factory_create_swapchain_for_hwnd == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_factory_create_swapchain_for_hwnd(
      self, device, hwnd, desc, fullscreen_desc, restrict_output,
      ppSwapChain);
  if (SUCCEEDED(hr) && ppSwapChain != nullptr && *ppSwapChain != nullptr &&
      is_d3d11_creation_device(device)) {
    try {
      install_swapchain_hooks(*ppSwapChain);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_FactoryCreateSwapChainForComposition(
    IDXGIFactory2* self, IUnknown* device, const DXGI_SWAP_CHAIN_DESC1* desc,
    IDXGIOutput* restrict_output, IDXGISwapChain1** ppSwapChain) {
  if (g_orig_factory_create_swapchain_for_composition == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_factory_create_swapchain_for_composition(
      self, device, desc, restrict_output, ppSwapChain);
  if (SUCCEEDED(hr) && ppSwapChain != nullptr && *ppSwapChain != nullptr &&
      is_d3d11_creation_device(device)) {
    try {
      install_swapchain_hooks(*ppSwapChain);
    } catch (...) {
    }
  }
  return hr;
}

}  // namespace

bool d3d11_internal_call_suppressed() noexcept {
  return g_internal_call_depth > 0;
}

ScopedD3D11InternalCall::ScopedD3D11InternalCall() noexcept {
  ++g_internal_call_depth;
}

ScopedD3D11InternalCall::~ScopedD3D11InternalCall() {
  --g_internal_call_depth;
}

D3D11CaptureState& global_d3d11_capture_state() {
  static D3D11CaptureState state;
  return state;
}

void record_d3d11_teardown_warning(const std::string& warning) {
  record_teardown_warning_internal(warning);
}

size_t d3d11_teardown_warning_count() {
  std::lock_guard<std::mutex> lock(g_teardown_warning_mutex);
  return g_teardown_warnings.size();
}

std::vector<std::string> d3d11_teardown_warnings() {
  std::lock_guard<std::mutex> lock(g_teardown_warning_mutex);
  return g_teardown_warnings;
}

void d3d11_reset_object_hook_registry_for_testing() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  g_patched_vtables.clear();
}

bool interpose_vtable(void* object, size_t slot_count,
                      const std::vector<std::pair<size_t, void*>>& overrides) {
  if (object == nullptr || slot_count == 0) {
    return false;
  }
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  if (!g_hooks_enabled.load(std::memory_order_acquire)) {
    return false;
  }
  void** original_vtable = *reinterpret_cast<void***>(object);
  if (original_vtable == nullptr) {
    return false;
  }
  const auto existing = g_patched_vtables.find(object);
  if (existing != g_patched_vtables.end()) {
    if (existing->second.hooked_vtable == original_vtable) {
      // Already interposed and still the same object: idempotent no-op.
      return false;
    }
    // The address now holds a different object (pointer reuse). Its vptr is
    // no longer our hooked table, so re-interpose against the new vtable.
    // The previous hooked array is intentionally retained (in-flight calls on
    // the old object may still read it) and the map entry is replaced.
  }
  void** hooked = new void*[slot_count];
  for (size_t i = 0; i < slot_count; ++i) {
    hooked[i] = original_vtable[i];
  }
  for (const auto& override_entry : overrides) {
    if (override_entry.first < slot_count) {
      hooked[override_entry.first] = override_entry.second;
    }
  }
  g_patched_vtables[object] =
      VtablePatch{hooked, static_cast<void*>(original_vtable)};
  InterlockedExchangePointer(
      reinterpret_cast<PVOID volatile*>(object), static_cast<void*>(hooked));
  return true;
}

void set_d3d11_hooks_enabled(bool enabled) {
  g_hooks_enabled.store(enabled, std::memory_order_release);
}

bool d3d11_hooks_enabled() {
  return g_hooks_enabled.load(std::memory_order_acquire);
}

void restore_d3d11_object_hooks() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  for (auto it = g_patched_vtables.begin(); it != g_patched_vtables.end();) {
    void* object = const_cast<void*>(it->first);
    void* current = nullptr;
    if (!safe_read_pointer(object, current)) {
      // The target released this COM object (or its memory was unmapped).
      // Dereferencing it would access freed memory, so drop the stale record
      // with a warning instead of restoring.
      record_d3d11_teardown_warning(
          "skipped restoring vtable for object at " + pointer_text(object) +
          ": memory is no longer accessible");
      it = g_patched_vtables.erase(it);
      continue;
    }
    if (current == it->second.hooked_vtable) {
      if (!safe_write_pointer(object, it->second.original_vtable)) {
        record_d3d11_teardown_warning(
            "failed to restore vtable for object at " + pointer_text(object) +
            ": memory is no longer writable");
      }
    }
    ++it;
  }
}

size_t d3d11_verify_object_vtables_restored() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  size_t mismatches = 0;
  for (const auto& entry : g_patched_vtables) {
    void* object = const_cast<void*>(entry.first);
    void* current = nullptr;
    if (!safe_read_pointer(object, current)) {
      record_d3d11_teardown_warning(
          "skipped verifying vtable for object at " + pointer_text(object) +
          ": memory is no longer accessible");
      continue;
    }
    if (current != entry.second.original_vtable) {
      ++mismatches;
    }
  }
  return mismatches;
}

size_t d3d11_patched_object_count() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  return g_patched_vtables.size();
}

VtableSizeSelection probe_interface_vtable_size(
    void* object, const InterfaceVtableLevel* levels, size_t level_count,
    size_t fallback_slots, const char* fallback_name) {
  VtableSizeSelection selection{fallback_slots, fallback_name};
  if (object == nullptr || levels == nullptr) {
    return selection;
  }
  void** vtable = *reinterpret_cast<void***>(object);
  if (vtable == nullptr) {
    return selection;
  }
  using QueryInterfaceFn = HRESULT(STDMETHODCALLTYPE*)(void*, REFIID, void**);
  using ReleaseFn = ULONG(STDMETHODCALLTYPE*)(void*);
  const auto query_interface =
      reinterpret_cast<QueryInterfaceFn>(vtable[0]);
  if (query_interface == nullptr) {
    return selection;
  }
  for (size_t i = 0; i < level_count; ++i) {
    void* queried = nullptr;
    if (SUCCEEDED(query_interface(object, levels[i].iid, &queried)) &&
        queried != nullptr) {
      void** queried_vtable = *reinterpret_cast<void***>(queried);
      const auto release =
          queried_vtable != nullptr
              ? reinterpret_cast<ReleaseFn>(queried_vtable[2])
              : nullptr;
      if (release != nullptr) {
        release(queried);
      }
      selection.slots = levels[i].slots;
      selection.interface_name = levels[i].name;
      return selection;
    }
  }
  return selection;
}

uint32_t resource_id_for_pointer(const void* pointer) {
  if (pointer == nullptr) {
    return 0u;
  }
  return global_d3d11_capture_state().find_resource(pointer_key(pointer));
}

uint32_t register_texture2d_resource(ID3D11Texture2D* texture,
                                     const D3D11_TEXTURE2D_DESC* desc) {
  if (texture == nullptr) {
    return 0u;
  }
  D3D11_TEXTURE2D_DESC local_desc{};
  if (desc == nullptr) {
    texture->GetDesc(&local_desc);
    desc = &local_desc;
  }
  return global_d3d11_capture_state().register_resource(
      pointer_key(texture), make_texture_record(*desc));
}

void register_buffer_resource(ID3D11Buffer* buffer,
                              const D3D11_BUFFER_DESC* desc) {
  if (buffer == nullptr) {
    return;
  }
  D3D11_BUFFER_DESC local_desc{};
  if (desc == nullptr) {
    buffer->GetDesc(&local_desc);
    desc = &local_desc;
  }
  global_d3d11_capture_state().register_resource(pointer_key(buffer),
                                                 make_buffer_record(*desc));
}

uint32_t ensure_resource_for(ID3D11Resource* resource) {
  if (resource == nullptr) {
    return 0u;
  }
  const uint64_t key = pointer_key(resource);
  const uint32_t existing =
      global_d3d11_capture_state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }

  ID3D11Texture2D* texture = nullptr;
  if (SUCCEEDED(resource->QueryInterface(
          IID_ID3D11Texture2D, reinterpret_cast<void**>(&texture))) &&
      texture != nullptr) {
    D3D11_TEXTURE2D_DESC desc{};
    texture->GetDesc(&desc);
    const uint32_t id = global_d3d11_capture_state().register_resource(
        key, make_texture_record(desc));
    texture->Release();
    return id;
  }

  ID3D11Buffer* buffer = nullptr;
  if (SUCCEEDED(resource->QueryInterface(
          IID_ID3D11Buffer, reinterpret_cast<void**>(&buffer))) &&
      buffer != nullptr) {
    D3D11_BUFFER_DESC desc{};
    buffer->GetDesc(&desc);
    const uint32_t id = global_d3d11_capture_state().register_resource(
        key, make_buffer_record(desc));
    buffer->Release();
    return id;
  }
  return 0u;
}

void install_device_hooks(ID3D11Device* device) {
  if (device == nullptr || !d3d11_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d11_hooks_enabled()) {
    return;
  }
  void** vtable = *reinterpret_cast<void***>(device);
  if (vtable == nullptr) {
    return;
  }
  if (g_orig_create_buffer == nullptr) {
    g_orig_create_buffer =
        reinterpret_cast<CreateBufferFn>(vtable[kSlotCreateBuffer]);
    g_orig_create_texture2d =
        reinterpret_cast<CreateTexture2DFn>(vtable[kSlotCreateTexture2D]);
    g_orig_create_srv = reinterpret_cast<CreateShaderResourceViewFn>(
        vtable[kSlotCreateShaderResourceView]);
    g_orig_create_rtv = reinterpret_cast<CreateRenderTargetViewFn>(
        vtable[kSlotCreateRenderTargetView]);
    g_orig_create_dsv = reinterpret_cast<CreateDepthStencilViewFn>(
        vtable[kSlotCreateDepthStencilView]);
    g_orig_create_input_layout = reinterpret_cast<CreateInputLayoutFn>(
        vtable[kSlotCreateInputLayout]);
    g_orig_create_vertex_shader = reinterpret_cast<CreateVertexShaderFn>(
        vtable[kSlotCreateVertexShader]);
    g_orig_create_pixel_shader = reinterpret_cast<CreatePixelShaderFn>(
        vtable[kSlotCreatePixelShader]);
    g_orig_create_compute_shader = reinterpret_cast<CreateComputeShaderFn>(
        vtable[kSlotCreateComputeShader]);
    g_orig_get_immediate_context = reinterpret_cast<GetImmediateContextFn>(
        vtable[kSlotGetImmediateContext]);
  }

  const std::vector<std::pair<size_t, void*>> overrides = {
      {kSlotCreateBuffer, reinterpret_cast<void*>(&Hook_CreateBuffer)},
      {kSlotCreateTexture2D, reinterpret_cast<void*>(&Hook_CreateTexture2D)},
      {kSlotCreateShaderResourceView,
       reinterpret_cast<void*>(&Hook_CreateShaderResourceView)},
      {kSlotCreateRenderTargetView,
       reinterpret_cast<void*>(&Hook_CreateRenderTargetView)},
      {kSlotCreateDepthStencilView,
       reinterpret_cast<void*>(&Hook_CreateDepthStencilView)},
      {kSlotCreateInputLayout,
       reinterpret_cast<void*>(&Hook_CreateInputLayout)},
      {kSlotCreateVertexShader,
       reinterpret_cast<void*>(&Hook_CreateVertexShader)},
      {kSlotCreatePixelShader,
       reinterpret_cast<void*>(&Hook_CreatePixelShader)},
      {kSlotCreateComputeShader,
       reinterpret_cast<void*>(&Hook_CreateComputeShader)},
      {kSlotGetImmediateContext,
       reinterpret_cast<void*>(&Hook_GetImmediateContext)},
  };
  const VtableSizeSelection selection = probe_interface_vtable_size(
      device, kDeviceLevels,
      sizeof(kDeviceLevels) / sizeof(kDeviceLevels[0]),
      kDeviceBaseVtableSlots, "ID3D11Device");
  interpose_vtable(device, selection.slots, overrides);
}

void record_device_adapter(ID3D11Device* device) {
  if (device == nullptr) {
    return;
  }
  IDXGIDevice* dxgi_device = nullptr;
  if (FAILED(device->QueryInterface(
          IID_IDXGIDevice, reinterpret_cast<void**>(&dxgi_device))) ||
      dxgi_device == nullptr) {
    return;
  }
  IDXGIAdapter* adapter = nullptr;
  if (SUCCEEDED(dxgi_device->GetAdapter(&adapter)) && adapter != nullptr) {
    DXGI_ADAPTER_DESC desc{};
    if (SUCCEEDED(adapter->GetDesc(&desc))) {
      AdapterInfo info;
      info.vendor_id = desc.VendorId;
      info.device_id = desc.DeviceId;
      info.description = wide_to_utf8(desc.Description);
      global_d3d11_capture_state().set_adapter(info);
    }
    adapter->Release();
  }
  dxgi_device->Release();
}

void install_swapchain_hooks(IDXGISwapChain* swapchain) {
  if (swapchain == nullptr || !d3d11_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d11_hooks_enabled()) {
    return;
  }

  DXGI_SWAP_CHAIN_DESC desc{};
  if (SUCCEEDED(swapchain->GetDesc(&desc))) {
    ResourceRecord record;
    record.kind = "swapchain";
    record.width = desc.BufferDesc.Width;
    record.height = desc.BufferDesc.Height;
    record.format = dxgi_format_name(desc.BufferDesc.Format);
    record.details = nlohmann::json::object();
    record.details["buffer_count"] = desc.BufferCount;
    record.details["format_code"] =
        static_cast<uint32_t>(desc.BufferDesc.Format);
    record.details["sample_count"] = desc.SampleDesc.Count;
    record.details["sample_quality"] = desc.SampleDesc.Quality;
    record.details["buffer_usage"] = desc.BufferUsage;
    record.details["swap_effect"] = static_cast<uint32_t>(desc.SwapEffect);
    record.details["windowed"] = desc.Windowed != FALSE;
    global_d3d11_capture_state().register_resource(pointer_key(swapchain),
                                                   record);
  }

  void** vtable = *reinterpret_cast<void***>(swapchain);
  if (vtable == nullptr) {
    return;
  }
  if (g_orig_swapchain_present == nullptr) {
    g_orig_swapchain_present = reinterpret_cast<SwapChainPresentFn>(
        vtable[kSlotSwapChainPresent]);
  }
  const std::vector<std::pair<size_t, void*>> overrides = {
      {kSlotSwapChainPresent,
       reinterpret_cast<void*>(&Hook_SwapChainPresent)},
  };
  const VtableSizeSelection selection = probe_interface_vtable_size(
      swapchain, kSwapChainLevels,
      sizeof(kSwapChainLevels) / sizeof(kSwapChainLevels[0]),
      kSwapChainBaseVtableSlots, "IDXGISwapChain");
  interpose_vtable(swapchain, selection.slots, overrides);
}

size_t probe_factory_vtable_slots(void* object, size_t public_slots) {
  if (object == nullptr) {
    return public_slots;
  }
  void** vtable = *reinterpret_cast<void***>(object);
  if (vtable == nullptr) {
    return public_slots;
  }
  // DXGI factory implementations append private virtual methods after the
  // public IDXGIFactory7 slots (their destructor may invoke them even when
  // Release drops the last reference). Copy those trailing executable
  // entries too so destroying a hooked factory never jumps through an
  // out-of-bounds slot; stop at the first non-executable word (e.g. RTTI).
  constexpr size_t kMaxVtableSlots = 96u;
  size_t slots = public_slots;
  for (size_t i = public_slots; i < kMaxVtableSlots; ++i) {
    void* entry = nullptr;
    if (!safe_read_pointer(&vtable[i], entry) || entry == nullptr) {
      break;
    }
    MEMORY_BASIC_INFORMATION info{};
    if (VirtualQuery(entry, &info, sizeof(info)) != sizeof(info)) {
      break;
    }
    if (info.State != MEM_COMMIT) {
      break;
    }
    const DWORD base_protect = info.Protect & 0xFFu;
    const bool executable =
        base_protect == PAGE_EXECUTE || base_protect == PAGE_EXECUTE_READ ||
        base_protect == PAGE_EXECUTE_READWRITE ||
        base_protect == PAGE_EXECUTE_WRITECOPY;
    if (!executable) {
      break;
    }
    slots = i + 1;
  }
  return slots;
}

void install_factory_hooks(void* factory) {
  if (factory == nullptr || !d3d11_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d11_hooks_enabled()) {
    return;
  }
  void** vtable = *reinterpret_cast<void***>(factory);
  if (vtable == nullptr) {
    return;
  }
  const VtableSizeSelection selection = probe_interface_vtable_size(
      factory, kFactoryLevels,
      sizeof(kFactoryLevels) / sizeof(kFactoryLevels[0]),
      kFactoryBaseVtableSlots, "IDXGIFactory");
  if (g_orig_factory_create_swapchain == nullptr &&
      kSlotFactoryCreateSwapChain < selection.slots) {
    g_orig_factory_create_swapchain =
        reinterpret_cast<FactoryCreateSwapChainFn>(
            vtable[kSlotFactoryCreateSwapChain]);
  }
  if (g_orig_factory_create_swapchain_for_hwnd == nullptr &&
      kSlotFactoryCreateSwapChainForHwnd < selection.slots) {
    g_orig_factory_create_swapchain_for_hwnd =
        reinterpret_cast<FactoryCreateSwapChainForHwndFn>(
            vtable[kSlotFactoryCreateSwapChainForHwnd]);
  }
  if (g_orig_factory_create_swapchain_for_composition == nullptr &&
      kSlotFactoryCreateSwapChainForComposition < selection.slots) {
    g_orig_factory_create_swapchain_for_composition =
        reinterpret_cast<FactoryCreateSwapChainForCompositionFn>(
            vtable[kSlotFactoryCreateSwapChainForComposition]);
  }
  std::vector<std::pair<size_t, void*>> overrides;
  if (kSlotFactoryCreateSwapChain < selection.slots) {
    overrides.emplace_back(kSlotFactoryCreateSwapChain,
                           reinterpret_cast<void*>(
                               &Hook_FactoryCreateSwapChain));
  }
  if (kSlotFactoryCreateSwapChainForHwnd < selection.slots) {
    overrides.emplace_back(
        kSlotFactoryCreateSwapChainForHwnd,
        reinterpret_cast<void*>(&Hook_FactoryCreateSwapChainForHwnd));
  }
  if (kSlotFactoryCreateSwapChainForComposition < selection.slots) {
    overrides.emplace_back(
        kSlotFactoryCreateSwapChainForComposition,
        reinterpret_cast<void*>(
            &Hook_FactoryCreateSwapChainForComposition));
  }
  if (!overrides.empty()) {
    interpose_vtable(factory,
                     probe_factory_vtable_slots(factory, selection.slots),
                     overrides);
  }
}

void install_device_factory_hooks(ID3D11Device* device) {
  if (device == nullptr || !d3d11_hooks_enabled()) {
    return;
  }
  IDXGIDevice* dxgi_device = nullptr;
  if (FAILED(device->QueryInterface(
          IID_IDXGIDevice, reinterpret_cast<void**>(&dxgi_device))) ||
      dxgi_device == nullptr) {
    return;
  }
  IDXGIAdapter* adapter = nullptr;
  if (SUCCEEDED(dxgi_device->GetAdapter(&adapter)) && adapter != nullptr) {
    IDXGIFactory* factory = nullptr;
    if (SUCCEEDED(adapter->GetParent(
            IID_IDXGIFactory, reinterpret_cast<void**>(&factory))) &&
        factory != nullptr) {
      try {
        install_factory_hooks(factory);
      } catch (...) {
      }
      factory->Release();
    }
    adapter->Release();
  }
  dxgi_device->Release();
}

std::string wide_to_utf8(const wchar_t* text) {
  if (text == nullptr || text[0] == L'\0') {
    return std::string();
  }
  const int size = WideCharToMultiByte(CP_UTF8, 0, text, -1, nullptr, 0,
                                       nullptr, nullptr);
  if (size <= 1) {
    return std::string();
  }
  std::string out(static_cast<size_t>(size - 1), '\0');
  WideCharToMultiByte(CP_UTF8, 0, text, -1, out.data(), size, nullptr,
                      nullptr);
  return out;
}

const char* dxgi_format_name(DXGI_FORMAT format) noexcept {
  switch (format) {
    case DXGI_FORMAT_UNKNOWN:
      return "UNKNOWN";
    case DXGI_FORMAT_R32G32B32A32_TYPELESS:
      return "R32G32B32A32_TYPELESS";
    case DXGI_FORMAT_R32G32B32A32_FLOAT:
      return "R32G32B32A32_FLOAT";
    case DXGI_FORMAT_R32G32B32A32_UINT:
      return "R32G32B32A32_UINT";
    case DXGI_FORMAT_R32G32B32A32_SINT:
      return "R32G32B32A32_SINT";
    case DXGI_FORMAT_R32G32B32_TYPELESS:
      return "R32G32B32_TYPELESS";
    case DXGI_FORMAT_R32G32B32_FLOAT:
      return "R32G32B32_FLOAT";
    case DXGI_FORMAT_R32G32B32_UINT:
      return "R32G32B32_UINT";
    case DXGI_FORMAT_R32G32B32_SINT:
      return "R32G32B32_SINT";
    case DXGI_FORMAT_R16G16B16A16_TYPELESS:
      return "R16G16B16A16_TYPELESS";
    case DXGI_FORMAT_R16G16B16A16_FLOAT:
      return "R16G16B16A16_FLOAT";
    case DXGI_FORMAT_R16G16B16A16_UNORM:
      return "R16G16B16A16_UNORM";
    case DXGI_FORMAT_R16G16B16A16_UINT:
      return "R16G16B16A16_UINT";
    case DXGI_FORMAT_R16G16B16A16_SNORM:
      return "R16G16B16A16_SNORM";
    case DXGI_FORMAT_R16G16B16A16_SINT:
      return "R16G16B16A16_SINT";
    case DXGI_FORMAT_R32G32_TYPELESS:
      return "R32G32_TYPELESS";
    case DXGI_FORMAT_R32G32_FLOAT:
      return "R32G32_FLOAT";
    case DXGI_FORMAT_R32G32_UINT:
      return "R32G32_UINT";
    case DXGI_FORMAT_R32G32_SINT:
      return "R32G32_SINT";
    case DXGI_FORMAT_R32G8X24_TYPELESS:
      return "R32G8X24_TYPELESS";
    case DXGI_FORMAT_D32_FLOAT_S8X24_UINT:
      return "D32_FLOAT_S8X24_UINT";
    case DXGI_FORMAT_R32_FLOAT_X8X24_TYPELESS:
      return "R32_FLOAT_X8X24_TYPELESS";
    case DXGI_FORMAT_X32_TYPELESS_G8X24_UINT:
      return "X32_TYPELESS_G8X24_UINT";
    case DXGI_FORMAT_R10G10B10A2_TYPELESS:
      return "R10G10B10A2_TYPELESS";
    case DXGI_FORMAT_R10G10B10A2_UNORM:
      return "R10G10B10A2_UNORM";
    case DXGI_FORMAT_R10G10B10A2_UINT:
      return "R10G10B10A2_UINT";
    case DXGI_FORMAT_R11G11B10_FLOAT:
      return "R11G11B10_FLOAT";
    case DXGI_FORMAT_R8G8B8A8_TYPELESS:
      return "R8G8B8A8_TYPELESS";
    case DXGI_FORMAT_R8G8B8A8_UNORM:
      return "R8G8B8A8_UNORM";
    case DXGI_FORMAT_R8G8B8A8_UNORM_SRGB:
      return "R8G8B8A8_UNORM_SRGB";
    case DXGI_FORMAT_R8G8B8A8_UINT:
      return "R8G8B8A8_UINT";
    case DXGI_FORMAT_R8G8B8A8_SNORM:
      return "R8G8B8A8_SNORM";
    case DXGI_FORMAT_R8G8B8A8_SINT:
      return "R8G8B8A8_SINT";
    case DXGI_FORMAT_R16G16_TYPELESS:
      return "R16G16_TYPELESS";
    case DXGI_FORMAT_R16G16_FLOAT:
      return "R16G16_FLOAT";
    case DXGI_FORMAT_R16G16_UNORM:
      return "R16G16_UNORM";
    case DXGI_FORMAT_R16G16_UINT:
      return "R16G16_UINT";
    case DXGI_FORMAT_R16G16_SNORM:
      return "R16G16_SNORM";
    case DXGI_FORMAT_R16G16_SINT:
      return "R16G16_SINT";
    case DXGI_FORMAT_R32_TYPELESS:
      return "R32_TYPELESS";
    case DXGI_FORMAT_D32_FLOAT:
      return "D32_FLOAT";
    case DXGI_FORMAT_R32_FLOAT:
      return "R32_FLOAT";
    case DXGI_FORMAT_R32_UINT:
      return "R32_UINT";
    case DXGI_FORMAT_R32_SINT:
      return "R32_SINT";
    case DXGI_FORMAT_R24G8_TYPELESS:
      return "R24G8_TYPELESS";
    case DXGI_FORMAT_D24_UNORM_S8_UINT:
      return "D24_UNORM_S8_UINT";
    case DXGI_FORMAT_R24_UNORM_X8_TYPELESS:
      return "R24_UNORM_X8_TYPELESS";
    case DXGI_FORMAT_X24_TYPELESS_G8_UINT:
      return "X24_TYPELESS_G8_UINT";
    case DXGI_FORMAT_R8G8_TYPELESS:
      return "R8G8_TYPELESS";
    case DXGI_FORMAT_R8G8_UNORM:
      return "R8G8_UNORM";
    case DXGI_FORMAT_R8G8_UINT:
      return "R8G8_UINT";
    case DXGI_FORMAT_R8G8_SNORM:
      return "R8G8_SNORM";
    case DXGI_FORMAT_R8G8_SINT:
      return "R8G8_SINT";
    case DXGI_FORMAT_R16_TYPELESS:
      return "R16_TYPELESS";
    case DXGI_FORMAT_R16_FLOAT:
      return "R16_FLOAT";
    case DXGI_FORMAT_D16_UNORM:
      return "D16_UNORM";
    case DXGI_FORMAT_R16_UNORM:
      return "R16_UNORM";
    case DXGI_FORMAT_R16_UINT:
      return "R16_UINT";
    case DXGI_FORMAT_R16_SNORM:
      return "R16_SNORM";
    case DXGI_FORMAT_R16_SINT:
      return "R16_SINT";
    case DXGI_FORMAT_R8_TYPELESS:
      return "R8_TYPELESS";
    case DXGI_FORMAT_R8_UNORM:
      return "R8_UNORM";
    case DXGI_FORMAT_R8_UINT:
      return "R8_UINT";
    case DXGI_FORMAT_R8_SNORM:
      return "R8_SNORM";
    case DXGI_FORMAT_R8_SINT:
      return "R8_SINT";
    case DXGI_FORMAT_A8_UNORM:
      return "A8_UNORM";
    case DXGI_FORMAT_B8G8R8A8_UNORM:
      return "B8G8R8A8_UNORM";
    case DXGI_FORMAT_B8G8R8A8_UNORM_SRGB:
      return "B8G8R8A8_UNORM_SRGB";
    case DXGI_FORMAT_B8G8R8X8_UNORM:
      return "B8G8R8X8_UNORM";
    case DXGI_FORMAT_BC1_UNORM:
      return "BC1_UNORM";
    case DXGI_FORMAT_BC2_UNORM:
      return "BC2_UNORM";
    case DXGI_FORMAT_BC3_UNORM:
      return "BC3_UNORM";
    case DXGI_FORMAT_BC4_UNORM:
      return "BC4_UNORM";
    case DXGI_FORMAT_BC5_UNORM:
      return "BC5_UNORM";
    case DXGI_FORMAT_BC6H_UF16:
      return "BC6H_UF16";
    case DXGI_FORMAT_BC7_UNORM:
      return "BC7_UNORM";
    default:
      return "FORMAT_OTHER";
  }
}

}  // namespace perfcattle
