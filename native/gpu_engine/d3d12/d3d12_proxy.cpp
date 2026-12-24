#include "d3d12_proxy.h"

#include "safe_mem.h"

#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <limits>
#include <mutex>
#include <unordered_map>

namespace perfcattle {
namespace {


/* Interface levels and vtable slot counts derived from the Windows SDK
 * 10.0.22621.0 headers (d3d12.h / dxgi1_6.h). The highest supported interface
 * is probed per object via QueryInterface so copied tables never exceed the
 * runtime vtable size, while still covering newer interfaces the application
 * may call through derived interface pointers. */
constexpr size_t kDeviceBaseSlots = 44u;
const D3D12InterfaceVtableLevel kDeviceLevels[] = {
    {"ID3D12Device10", IID_ID3D12Device10, 79u},
    {"ID3D12Device9", IID_ID3D12Device9, 76u},
    {"ID3D12Device8", IID_ID3D12Device8, 73u},
    {"ID3D12Device7", IID_ID3D12Device7, 68u},
    {"ID3D12Device6", IID_ID3D12Device6, 66u},
    {"ID3D12Device5", IID_ID3D12Device5, 65u},
    {"ID3D12Device4", IID_ID3D12Device4, 57u},
    {"ID3D12Device3", IID_ID3D12Device3, 51u},
    {"ID3D12Device2", IID_ID3D12Device2, 48u},
    {"ID3D12Device1", IID_ID3D12Device1, 47u},
    {"ID3D12Device", IID_ID3D12Device, 44u},
};

constexpr size_t kCommandListBaseSlots = 60u;
const D3D12InterfaceVtableLevel kCommandListLevels[] = {
    {"ID3D12GraphicsCommandList7", IID_ID3D12GraphicsCommandList7, 81u},
    {"ID3D12GraphicsCommandList6", IID_ID3D12GraphicsCommandList6, 80u},
    {"ID3D12GraphicsCommandList5", IID_ID3D12GraphicsCommandList5, 79u},
    {"ID3D12GraphicsCommandList4", IID_ID3D12GraphicsCommandList4, 77u},
    {"ID3D12GraphicsCommandList3", IID_ID3D12GraphicsCommandList3, 68u},
    {"ID3D12GraphicsCommandList2", IID_ID3D12GraphicsCommandList2, 67u},
    {"ID3D12GraphicsCommandList1", IID_ID3D12GraphicsCommandList1, 66u},
    {"ID3D12GraphicsCommandList", IID_ID3D12GraphicsCommandList, 60u},
};

constexpr size_t kSwapChainBaseSlots = 18u;
const D3D12InterfaceVtableLevel kSwapChainLevels[] = {
    {"IDXGISwapChain4", IID_IDXGISwapChain4, 41u},
    {"IDXGISwapChain3", IID_IDXGISwapChain3, 40u},
    {"IDXGISwapChain2", IID_IDXGISwapChain2, 36u},
    {"IDXGISwapChain1", IID_IDXGISwapChain1, 29u},
    {"IDXGISwapChain", IID_IDXGISwapChain, 18u},
};

constexpr size_t kFactoryBaseSlots = 12u;
const D3D12InterfaceVtableLevel kFactoryLevels[] = {
    {"IDXGIFactory7", IID_IDXGIFactory7, 32u},
    {"IDXGIFactory6", IID_IDXGIFactory6, 30u},
    {"IDXGIFactory5", IID_IDXGIFactory5, 29u},
    {"IDXGIFactory4", IID_IDXGIFactory4, 28u},
    {"IDXGIFactory3", IID_IDXGIFactory3, 26u},
    {"IDXGIFactory2", IID_IDXGIFactory2, 25u},
    {"IDXGIFactory1", IID_IDXGIFactory1, 14u},
    {"IDXGIFactory", IID_IDXGIFactory, 12u},
};

constexpr size_t kQueueSlots = 19u;
const D3D12InterfaceVtableLevel kQueueLevels[] = {
    {"ID3D12CommandQueue", IID_ID3D12CommandQueue, 19u},
};

/* Device slots. */
constexpr size_t kDevSlotCreateCommandQueue = 8u;
constexpr size_t kDevSlotCreateCommandAllocator = 9u;
constexpr size_t kDevSlotCreateGraphicsPipelineState = 10u;
constexpr size_t kDevSlotCreateComputePipelineState = 11u;
constexpr size_t kDevSlotCreateCommandList = 12u;
constexpr size_t kDevSlotCreateDescriptorHeap = 14u;
constexpr size_t kDevSlotGetDescriptorHandleIncrementSize = 15u;
constexpr size_t kDevSlotCreateRootSignature = 16u;
constexpr size_t kDevSlotCreateRenderTargetView = 20u;
constexpr size_t kDevSlotCreateDepthStencilView = 21u;
constexpr size_t kDevSlotCreateCommittedResource = 27u;

/* Command queue slots. */
constexpr size_t kQueueSlotExecuteCommandLists = 10u;

/* Graphics command list slots. */
constexpr size_t kListSlotClose = 9u;
constexpr size_t kListSlotReset = 10u;
constexpr size_t kListSlotDrawInstanced = 12u;
constexpr size_t kListSlotDrawIndexedInstanced = 13u;
constexpr size_t kListSlotDispatch = 14u;
constexpr size_t kListSlotIASetPrimitiveTopology = 20u;
constexpr size_t kListSlotSetPipelineState = 25u;
constexpr size_t kListSlotResourceBarrier = 26u;
constexpr size_t kListSlotSetDescriptorHeaps = 28u;
constexpr size_t kListSlotSetComputeRootSignature = 29u;
constexpr size_t kListSlotSetGraphicsRootSignature = 30u;
constexpr size_t kListSlotOMSetRenderTargets = 46u;
constexpr size_t kListSlotClearDepthStencilView = 47u;
constexpr size_t kListSlotClearRenderTargetView = 48u;
constexpr size_t kListSlotBeginRenderPass = 68u;
constexpr size_t kListSlotEndRenderPass = 69u;

/* Swapchain / factory slots. */
constexpr size_t kSwapSlotPresent = 8u;
constexpr size_t kSwapSlotGetBuffer = 9u;
constexpr size_t kSwapSlotPresent1 = 22u;
constexpr size_t kFactorySlotCreateSwapChain = 10u;
constexpr size_t kFactorySlotCreateSwapChainForHwnd = 15u;
constexpr size_t kFactorySlotCreateSwapChainForComposition = 24u;

thread_local int g_suppress_depth = 0;

void suppress_hooks() { ++g_suppress_depth; }
void unsuppress_hooks() { --g_suppress_depth; }
bool hooks_suppressed() { return g_suppress_depth > 0; }

struct SuppressGuard {
  SuppressGuard() { suppress_hooks(); }
  ~SuppressGuard() { unsuppress_hooks(); }
  SuppressGuard(const SuppressGuard&) = delete;
  SuppressGuard& operator=(const SuppressGuard&) = delete;
};

std::mutex g_install_mutex;
std::mutex g_vtable_mutex;
std::mutex g_teardown_warning_mutex;
std::vector<std::string> g_teardown_warnings;
std::atomic<bool> g_hooks_enabled{true};

struct VtablePatch {
  void** hooked_vtable = nullptr;
  void* original_vtable = nullptr;
};

std::unordered_map<const void*, VtablePatch> g_patched_vtables;

std::string pointer_text(const void* pointer) {
  char buffer[32];
  std::snprintf(buffer, sizeof(buffer), "0x%llx",
                static_cast<unsigned long long>(
                    reinterpret_cast<uintptr_t>(pointer)));
  return std::string(buffer);
}

void record_warning_internal(const std::string& warning) {
  std::lock_guard<std::mutex> lock(g_teardown_warning_mutex);
  g_teardown_warnings.push_back(warning);
}

/* --------------------------------------------------------- hook typedefs */

using CreateCommandQueueFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, const D3D12_COMMAND_QUEUE_DESC*, REFIID, void**);
using CreateCommandAllocatorFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, D3D12_COMMAND_LIST_TYPE, REFIID, void**);
using CreateGraphicsPipelineStateFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, const D3D12_GRAPHICS_PIPELINE_STATE_DESC*, REFIID, void**);
using CreateComputePipelineStateFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, const D3D12_COMPUTE_PIPELINE_STATE_DESC*, REFIID, void**);
using CreateCommandListFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, UINT, D3D12_COMMAND_LIST_TYPE, ID3D12CommandAllocator*,
    ID3D12PipelineState*, REFIID, void**);
using CreateDescriptorHeapFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, const D3D12_DESCRIPTOR_HEAP_DESC*, REFIID, void**);
using CreateRootSignatureFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, UINT, const void*, SIZE_T, REFIID, void**);
using CreateRenderTargetViewFn = void(STDMETHODCALLTYPE*)(
    ID3D12Device*, ID3D12Resource*,
    const D3D12_RENDER_TARGET_VIEW_DESC*, D3D12_CPU_DESCRIPTOR_HANDLE);
using CreateDepthStencilViewFn = void(STDMETHODCALLTYPE*)(
    ID3D12Device*, ID3D12Resource*,
    const D3D12_DEPTH_STENCIL_VIEW_DESC*, D3D12_CPU_DESCRIPTOR_HANDLE);
using CreateCommittedResourceFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12Device*, const D3D12_HEAP_PROPERTIES*, D3D12_HEAP_FLAGS,
    const D3D12_RESOURCE_DESC*, D3D12_RESOURCE_STATES,
    const D3D12_CLEAR_VALUE*, REFIID, void**);

using ExecuteCommandListsFn = void(STDMETHODCALLTYPE*)(
    ID3D12CommandQueue*, UINT, ID3D12CommandList* const*);

using ListResetFn = HRESULT(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, ID3D12CommandAllocator*,
    ID3D12PipelineState*);
using DrawInstancedFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, UINT, UINT, UINT, UINT);
using DrawIndexedInstancedFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, UINT, UINT, UINT, INT, UINT);
using DispatchFn = void(STDMETHODCALLTYPE*)(ID3D12GraphicsCommandList*, UINT,
                                            UINT, UINT);
using IASetPrimitiveTopologyFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, D3D12_PRIMITIVE_TOPOLOGY);
using SetPipelineStateFn = void(STDMETHODCALLTYPE*)(ID3D12GraphicsCommandList*,
                                                    ID3D12PipelineState*);
using ResourceBarrierFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, UINT, const D3D12_RESOURCE_BARRIER*);
using SetDescriptorHeapsFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, UINT, ID3D12DescriptorHeap* const*);
using SetRootSignatureFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, ID3D12RootSignature*);
using OMSetRenderTargetsFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, UINT, const D3D12_CPU_DESCRIPTOR_HANDLE*, BOOL,
    const D3D12_CPU_DESCRIPTOR_HANDLE*);
using ClearDepthStencilViewFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, D3D12_CPU_DESCRIPTOR_HANDLE,
    D3D12_CLEAR_FLAGS, FLOAT, UINT8);
using ClearRenderTargetViewFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, D3D12_CPU_DESCRIPTOR_HANDLE, const FLOAT[4],
    UINT, const D3D12_RECT*);
using BeginRenderPassFn = void(STDMETHODCALLTYPE*)(
    ID3D12GraphicsCommandList*, UINT,
    const D3D12_RENDER_PASS_RENDER_TARGET_DESC*,
    const D3D12_RENDER_PASS_DEPTH_STENCIL_DESC*, D3D12_RENDER_PASS_FLAGS);
using EndRenderPassFn = void(STDMETHODCALLTYPE*)(ID3D12GraphicsCommandList*);

using SwapChainPresentFn = HRESULT(STDMETHODCALLTYPE*)(IDXGISwapChain*, UINT,
                                                       UINT);
using SwapChainPresent1Fn = HRESULT(STDMETHODCALLTYPE*)(
    IDXGISwapChain1*, UINT, UINT, const DXGI_PRESENT_PARAMETERS*);
using SwapChainGetBufferFn = HRESULT(STDMETHODCALLTYPE*)(IDXGISwapChain*, UINT,
                                                         REFIID, void**);

using FactoryCreateSwapChainFn = HRESULT(STDMETHODCALLTYPE*)(
    IDXGIFactory*, IUnknown*, DXGI_SWAP_CHAIN_DESC*, IDXGISwapChain**);
using FactoryCreateSwapChainForHwndFn = HRESULT(STDMETHODCALLTYPE*)(
    IDXGIFactory2*, IUnknown*, HWND, const DXGI_SWAP_CHAIN_DESC1*,
    const DXGI_SWAP_CHAIN_FULLSCREEN_DESC*, IDXGIOutput*, IDXGISwapChain1**);
using FactoryCreateSwapChainForCompositionFn = HRESULT(STDMETHODCALLTYPE*)(
    IDXGIFactory2*, IUnknown*, const DXGI_SWAP_CHAIN_DESC1*, IDXGIOutput*,
    IDXGISwapChain1**);

/* Saved real implementations, captured once from the first object vtable. */
CreateCommandQueueFn g_orig_create_queue = nullptr;
CreateCommandAllocatorFn g_orig_create_allocator = nullptr;
CreateGraphicsPipelineStateFn g_orig_create_graphics_pso = nullptr;
CreateComputePipelineStateFn g_orig_create_compute_pso = nullptr;
CreateCommandListFn g_orig_create_list = nullptr;
CreateDescriptorHeapFn g_orig_create_heap = nullptr;
CreateRootSignatureFn g_orig_create_root_signature = nullptr;
CreateRenderTargetViewFn g_orig_create_rtv = nullptr;
CreateDepthStencilViewFn g_orig_create_dsv = nullptr;
CreateCommittedResourceFn g_orig_create_committed_resource = nullptr;

ExecuteCommandListsFn g_orig_execute_command_lists = nullptr;

ListResetFn g_orig_list_reset = nullptr;
DrawInstancedFn g_orig_draw_instanced = nullptr;
DrawIndexedInstancedFn g_orig_draw_indexed_instanced = nullptr;
DispatchFn g_orig_dispatch = nullptr;
IASetPrimitiveTopologyFn g_orig_list_topology = nullptr;
SetPipelineStateFn g_orig_set_pipeline_state = nullptr;
ResourceBarrierFn g_orig_resource_barrier = nullptr;
SetDescriptorHeapsFn g_orig_set_descriptor_heaps = nullptr;
SetRootSignatureFn g_orig_set_compute_root_signature = nullptr;
SetRootSignatureFn g_orig_set_graphics_root_signature = nullptr;
OMSetRenderTargetsFn g_orig_om_set_render_targets = nullptr;
ClearDepthStencilViewFn g_orig_clear_dsv = nullptr;
ClearRenderTargetViewFn g_orig_clear_rtv = nullptr;
BeginRenderPassFn g_orig_begin_render_pass = nullptr;
EndRenderPassFn g_orig_end_render_pass = nullptr;

SwapChainPresentFn g_orig_swapchain_present = nullptr;
SwapChainPresent1Fn g_orig_swapchain_present1 = nullptr;
SwapChainGetBufferFn g_orig_swapchain_get_buffer = nullptr;

FactoryCreateSwapChainFn g_orig_create_swapchain = nullptr;
FactoryCreateSwapChainForHwndFn g_orig_create_swapchain_for_hwnd = nullptr;
FactoryCreateSwapChainForCompositionFn
    g_orig_create_swapchain_for_composition = nullptr;

/* ------------------------------------------------------ resource helpers */

uint32_t find_id_lockedless(const void* pointer) {
  if (pointer == nullptr) {
    return 0u;
  }
  return global_d3d12_capture_state().find_resource(d3d12_pointer_key(pointer));
}

uint32_t find_descriptor_id(D3D12_CPU_DESCRIPTOR_HANDLE handle) {
  if (handle.ptr == 0) {
    return 0u;
  }
  return global_d3d12_capture_state().find_resource(
      static_cast<uint64_t>(handle.ptr));
}

std::atomic<UINT> g_rtv_descriptor_increment{0};

std::vector<uint32_t> resolve_render_target_ids(
    UINT num_rtvs, const D3D12_CPU_DESCRIPTOR_HANDLE* rtvs,
    BOOL single_handle_range) {
  std::vector<uint32_t> ids;
  ids.reserve(num_rtvs);
  if (rtvs == nullptr) {
    ids.assign(num_rtvs, 0u);
    return ids;
  }
  if (!single_handle_range) {
    for (UINT i = 0; i < num_rtvs; ++i) {
      ids.push_back(find_descriptor_id(rtvs[i]));
    }
    return ids;
  }
  // With RTsSingleHandleToDescriptorRange only rtvs[0] is valid; the remaining
  // descriptors are contiguous at rtvs[0] + i * RTV increment size. Never read
  // rtvs[1..] in this mode.
  const UINT increment = g_rtv_descriptor_increment.load(
      std::memory_order_acquire);
  for (UINT i = 0; i < num_rtvs; ++i) {
    if (i == 0) {
      ids.push_back(find_descriptor_id(rtvs[0]));
    } else if (increment != 0u) {
      D3D12_CPU_DESCRIPTOR_HANDLE handle = rtvs[0];
      handle.ptr += static_cast<SIZE_T>(i) * increment;
      ids.push_back(find_descriptor_id(handle));
    } else {
      ids.push_back(0u);
    }
  }
  return ids;
}

const char* dimension_name(D3D12_RESOURCE_DIMENSION dimension) noexcept {
  switch (dimension) {
    case D3D12_RESOURCE_DIMENSION_BUFFER:
      return "buffer";
    case D3D12_RESOURCE_DIMENSION_TEXTURE1D:
      return "texture1d";
    case D3D12_RESOURCE_DIMENSION_TEXTURE2D:
      return "texture2d";
    case D3D12_RESOURCE_DIMENSION_TEXTURE3D:
      return "texture3d";
    default:
      return "resource";
  }
}

ResourceRecord make_resource_record_from_desc(const D3D12_RESOURCE_DESC& desc) {
  ResourceRecord record;
  if (desc.Dimension == D3D12_RESOURCE_DIMENSION_BUFFER) {
    record.kind = "buffer";
    record.length = desc.Width;
  } else {
    record.kind = dimension_name(desc.Dimension);
    const uint64_t max_u32 = std::numeric_limits<uint32_t>::max();
    record.width =
        static_cast<uint32_t>(std::min<uint64_t>(desc.Width, max_u32));
    record.height = desc.Height;
    record.depth = desc.DepthOrArraySize;
    record.format = d3d12_dxgi_format_name(desc.Format);
  }
  record.details = nlohmann::json::object();
  record.details["dimension"] = static_cast<uint32_t>(desc.Dimension);
  record.details["dimension_name"] = dimension_name(desc.Dimension);
  record.details["alignment"] = desc.Alignment;
  record.details["width"] = desc.Width;
  record.details["height"] = desc.Height;
  record.details["depth_or_array_size"] = desc.DepthOrArraySize;
  record.details["mip_levels"] = desc.MipLevels;
  record.details["format_code"] = static_cast<uint32_t>(desc.Format);
  record.details["sample_count"] = desc.SampleDesc.Count;
  record.details["sample_quality"] = desc.SampleDesc.Quality;
  record.details["layout"] = static_cast<uint32_t>(desc.Layout);
  record.details["flags"] = static_cast<uint32_t>(desc.Flags);
  return record;
}

void register_view_resource(D3D12_CPU_DESCRIPTOR_HANDLE handle,
                            ID3D12Resource* resource, const char* kind,
                            DXGI_FORMAT format_override) {
  if (handle.ptr == 0) {
    return;
  }
  ResourceRecord record;
  record.kind = kind;
  record.name = kind;
  const uint32_t resource_id = d3d12_ensure_resource_for(resource);
  DXGI_FORMAT format = format_override;
  D3D12_RESOURCE_DESC desc{};
  bool have_desc = false;
  if (resource != nullptr) {
    resource->GetDesc(&desc);
    have_desc = true;
    if (format == DXGI_FORMAT_UNKNOWN) {
      format = desc.Format;
    }
    if (desc.Dimension == D3D12_RESOURCE_DIMENSION_BUFFER) {
      record.length = desc.Width;
    } else {
      const uint64_t max_u32 = std::numeric_limits<uint32_t>::max();
      record.width =
          static_cast<uint32_t>(std::min<uint64_t>(desc.Width, max_u32));
      record.height = desc.Height;
    }
  }
  record.format = d3d12_dxgi_format_name(format);
  record.details = nlohmann::json::object();
  record.details["texture_id"] = resource_id;
  record.details["format_code"] = static_cast<uint32_t>(format);
  record.details["handle"] = static_cast<uint64_t>(handle.ptr);
  if (have_desc) {
    record.details["dimension"] = static_cast<uint32_t>(desc.Dimension);
  }
  global_d3d12_capture_state().register_resource(
      static_cast<uint64_t>(handle.ptr), record);
}

uint32_t register_device_child(const void* pointer, const char* kind,
                               const char* name, nlohmann::json details) {
  ResourceRecord record;
  record.kind = kind;
  record.name = name;
  record.details = std::move(details);
  return global_d3d12_capture_state().register_resource(
      d3d12_pointer_key(pointer), record);
}

/* --------------------------------------------------------- device hooks */

HRESULT STDMETHODCALLTYPE Hook_CreateCommandQueue(
    ID3D12Device* self, const D3D12_COMMAND_QUEUE_DESC* desc, REFIID riid,
    void** ppCommandQueue) {
  if (g_orig_create_queue == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_queue(self, desc, riid, ppCommandQueue);
  }
  const HRESULT hr = g_orig_create_queue(self, desc, riid, ppCommandQueue);
  if (SUCCEEDED(hr) && ppCommandQueue != nullptr &&
      *ppCommandQueue != nullptr) {
    try {
      nlohmann::json details = nlohmann::json::object();
      if (desc != nullptr) {
        details["type"] = static_cast<uint32_t>(desc->Type);
        details["priority"] = static_cast<int32_t>(desc->Priority);
        details["flags"] = static_cast<uint32_t>(desc->Flags);
        details["node_mask"] = desc->NodeMask;
      }
      register_device_child(*ppCommandQueue, "command_queue", "command_queue",
                            std::move(details));
      d3d12_install_command_queue_hooks(
          reinterpret_cast<ID3D12CommandQueue*>(*ppCommandQueue));
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateCommandAllocator(
    ID3D12Device* self, D3D12_COMMAND_LIST_TYPE type, REFIID riid,
    void** ppCommandAllocator) {
  if (g_orig_create_allocator == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_allocator(self, type, riid, ppCommandAllocator);
  }
  const HRESULT hr =
      g_orig_create_allocator(self, type, riid, ppCommandAllocator);
  if (SUCCEEDED(hr) && ppCommandAllocator != nullptr &&
      *ppCommandAllocator != nullptr) {
    try {
      nlohmann::json details = nlohmann::json::object();
      details["type"] = static_cast<uint32_t>(type);
      register_device_child(*ppCommandAllocator, "command_allocator",
                            "command_allocator", std::move(details));
    } catch (...) {
    }
  }
  return hr;
}

uint32_t root_signature_id_from_pointer(ID3D12RootSignature* root) {
  if (root == nullptr) {
    return 0u;
  }
  return find_id_lockedless(root);
}

HRESULT STDMETHODCALLTYPE Hook_CreateGraphicsPipelineState(
    ID3D12Device* self, const D3D12_GRAPHICS_PIPELINE_STATE_DESC* desc,
    REFIID riid, void** ppPipelineState) {
  if (g_orig_create_graphics_pso == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_graphics_pso(self, desc, riid, ppPipelineState);
  }
  const HRESULT hr =
      g_orig_create_graphics_pso(self, desc, riid, ppPipelineState);
  if (SUCCEEDED(hr) && ppPipelineState != nullptr &&
      *ppPipelineState != nullptr) {
    try {
      nlohmann::json details = nlohmann::json::object();
      details["type"] = "graphics";
      if (desc != nullptr) {
        details["root_signature"] = root_signature_id_from_pointer(
            desc->pRootSignature);
        details["sample_count"] =
            desc->SampleDesc.Count;
        details["sample_quality"] = desc->SampleDesc.Quality;
        details["dsv_format"] =
            d3d12_dxgi_format_name(desc->DSVFormat);
        details["dsv_format_code"] =
            static_cast<uint32_t>(desc->DSVFormat);
        details["num_render_targets"] = desc->NumRenderTargets;
        details["node_mask"] = desc->NodeMask;
        details["flags"] = static_cast<uint32_t>(desc->Flags);
        nlohmann::json formats = nlohmann::json::array();
        const UINT count =
            desc->NumRenderTargets > 8u ? 8u : desc->NumRenderTargets;
        for (UINT i = 0; i < count; ++i) {
          formats.push_back(
              d3d12_dxgi_format_name(desc->RTVFormats[i]));
        }
        details["rtv_formats"] = std::move(formats);
      }
      register_device_child(*ppPipelineState, "pipeline_state",
                            "graphics_pipeline_state", std::move(details));
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateComputePipelineState(
    ID3D12Device* self, const D3D12_COMPUTE_PIPELINE_STATE_DESC* desc,
    REFIID riid, void** ppPipelineState) {
  if (g_orig_create_compute_pso == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_compute_pso(self, desc, riid, ppPipelineState);
  }
  const HRESULT hr =
      g_orig_create_compute_pso(self, desc, riid, ppPipelineState);
  if (SUCCEEDED(hr) && ppPipelineState != nullptr &&
      *ppPipelineState != nullptr) {
    try {
      nlohmann::json details = nlohmann::json::object();
      details["type"] = "compute";
      if (desc != nullptr) {
        details["root_signature"] = root_signature_id_from_pointer(
            desc->pRootSignature);
        details["node_mask"] = desc->NodeMask;
        details["flags"] = static_cast<uint32_t>(desc->Flags);
      }
      register_device_child(*ppPipelineState, "pipeline_state",
                            "compute_pipeline_state", std::move(details));
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateCommandList(
    ID3D12Device* self, UINT node_mask, D3D12_COMMAND_LIST_TYPE type,
    ID3D12CommandAllocator* allocator, ID3D12PipelineState* initial_state,
    REFIID riid, void** ppCommandList) {
  if (g_orig_create_list == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_list(self, node_mask, type, allocator, initial_state,
                              riid, ppCommandList);
  }
  const HRESULT hr = g_orig_create_list(self, node_mask, type, allocator,
                                        initial_state, riid, ppCommandList);
  if (SUCCEEDED(hr) && ppCommandList != nullptr &&
      *ppCommandList != nullptr) {
    try {
      const uint32_t initial_pipeline_id = find_id_lockedless(initial_state);
      nlohmann::json details = nlohmann::json::object();
      details["type"] = static_cast<uint32_t>(type);
      details["node_mask"] = node_mask;
      details["command_allocator"] = find_id_lockedless(allocator);
      details["initial_pipeline_state"] = initial_pipeline_id;
      register_device_child(*ppCommandList, "command_list", "graphics_list",
                            std::move(details));
      if (initial_pipeline_id != 0u) {
        global_d3d12_capture_state().bind_pipeline_state(
            d3d12_pointer_key(*ppCommandList), initial_pipeline_id);
      }
      d3d12_install_command_list_hooks(
          reinterpret_cast<ID3D12GraphicsCommandList*>(*ppCommandList));
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateDescriptorHeap(
    ID3D12Device* self, const D3D12_DESCRIPTOR_HEAP_DESC* desc, REFIID riid,
    void** ppDescriptorHeap) {
  if (g_orig_create_heap == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_heap(self, desc, riid, ppDescriptorHeap);
  }
  const HRESULT hr =
      g_orig_create_heap(self, desc, riid, ppDescriptorHeap);
  if (SUCCEEDED(hr) && ppDescriptorHeap != nullptr &&
      *ppDescriptorHeap != nullptr) {
    try {
      nlohmann::json details = nlohmann::json::object();
      if (desc != nullptr) {
        details["type"] = static_cast<uint32_t>(desc->Type);
        details["num_descriptors"] = desc->NumDescriptors;
        details["flags"] = static_cast<uint32_t>(desc->Flags);
        details["node_mask"] = desc->NodeMask;
        if (self != nullptr) {
          details["descriptor_size"] =
              self->GetDescriptorHandleIncrementSize(desc->Type);
        }
      }
      register_device_child(*ppDescriptorHeap, "descriptor_heap",
                            "descriptor_heap", std::move(details));
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateRootSignature(
    ID3D12Device* self, UINT node_mask, const void* blob, SIZE_T blob_length,
    REFIID riid, void** ppRootSignature) {
  if (g_orig_create_root_signature == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_root_signature(self, node_mask, blob, blob_length,
                                        riid, ppRootSignature);
  }
  const HRESULT hr =
      g_orig_create_root_signature(self, node_mask, blob, blob_length, riid,
                                   ppRootSignature);
  if (SUCCEEDED(hr) && ppRootSignature != nullptr &&
      *ppRootSignature != nullptr) {
    try {
      ResourceRecord record;
      record.kind = "root_signature";
      record.name = "root_signature";
      record.length = static_cast<uint64_t>(blob_length);
      record.details = nlohmann::json::object();
      record.details["node_mask"] = node_mask;
      record.details["blob_length"] =
          static_cast<uint64_t>(blob_length);
      global_d3d12_capture_state().register_resource(
          d3d12_pointer_key(*ppRootSignature), record);
    } catch (...) {
    }
  }
  return hr;
}

void STDMETHODCALLTYPE Hook_CreateRenderTargetView(
    ID3D12Device* self, ID3D12Resource* resource,
    const D3D12_RENDER_TARGET_VIEW_DESC* desc,
    D3D12_CPU_DESCRIPTOR_HANDLE rtv) {
  if (g_orig_create_rtv == nullptr) {
    return;
  }
  if (hooks_suppressed()) {
    g_orig_create_rtv(self, resource, desc, rtv);
    return;
  }
  g_orig_create_rtv(self, resource, desc, rtv);
  try {
    const DXGI_FORMAT format =
        desc != nullptr ? desc->Format : DXGI_FORMAT_UNKNOWN;
    register_view_resource(rtv, resource, "rtv", format);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_CreateDepthStencilView(
    ID3D12Device* self, ID3D12Resource* resource,
    const D3D12_DEPTH_STENCIL_VIEW_DESC* desc,
    D3D12_CPU_DESCRIPTOR_HANDLE dsv) {
  if (g_orig_create_dsv == nullptr) {
    return;
  }
  if (hooks_suppressed()) {
    g_orig_create_dsv(self, resource, desc, dsv);
    return;
  }
  g_orig_create_dsv(self, resource, desc, dsv);
  try {
    const DXGI_FORMAT format =
        desc != nullptr ? desc->Format : DXGI_FORMAT_UNKNOWN;
    register_view_resource(dsv, resource, "dsv", format);
  } catch (...) {
  }
}

HRESULT STDMETHODCALLTYPE Hook_CreateCommittedResource(
    ID3D12Device* self, const D3D12_HEAP_PROPERTIES* heap_properties,
    D3D12_HEAP_FLAGS heap_flags, const D3D12_RESOURCE_DESC* desc,
    D3D12_RESOURCE_STATES initial_state,
    const D3D12_CLEAR_VALUE* clear_value, REFIID riid,
    void** ppvResource) {
  if (g_orig_create_committed_resource == nullptr) {
    return E_FAIL;
  }
  if (hooks_suppressed()) {
    return g_orig_create_committed_resource(
        self, heap_properties, heap_flags, desc, initial_state, clear_value,
        riid, ppvResource);
  }
  const HRESULT hr = g_orig_create_committed_resource(
      self, heap_properties, heap_flags, desc, initial_state, clear_value, riid,
      ppvResource);
  if (SUCCEEDED(hr) && ppvResource != nullptr && *ppvResource != nullptr &&
      desc != nullptr) {
    try {
      ResourceRecord record = make_resource_record_from_desc(*desc);
      record.details["heap_type"] = static_cast<uint32_t>(
          heap_properties != nullptr ? heap_properties->Type : 0u);
      record.details["heap_flags"] = static_cast<uint32_t>(heap_flags);
      record.details["initial_state"] = static_cast<uint32_t>(initial_state);
      global_d3d12_capture_state().register_resource(
          d3d12_pointer_key(*ppvResource), record);
    } catch (...) {
    }
  }
  return hr;
}

/* ---------------------------------------------------- command queue hook */

void STDMETHODCALLTYPE Hook_ExecuteCommandLists(
    ID3D12CommandQueue* self, UINT num_command_lists,
    ID3D12CommandList* const* command_lists) {
  if (g_orig_execute_command_lists == nullptr) {
    return;
  }
  if (hooks_suppressed()) {
    g_orig_execute_command_lists(self, num_command_lists, command_lists);
    return;
  }
  g_orig_execute_command_lists(self, num_command_lists, command_lists);
  try {
    std::vector<uint32_t> ids;
    ids.reserve(num_command_lists);
    for (UINT i = 0; i < num_command_lists; ++i) {
      ids.push_back(find_id_lockedless(
          command_lists != nullptr ? command_lists[i] : nullptr));
    }
    global_d3d12_capture_state().record_execute_command_lists(
        d3d12_pointer_key(self), ids);
  } catch (...) {
  }
}

/* -------------------------------------------------- command list hooks */

HRESULT STDMETHODCALLTYPE Hook_ListReset(
    ID3D12GraphicsCommandList* self, ID3D12CommandAllocator* allocator,
    ID3D12PipelineState* initial_state) {
  if (g_orig_list_reset == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_list_reset(self, allocator, initial_state);
  if (SUCCEEDED(hr)) {
    try {
      const uint64_t key = d3d12_pointer_key(self);
      global_d3d12_capture_state().reset_command_list_state(key);
      if (initial_state != nullptr) {
        global_d3d12_capture_state().bind_pipeline_state(
            key, find_id_lockedless(initial_state));
      }
    } catch (...) {
    }
  }
  return hr;
}

void STDMETHODCALLTYPE Hook_DrawInstanced(
    ID3D12GraphicsCommandList* self, UINT vertex_count,
    UINT instance_count, UINT start_vertex, UINT start_instance) {
  if (g_orig_draw_instanced == nullptr) {
    return;
  }
  g_orig_draw_instanced(self, vertex_count, instance_count, start_vertex,
                        start_instance);
  try {
    global_d3d12_capture_state().record_draw(
        d3d12_pointer_key(self), "DrawInstanced", vertex_count, 0u,
        start_vertex, 0u, 0, instance_count, start_instance);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_DrawIndexedInstanced(
    ID3D12GraphicsCommandList* self, UINT index_count, UINT instance_count,
    UINT start_index, INT base_vertex, UINT start_instance) {
  if (g_orig_draw_indexed_instanced == nullptr) {
    return;
  }
  g_orig_draw_indexed_instanced(self, index_count, instance_count, start_index,
                                base_vertex, start_instance);
  try {
    global_d3d12_capture_state().record_draw(
        d3d12_pointer_key(self), "DrawIndexedInstanced", 0u, index_count, 0u,
        start_index, base_vertex, instance_count, start_instance);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_Dispatch(ID3D12GraphicsCommandList* self, UINT x,
                                     UINT y, UINT z) {
  if (g_orig_dispatch == nullptr) {
    return;
  }
  g_orig_dispatch(self, x, y, z);
  try {
    global_d3d12_capture_state().record_dispatch(d3d12_pointer_key(self), x,
                                                 y, z);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_IASetPrimitiveTopology(
    ID3D12GraphicsCommandList* self, D3D12_PRIMITIVE_TOPOLOGY topology) {
  if (g_orig_list_topology == nullptr) {
    return;
  }
  g_orig_list_topology(self, topology);
  try {
    global_d3d12_capture_state().bind_primitive_topology(
        d3d12_pointer_key(self), static_cast<uint32_t>(topology));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_SetPipelineState(ID3D12GraphicsCommandList* self,
                                             ID3D12PipelineState* pso) {
  if (g_orig_set_pipeline_state == nullptr) {
    return;
  }
  g_orig_set_pipeline_state(self, pso);
  try {
    global_d3d12_capture_state().bind_pipeline_state(
        d3d12_pointer_key(self), find_id_lockedless(pso));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_ResourceBarrier(
    ID3D12GraphicsCommandList* self, UINT num_barriers,
    const D3D12_RESOURCE_BARRIER* barriers) {
  if (g_orig_resource_barrier == nullptr) {
    return;
  }
  g_orig_resource_barrier(self, num_barriers, barriers);
  try {
    std::vector<D3D12BarrierRecord> records;
    records.reserve(num_barriers);
    for (UINT i = 0; i < num_barriers; ++i) {
      const D3D12_RESOURCE_BARRIER& barrier = barriers[i];
      D3D12BarrierRecord record;
      record.type = static_cast<uint32_t>(barrier.Type);
      record.flags = static_cast<uint32_t>(barrier.Flags);
      if (barrier.Type == D3D12_RESOURCE_BARRIER_TYPE_TRANSITION) {
        const D3D12_RESOURCE_TRANSITION_BARRIER& transition =
            barrier.Transition;
        ID3D12Resource* resource =
            const_cast<ID3D12Resource*>(transition.pResource);
        record.resource_id = d3d12_ensure_resource_for(resource);
        record.subresource = transition.Subresource;
        record.state_before = static_cast<uint32_t>(transition.StateBefore);
        record.state_after = static_cast<uint32_t>(transition.StateAfter);
      } else if (barrier.Type == D3D12_RESOURCE_BARRIER_TYPE_ALIASING) {
        ID3D12Resource* resource =
            const_cast<ID3D12Resource*>(barrier.Aliasing.pResourceAfter);
        record.resource_id = d3d12_ensure_resource_for(resource);
      }
      records.push_back(record);
    }
    global_d3d12_capture_state().record_resource_barrier(
        d3d12_pointer_key(self), records);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_SetDescriptorHeaps(
    ID3D12GraphicsCommandList* self, UINT num_heaps,
    ID3D12DescriptorHeap* const* heaps) {
  if (g_orig_set_descriptor_heaps == nullptr) {
    return;
  }
  g_orig_set_descriptor_heaps(self, num_heaps, heaps);
  try {
    std::vector<uint32_t> ids;
    ids.reserve(num_heaps);
    for (UINT i = 0; i < num_heaps; ++i) {
      ids.push_back(find_id_lockedless(heaps != nullptr ? heaps[i] : nullptr));
    }
    global_d3d12_capture_state().bind_descriptor_heaps(
        d3d12_pointer_key(self), ids);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_SetComputeRootSignature(
    ID3D12GraphicsCommandList* self, ID3D12RootSignature* root) {
  if (g_orig_set_compute_root_signature == nullptr) {
    return;
  }
  g_orig_set_compute_root_signature(self, root);
  try {
    global_d3d12_capture_state().bind_compute_root_signature(
        d3d12_pointer_key(self), find_id_lockedless(root));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_SetGraphicsRootSignature(
    ID3D12GraphicsCommandList* self, ID3D12RootSignature* root) {
  if (g_orig_set_graphics_root_signature == nullptr) {
    return;
  }
  g_orig_set_graphics_root_signature(self, root);
  try {
    global_d3d12_capture_state().bind_graphics_root_signature(
        d3d12_pointer_key(self), find_id_lockedless(root));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_OMSetRenderTargets(
    ID3D12GraphicsCommandList* self, UINT num_rtvs,
    const D3D12_CPU_DESCRIPTOR_HANDLE* rtvs, BOOL single_handle_range,
    const D3D12_CPU_DESCRIPTOR_HANDLE* dsv) {
  if (g_orig_om_set_render_targets == nullptr) {
    return;
  }
  g_orig_om_set_render_targets(self, num_rtvs, rtvs, single_handle_range, dsv);
  try {
    const std::vector<uint32_t> ids = resolve_render_target_ids(
        num_rtvs, rtvs, single_handle_range);
    const uint32_t dsv_id =
        dsv != nullptr ? find_descriptor_id(*dsv) : 0u;
    global_d3d12_capture_state().bind_render_targets(
        d3d12_pointer_key(self), ids, dsv_id);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_ClearDepthStencilView(
    ID3D12GraphicsCommandList* self, D3D12_CPU_DESCRIPTOR_HANDLE dsv,
    D3D12_CLEAR_FLAGS clear_flags, FLOAT depth, UINT8 stencil) {
  if (g_orig_clear_dsv == nullptr) {
    return;
  }
  g_orig_clear_dsv(self, dsv, clear_flags, depth, stencil);
  try {
    global_d3d12_capture_state().record_clear_dsv(
        d3d12_pointer_key(self), find_descriptor_id(dsv),
        static_cast<uint32_t>(clear_flags), depth, stencil);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_ClearRenderTargetView(
    ID3D12GraphicsCommandList* self, D3D12_CPU_DESCRIPTOR_HANDLE rtv,
    const FLOAT color[4], UINT num_rects, const D3D12_RECT* rects) {
  if (g_orig_clear_rtv == nullptr) {
    return;
  }
  g_orig_clear_rtv(self, rtv, color, num_rects, rects);
  try {
    global_d3d12_capture_state().record_clear_rtv(
        d3d12_pointer_key(self), find_descriptor_id(rtv), color, num_rects);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_BeginRenderPass(
    ID3D12GraphicsCommandList* self, UINT num_rtvs,
    const D3D12_RENDER_PASS_RENDER_TARGET_DESC* rtvs,
    const D3D12_RENDER_PASS_DEPTH_STENCIL_DESC* dsv,
    D3D12_RENDER_PASS_FLAGS flags) {
  if (g_orig_begin_render_pass == nullptr) {
    return;
  }
  g_orig_begin_render_pass(self, num_rtvs, rtvs, dsv, flags);
  try {
    global_d3d12_capture_state().record_render_pass(
        d3d12_pointer_key(self), "BeginRenderPass", num_rtvs);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_EndRenderPass(ID3D12GraphicsCommandList* self) {
  if (g_orig_end_render_pass == nullptr) {
    return;
  }
  g_orig_end_render_pass(self);
  try {
    global_d3d12_capture_state().record_render_pass(
        d3d12_pointer_key(self), "EndRenderPass", 0u);
  } catch (...) {
  }
}

/* ------------------------------------------------------ swapchain hooks */

HRESULT STDMETHODCALLTYPE Hook_SwapChainPresent(IDXGISwapChain* self,
                                                UINT sync_interval,
                                                UINT flags) {
  if (g_orig_swapchain_present == nullptr) {
    return E_FAIL;
  }
  HRESULT hr = E_FAIL;
  {
    SuppressGuard guard;
    hr = g_orig_swapchain_present(self, sync_interval, flags);
  }
  try {
    global_d3d12_capture_state().record_present(
        find_id_lockedless(self), sync_interval, flags);
  } catch (...) {
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_SwapChainPresent1(
    IDXGISwapChain1* self, UINT sync_interval, UINT flags,
    const DXGI_PRESENT_PARAMETERS* parameters) {
  if (g_orig_swapchain_present1 == nullptr) {
    return E_FAIL;
  }
  HRESULT hr = E_FAIL;
  {
    SuppressGuard guard;
    hr = g_orig_swapchain_present1(self, sync_interval, flags, parameters);
  }
  try {
    global_d3d12_capture_state().record_present(
        find_id_lockedless(self), sync_interval, flags, "Present1");
  } catch (...) {
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_SwapChainGetBuffer(IDXGISwapChain* self,
                                                  UINT buffer, REFIID riid,
                                                  void** ppSurface) {
  if (g_orig_swapchain_get_buffer == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = g_orig_swapchain_get_buffer(self, buffer, riid, ppSurface);
  if (SUCCEEDED(hr) && ppSurface != nullptr && *ppSurface != nullptr) {
    try {
      ID3D12Resource* resource = nullptr;
      if (SUCCEEDED(static_cast<IUnknown*>(*ppSurface)
                        ->QueryInterface(IID_ID3D12Resource,
                                         reinterpret_cast<void**>(&resource))) &&
          resource != nullptr) {
        D3D12_RESOURCE_DESC desc{};
        resource->GetDesc(&desc);
        ResourceRecord record = make_resource_record_from_desc(desc);
        record.name = "backbuffer";
        record.details["swapchain"] = find_id_lockedless(self);
        record.details["buffer_index"] = buffer;
        global_d3d12_capture_state().register_resource(
            d3d12_pointer_key(resource), record);
        resource->Release();
      }
    } catch (...) {
    }
  }
  return hr;
}

/* -------------------------------------------------------- factory hooks */

bool is_d3d12_creation_device(IUnknown* device) {
  if (device == nullptr) {
    return false;
  }
  void* queried = nullptr;
  if (SUCCEEDED(device->QueryInterface(
          IID_ID3D12CommandQueue, &queried)) && queried != nullptr) {
    static_cast<IUnknown*>(queried)->Release();
    return true;
  }
  queried = nullptr;
  if (SUCCEEDED(device->QueryInterface(
          IID_ID3D12Device, reinterpret_cast<void**>(&queried))) &&
      queried != nullptr) {
    static_cast<IUnknown*>(queried)->Release();
    return true;
  }
  return false;
}

HRESULT STDMETHODCALLTYPE Hook_CreateSwapChain(IDXGIFactory* self,
                                               IUnknown* device,
                                               DXGI_SWAP_CHAIN_DESC* desc,
                                               IDXGISwapChain** ppSwapChain) {
  if (g_orig_create_swapchain == nullptr) {
    return E_FAIL;
  }
  HRESULT hr = E_FAIL;
  {
    SuppressGuard guard;
    hr = g_orig_create_swapchain(self, device, desc, ppSwapChain);
  }
  if (SUCCEEDED(hr) && ppSwapChain != nullptr && *ppSwapChain != nullptr &&
      is_d3d12_creation_device(device)) {
    try {
      d3d12_install_swapchain_hooks(*ppSwapChain);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateSwapChainForHwnd(
    IDXGIFactory2* self, IUnknown* device, HWND hwnd,
    const DXGI_SWAP_CHAIN_DESC1* desc,
    const DXGI_SWAP_CHAIN_FULLSCREEN_DESC* fullscreen_desc,
    IDXGIOutput* restrict_output, IDXGISwapChain1** ppSwapChain) {
  if (g_orig_create_swapchain_for_hwnd == nullptr) {
    return E_FAIL;
  }
  HRESULT hr = E_FAIL;
  {
    SuppressGuard guard;
    hr = g_orig_create_swapchain_for_hwnd(
        self, device, hwnd, desc, fullscreen_desc, restrict_output,
        ppSwapChain);
  }
  if (SUCCEEDED(hr) && ppSwapChain != nullptr && *ppSwapChain != nullptr &&
      is_d3d12_creation_device(device)) {
    try {
      d3d12_install_swapchain_hooks(*ppSwapChain);
    } catch (...) {
    }
  }
  return hr;
}

HRESULT STDMETHODCALLTYPE Hook_CreateSwapChainForComposition(
    IDXGIFactory2* self, IUnknown* device, const DXGI_SWAP_CHAIN_DESC1* desc,
    IDXGIOutput* restrict_output, IDXGISwapChain1** ppSwapChain) {
  if (g_orig_create_swapchain_for_composition == nullptr) {
    return E_FAIL;
  }
  HRESULT hr = E_FAIL;
  {
    SuppressGuard guard;
    hr = g_orig_create_swapchain_for_composition(
        self, device, desc, restrict_output, ppSwapChain);
  }
  if (SUCCEEDED(hr) && ppSwapChain != nullptr && *ppSwapChain != nullptr &&
      is_d3d12_creation_device(device)) {
    try {
      d3d12_install_swapchain_hooks(*ppSwapChain);
    } catch (...) {
    }
  }
  return hr;
}

}  // namespace

/* ---------------------------------------------------- public utilities */

D3D12CaptureState& global_d3d12_capture_state() {
  static D3D12CaptureState state;
  return state;
}

void record_d3d12_teardown_warning(const std::string& warning) {
  record_warning_internal(warning);
}

size_t d3d12_teardown_warning_count() {
  std::lock_guard<std::mutex> lock(g_teardown_warning_mutex);
  return g_teardown_warnings.size();
}

std::vector<std::string> d3d12_teardown_warnings() {
  std::lock_guard<std::mutex> lock(g_teardown_warning_mutex);
  return g_teardown_warnings;
}

void d3d12_reset_object_hook_registry_for_testing() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  g_patched_vtables.clear();
}

bool d3d12_interpose_vtable(
    void* object, size_t slot_count,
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
      return false;
    }
    // Address reused by a new object: re-interpose against the new table.
  }
  void** hooked = new void*[slot_count];
  for (size_t i = 0; i < slot_count; ++i) {
    hooked[i] = original_vtable[i];
  }
  for (const auto& entry : overrides) {
    if (entry.first < slot_count) {
      hooked[entry.first] = entry.second;
    }
  }
  g_patched_vtables[object] =
      VtablePatch{hooked, static_cast<void*>(original_vtable)};
  InterlockedExchangePointer(
      reinterpret_cast<PVOID volatile*>(object), static_cast<void*>(hooked));
  return true;
}

void set_d3d12_hooks_enabled(bool enabled) {
  g_hooks_enabled.store(enabled, std::memory_order_release);
}

bool d3d12_hooks_enabled() {
  return g_hooks_enabled.load(std::memory_order_acquire);
}

void d3d12_restore_object_hooks() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  for (auto it = g_patched_vtables.begin(); it != g_patched_vtables.end();) {
    void* object = const_cast<void*>(it->first);
    void* current = nullptr;
    if (!safe_read_pointer(object, current)) {
      record_d3d12_teardown_warning(
          "skipped restoring vtable for object at " + pointer_text(object) +
          ": memory is no longer accessible");
      it = g_patched_vtables.erase(it);
      continue;
    }
    if (current == it->second.hooked_vtable) {
      if (!safe_write_pointer(object, it->second.original_vtable)) {
        record_d3d12_teardown_warning(
            "failed to restore vtable for object at " + pointer_text(object) +
            ": memory is no longer writable");
      }
    } else if (current != it->second.original_vtable) {
      // The address was freed/reused or another component replaced the vptr;
      // the object is no longer ours, so do not write to it.
      record_d3d12_teardown_warning(
          "skipped restoring vtable for object at " + pointer_text(object) +
          ": vptr is no longer owned by PerfCattle");
    }
    ++it;
  }
}

size_t d3d12_verify_object_vtables_restored() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  size_t mismatches = 0;
  for (const auto& entry : g_patched_vtables) {
    void* object = const_cast<void*>(entry.first);
    void* current = nullptr;
    if (!safe_read_pointer(object, current)) {
      record_d3d12_teardown_warning(
          "skipped verifying vtable for object at " + pointer_text(object) +
          ": memory is no longer accessible");
      continue;
    }
    if (current == entry.second.hooked_vtable) {
      ++mismatches;
    } else if (current != entry.second.original_vtable) {
      record_d3d12_teardown_warning(
          "skipped verifying vtable for object at " + pointer_text(object) +
          ": vptr is no longer owned by PerfCattle");
    }
  }
  return mismatches;
}

size_t d3d12_patched_object_count() {
  std::lock_guard<std::mutex> lock(g_vtable_mutex);
  return g_patched_vtables.size();
}

D3D12VtableSizeSelection d3d12_probe_interface_vtable_size(
    void* object, const D3D12InterfaceVtableLevel* levels, size_t level_count,
    size_t fallback_slots, const char* fallback_name) {
  D3D12VtableSizeSelection selection{fallback_slots, fallback_name};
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

uint64_t d3d12_pointer_key(const void* pointer) {
  return static_cast<uint64_t>(reinterpret_cast<uintptr_t>(pointer));
}

uint32_t d3d12_resource_id_for_pointer(const void* pointer) {
  return find_id_lockedless(pointer);
}

uint32_t d3d12_register_resource_pointer(const void* pointer,
                                         const ResourceRecord& record) {
  return global_d3d12_capture_state().register_resource(
      d3d12_pointer_key(pointer), record);
}

uint32_t d3d12_ensure_resource_for(ID3D12Resource* resource) {
  if (resource == nullptr) {
    return 0u;
  }
  const uint64_t key = d3d12_pointer_key(resource);
  const uint32_t existing = global_d3d12_capture_state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  D3D12_RESOURCE_DESC desc{};
  resource->GetDesc(&desc);
  return global_d3d12_capture_state().register_resource(
      key, make_resource_record_from_desc(desc));
}

/* -------------------------------------------------------- install hooks */

void d3d12_install_device_hooks(ID3D12Device* device) {
  if (device == nullptr || !d3d12_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d12_hooks_enabled()) {
    return;
  }
  void** vtable = *reinterpret_cast<void***>(device);
  if (vtable == nullptr) {
    return;
  }
  const D3D12VtableSizeSelection selection =
      d3d12_probe_interface_vtable_size(
          device, kDeviceLevels,
          sizeof(kDeviceLevels) / sizeof(kDeviceLevels[0]), kDeviceBaseSlots,
          "ID3D12Device");
  if (kDevSlotGetDescriptorHandleIncrementSize < selection.slots) {
    const UINT increment =
        device->GetDescriptorHandleIncrementSize(D3D12_DESCRIPTOR_HEAP_TYPE_RTV);
    if (increment != 0u) {
      g_rtv_descriptor_increment.store(increment, std::memory_order_release);
    }
  }
  if (g_orig_create_queue == nullptr &&
      kDevSlotCreateCommandQueue < selection.slots) {
    g_orig_create_queue = reinterpret_cast<CreateCommandQueueFn>(
        vtable[kDevSlotCreateCommandQueue]);
    g_orig_create_allocator = reinterpret_cast<CreateCommandAllocatorFn>(
        vtable[kDevSlotCreateCommandAllocator]);
    g_orig_create_graphics_pso =
        reinterpret_cast<CreateGraphicsPipelineStateFn>(
            vtable[kDevSlotCreateGraphicsPipelineState]);
    g_orig_create_compute_pso =
        reinterpret_cast<CreateComputePipelineStateFn>(
            vtable[kDevSlotCreateComputePipelineState]);
    g_orig_create_list = reinterpret_cast<CreateCommandListFn>(
        vtable[kDevSlotCreateCommandList]);
    g_orig_create_heap = reinterpret_cast<CreateDescriptorHeapFn>(
        vtable[kDevSlotCreateDescriptorHeap]);
    g_orig_create_root_signature =
        reinterpret_cast<CreateRootSignatureFn>(
            vtable[kDevSlotCreateRootSignature]);
    g_orig_create_rtv = reinterpret_cast<CreateRenderTargetViewFn>(
        vtable[kDevSlotCreateRenderTargetView]);
    g_orig_create_dsv = reinterpret_cast<CreateDepthStencilViewFn>(
        vtable[kDevSlotCreateDepthStencilView]);
    g_orig_create_committed_resource =
        reinterpret_cast<CreateCommittedResourceFn>(
            vtable[kDevSlotCreateCommittedResource]);
  }
  const std::vector<std::pair<size_t, void*>> overrides = {
      {kDevSlotCreateCommandQueue,
       reinterpret_cast<void*>(&Hook_CreateCommandQueue)},
      {kDevSlotCreateCommandAllocator,
       reinterpret_cast<void*>(&Hook_CreateCommandAllocator)},
      {kDevSlotCreateGraphicsPipelineState,
       reinterpret_cast<void*>(&Hook_CreateGraphicsPipelineState)},
      {kDevSlotCreateComputePipelineState,
       reinterpret_cast<void*>(&Hook_CreateComputePipelineState)},
      {kDevSlotCreateCommandList,
       reinterpret_cast<void*>(&Hook_CreateCommandList)},
      {kDevSlotCreateDescriptorHeap,
       reinterpret_cast<void*>(&Hook_CreateDescriptorHeap)},
      {kDevSlotCreateRootSignature,
       reinterpret_cast<void*>(&Hook_CreateRootSignature)},
      {kDevSlotCreateRenderTargetView,
       reinterpret_cast<void*>(&Hook_CreateRenderTargetView)},
      {kDevSlotCreateDepthStencilView,
       reinterpret_cast<void*>(&Hook_CreateDepthStencilView)},
      {kDevSlotCreateCommittedResource,
       reinterpret_cast<void*>(&Hook_CreateCommittedResource)},
  };
  d3d12_interpose_vtable(device, selection.slots, overrides);
}

void d3d12_install_command_queue_hooks(ID3D12CommandQueue* queue) {
  if (queue == nullptr || !d3d12_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d12_hooks_enabled()) {
    return;
  }
  void** vtable = *reinterpret_cast<void***>(queue);
  if (vtable == nullptr) {
    return;
  }
  const D3D12VtableSizeSelection selection =
      d3d12_probe_interface_vtable_size(
          queue, kQueueLevels,
          sizeof(kQueueLevels) / sizeof(kQueueLevels[0]), kQueueSlots,
          "ID3D12CommandQueue");
  if (g_orig_execute_command_lists == nullptr &&
      kQueueSlotExecuteCommandLists < selection.slots) {
    g_orig_execute_command_lists = reinterpret_cast<ExecuteCommandListsFn>(
        vtable[kQueueSlotExecuteCommandLists]);
  }
  const std::vector<std::pair<size_t, void*>> overrides = {
      {kQueueSlotExecuteCommandLists,
       reinterpret_cast<void*>(&Hook_ExecuteCommandLists)},
  };
  d3d12_interpose_vtable(queue, selection.slots, overrides);
}

void d3d12_install_command_list_hooks(ID3D12GraphicsCommandList* list) {
  if (list == nullptr || !d3d12_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d12_hooks_enabled()) {
    return;
  }
  void** vtable = *reinterpret_cast<void***>(list);
  if (vtable == nullptr) {
    return;
  }
  const D3D12VtableSizeSelection selection =
      d3d12_probe_interface_vtable_size(
          list, kCommandListLevels,
          sizeof(kCommandListLevels) / sizeof(kCommandListLevels[0]),
          kCommandListBaseSlots, "ID3D12GraphicsCommandList");
  auto capture = [&](size_t slot) -> void* {
    return slot < selection.slots ? vtable[slot] : nullptr;
  };
  if (g_orig_list_reset == nullptr) {
    g_orig_list_reset =
        reinterpret_cast<ListResetFn>(capture(kListSlotReset));
    g_orig_draw_instanced =
        reinterpret_cast<DrawInstancedFn>(capture(kListSlotDrawInstanced));
    g_orig_draw_indexed_instanced =
        reinterpret_cast<DrawIndexedInstancedFn>(
            capture(kListSlotDrawIndexedInstanced));
    g_orig_dispatch =
        reinterpret_cast<DispatchFn>(capture(kListSlotDispatch));
    g_orig_list_topology = reinterpret_cast<IASetPrimitiveTopologyFn>(
        capture(kListSlotIASetPrimitiveTopology));
    g_orig_set_pipeline_state = reinterpret_cast<SetPipelineStateFn>(
        capture(kListSlotSetPipelineState));
    g_orig_resource_barrier = reinterpret_cast<ResourceBarrierFn>(
        capture(kListSlotResourceBarrier));
    g_orig_set_descriptor_heaps = reinterpret_cast<SetDescriptorHeapsFn>(
        capture(kListSlotSetDescriptorHeaps));
    g_orig_set_compute_root_signature =
        reinterpret_cast<SetRootSignatureFn>(
            capture(kListSlotSetComputeRootSignature));
    g_orig_set_graphics_root_signature =
        reinterpret_cast<SetRootSignatureFn>(
            capture(kListSlotSetGraphicsRootSignature));
    g_orig_om_set_render_targets = reinterpret_cast<OMSetRenderTargetsFn>(
        capture(kListSlotOMSetRenderTargets));
    g_orig_clear_dsv = reinterpret_cast<ClearDepthStencilViewFn>(
        capture(kListSlotClearDepthStencilView));
    g_orig_clear_rtv = reinterpret_cast<ClearRenderTargetViewFn>(
        capture(kListSlotClearRenderTargetView));
  }
  // Optional ID3D12GraphicsCommandList4 slots: capture only when present on
  // this object so a base-only list never reads past its vtable.
  if (g_orig_begin_render_pass == nullptr &&
      kListSlotBeginRenderPass < selection.slots) {
    g_orig_begin_render_pass = reinterpret_cast<BeginRenderPassFn>(
        vtable[kListSlotBeginRenderPass]);
  }
  if (g_orig_end_render_pass == nullptr &&
      kListSlotEndRenderPass < selection.slots) {
    g_orig_end_render_pass = reinterpret_cast<EndRenderPassFn>(
        vtable[kListSlotEndRenderPass]);
  }

  std::vector<std::pair<size_t, void*>> overrides = {
      {kListSlotReset, reinterpret_cast<void*>(&Hook_ListReset)},
      {kListSlotDrawInstanced,
       reinterpret_cast<void*>(&Hook_DrawInstanced)},
      {kListSlotDrawIndexedInstanced,
       reinterpret_cast<void*>(&Hook_DrawIndexedInstanced)},
      {kListSlotDispatch, reinterpret_cast<void*>(&Hook_Dispatch)},
      {kListSlotIASetPrimitiveTopology,
       reinterpret_cast<void*>(&Hook_IASetPrimitiveTopology)},
      {kListSlotSetPipelineState,
       reinterpret_cast<void*>(&Hook_SetPipelineState)},
      {kListSlotResourceBarrier,
       reinterpret_cast<void*>(&Hook_ResourceBarrier)},
      {kListSlotSetDescriptorHeaps,
       reinterpret_cast<void*>(&Hook_SetDescriptorHeaps)},
      {kListSlotSetComputeRootSignature,
       reinterpret_cast<void*>(&Hook_SetComputeRootSignature)},
      {kListSlotSetGraphicsRootSignature,
       reinterpret_cast<void*>(&Hook_SetGraphicsRootSignature)},
      {kListSlotOMSetRenderTargets,
       reinterpret_cast<void*>(&Hook_OMSetRenderTargets)},
      {kListSlotClearDepthStencilView,
       reinterpret_cast<void*>(&Hook_ClearDepthStencilView)},
      {kListSlotClearRenderTargetView,
       reinterpret_cast<void*>(&Hook_ClearRenderTargetView)},
  };
  if (kListSlotBeginRenderPass < selection.slots &&
      g_orig_begin_render_pass != nullptr) {
    overrides.emplace_back(kListSlotBeginRenderPass,
                           reinterpret_cast<void*>(&Hook_BeginRenderPass));
  }
  if (kListSlotEndRenderPass < selection.slots &&
      g_orig_end_render_pass != nullptr) {
    overrides.emplace_back(kListSlotEndRenderPass,
                           reinterpret_cast<void*>(&Hook_EndRenderPass));
  }
  d3d12_interpose_vtable(list, selection.slots, overrides);
}

void d3d12_install_swapchain_hooks(IDXGISwapChain* swapchain) {
  if (swapchain == nullptr || !d3d12_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d12_hooks_enabled()) {
    return;
  }
  DXGI_SWAP_CHAIN_DESC desc{};
  if (SUCCEEDED(swapchain->GetDesc(&desc))) {
    ResourceRecord record;
    record.kind = "swapchain";
    record.name = "swapchain";
    record.width = desc.BufferDesc.Width;
    record.height = desc.BufferDesc.Height;
    record.format = d3d12_dxgi_format_name(desc.BufferDesc.Format);
    record.details = nlohmann::json::object();
    record.details["buffer_count"] = desc.BufferCount;
    record.details["format_code"] =
        static_cast<uint32_t>(desc.BufferDesc.Format);
    record.details["sample_count"] = desc.SampleDesc.Count;
    record.details["sample_quality"] = desc.SampleDesc.Quality;
    record.details["buffer_usage"] = desc.BufferUsage;
    record.details["swap_effect"] = static_cast<uint32_t>(desc.SwapEffect);
    record.details["windowed"] = desc.Windowed != FALSE;
    record.details["flags"] = desc.Flags;
    global_d3d12_capture_state().register_resource(
        d3d12_pointer_key(swapchain), record);
  }
  void** vtable = *reinterpret_cast<void***>(swapchain);
  if (vtable == nullptr) {
    return;
  }
  const D3D12VtableSizeSelection selection =
      d3d12_probe_interface_vtable_size(
          swapchain, kSwapChainLevels,
          sizeof(kSwapChainLevels) / sizeof(kSwapChainLevels[0]),
          kSwapChainBaseSlots, "IDXGISwapChain");
  if (g_orig_swapchain_present == nullptr) {
    g_orig_swapchain_present = reinterpret_cast<SwapChainPresentFn>(
        vtable[kSwapSlotPresent]);
    g_orig_swapchain_get_buffer = reinterpret_cast<SwapChainGetBufferFn>(
        vtable[kSwapSlotGetBuffer]);
  }
  if (g_orig_swapchain_present1 == nullptr &&
      kSwapSlotPresent1 < selection.slots) {
    g_orig_swapchain_present1 = reinterpret_cast<SwapChainPresent1Fn>(
        vtable[kSwapSlotPresent1]);
  }
  std::vector<std::pair<size_t, void*>> overrides = {
      {kSwapSlotPresent,
       reinterpret_cast<void*>(&Hook_SwapChainPresent)},
      {kSwapSlotGetBuffer,
       reinterpret_cast<void*>(&Hook_SwapChainGetBuffer)},
  };
  if (kSwapSlotPresent1 < selection.slots &&
      g_orig_swapchain_present1 != nullptr) {
    overrides.emplace_back(kSwapSlotPresent1,
                           reinterpret_cast<void*>(&Hook_SwapChainPresent1));
  }
  d3d12_interpose_vtable(swapchain, selection.slots, overrides);
}

size_t d3d12_probe_factory_vtable_slots(void* object, size_t public_slots) {
  if (object == nullptr) {
    return public_slots;
  }
  void** vtable = *reinterpret_cast<void***>(object);
  if (vtable == nullptr) {
    return public_slots;
  }
  // DXGI factory implementations append private virtual methods after the
  // public IDXGIFactory7 slots (the destructor may call them when Release
  // drops the last reference). Copy trailing executable entries so releasing
  // a hooked factory during capture cannot jump past the copied table.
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

void d3d12_install_factory_hooks(void* factory) {
  if (factory == nullptr || !d3d12_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_install_mutex);
  if (!d3d12_hooks_enabled()) {
    return;
  }
  void** vtable = *reinterpret_cast<void***>(factory);
  if (vtable == nullptr) {
    return;
  }
  const D3D12VtableSizeSelection selection =
      d3d12_probe_interface_vtable_size(
          factory, kFactoryLevels,
          sizeof(kFactoryLevels) / sizeof(kFactoryLevels[0]),
          kFactoryBaseSlots, "IDXGIFactory");
  if (g_orig_create_swapchain == nullptr &&
      kFactorySlotCreateSwapChain < selection.slots) {
    g_orig_create_swapchain = reinterpret_cast<FactoryCreateSwapChainFn>(
        vtable[kFactorySlotCreateSwapChain]);
  }
  if (g_orig_create_swapchain_for_hwnd == nullptr &&
      kFactorySlotCreateSwapChainForHwnd < selection.slots) {
    g_orig_create_swapchain_for_hwnd =
        reinterpret_cast<FactoryCreateSwapChainForHwndFn>(
            vtable[kFactorySlotCreateSwapChainForHwnd]);
  }
  if (g_orig_create_swapchain_for_composition == nullptr &&
      kFactorySlotCreateSwapChainForComposition < selection.slots) {
    g_orig_create_swapchain_for_composition =
        reinterpret_cast<FactoryCreateSwapChainForCompositionFn>(
            vtable[kFactorySlotCreateSwapChainForComposition]);
  }
  std::vector<std::pair<size_t, void*>> overrides;
  if (kFactorySlotCreateSwapChain < selection.slots) {
    overrides.emplace_back(kFactorySlotCreateSwapChain,
                           reinterpret_cast<void*>(&Hook_CreateSwapChain));
  }
  if (kFactorySlotCreateSwapChainForHwnd < selection.slots) {
    overrides.emplace_back(
        kFactorySlotCreateSwapChainForHwnd,
        reinterpret_cast<void*>(&Hook_CreateSwapChainForHwnd));
  }
  if (kFactorySlotCreateSwapChainForComposition < selection.slots) {
    overrides.emplace_back(
        kFactorySlotCreateSwapChainForComposition,
        reinterpret_cast<void*>(&Hook_CreateSwapChainForComposition));
  }
  d3d12_interpose_vtable(
      factory, d3d12_probe_factory_vtable_slots(factory, selection.slots),
      overrides);
}

void d3d12_record_device_adapter(ID3D12Device* device) {
  if (device == nullptr) {
    return;
  }
  // Prefer IDXGIDevice when the runtime exposes it; otherwise enumerate DXGI
  // adapters and match the device's adapter LUID.
  AdapterInfo info;
  bool have_info = false;
  IDXGIDevice* dxgi_device = nullptr;
  if (SUCCEEDED(device->QueryInterface(
          IID_IDXGIDevice, reinterpret_cast<void**>(&dxgi_device))) &&
      dxgi_device != nullptr) {
    IDXGIAdapter* adapter = nullptr;
    if (SUCCEEDED(dxgi_device->GetAdapter(&adapter)) && adapter != nullptr) {
      DXGI_ADAPTER_DESC desc{};
      if (SUCCEEDED(adapter->GetDesc(&desc))) {
        info.vendor_id = desc.VendorId;
        info.device_id = desc.DeviceId;
        info.description = d3d12_wide_to_utf8(desc.Description);
        have_info = true;
      }
      adapter->Release();
    }
    dxgi_device->Release();
  }
  if (!have_info) {
    const LUID luid = device->GetAdapterLuid();
    IDXGIFactory1* factory = nullptr;
    if (SUCCEEDED(CreateDXGIFactory1(IID_IDXGIFactory1,
                                     reinterpret_cast<void**>(&factory))) &&
        factory != nullptr) {
      for (UINT index = 0;; ++index) {
        IDXGIAdapter1* adapter = nullptr;
        const HRESULT enum_hr = factory->EnumAdapters1(index, &adapter);
        if (enum_hr == DXGI_ERROR_NOT_FOUND) {
          break;
        }
        if (FAILED(enum_hr) || adapter == nullptr) {
          break;
        }
        DXGI_ADAPTER_DESC1 desc{};
        bool matched = false;
        if (SUCCEEDED(adapter->GetDesc1(&desc)) &&
            desc.AdapterLuid.LowPart == luid.LowPart &&
            desc.AdapterLuid.HighPart == luid.HighPart) {
          info.vendor_id = desc.VendorId;
          info.device_id = desc.DeviceId;
          info.description = d3d12_wide_to_utf8(desc.Description);
          have_info = true;
          matched = true;
        }
        adapter->Release();
        if (matched) {
          break;
        }
      }
      factory->Release();
    }
  }
  if (have_info) {
    global_d3d12_capture_state().set_adapter(info);
  }
}

std::string d3d12_wide_to_utf8(const wchar_t* text) {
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

const char* d3d12_dxgi_format_name(DXGI_FORMAT format) noexcept {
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
    case DXGI_FORMAT_R10G10B10A2_TYPELESS:
      return "R10G10B10A2_TYPELESS";
    case DXGI_FORMAT_R10G10B10A2_UNORM:
      return "R10G10B10A2_UNORM";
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
