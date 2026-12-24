// Synthetic D3D12 target used by the native capture end-to-end test.
//
// Creates a hidden Win32 window, a D3D12 device (hardware with WARP fallback),
// a command queue, a flip-model swapchain with two backbuffers and RTVs, a
// minimal root signature and a graphics PSO using shaders compiled via
// D3DCompile. Sleeps briefly so the controller can inject its hook DLL and
// send Trigger, then renders three frames (resource barrier, clear, OMSet,
// root signature + PSO, DrawInstanced(3,1,0,0), barrier back, fence wait,
// Present) and exits with code 0.

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <d3d12.h>
#include <d3dcompiler.h>
#include <dxgi1_4.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cwchar>
#include <string>

namespace {

constexpr UINT kWidth = 256;
constexpr UINT kHeight = 256;
constexpr int kFrameCount = 3;
constexpr UINT kBackBufferCount = 2;

std::wstring get_env_wide(const wchar_t* name) {
  const DWORD required = GetEnvironmentVariableW(name, nullptr, 0);
  if (required == 0) {
    return std::wstring();
  }
  std::wstring value(required, L'\0');
  const DWORD written =
      GetEnvironmentVariableW(name, value.data(), required);
  if (written == 0 || written >= required) {
    return std::wstring();
  }
  value.resize(written);
  return value;
}

void write_text_file(const std::wstring& path, const std::string& text) {
  if (path.empty()) {
    return;
  }
  HANDLE file = CreateFileW(path.c_str(), GENERIC_WRITE, FILE_SHARE_READ,
                            nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL,
                            nullptr);
  if (file == INVALID_HANDLE_VALUE) {
    return;
  }
  DWORD written = 0;
  WriteFile(file, text.data(), static_cast<DWORD>(text.size()), &written,
            nullptr);
  CloseHandle(file);
}



const char* const kVertexShaderSource =
    "struct VSOut { float4 pos : SV_POSITION; };\n"
    "VSOut main(uint vid : SV_VertexID) {\n"
    "  float2 p[3] = { float2(0.0, 0.5), float2(0.5, -0.5), "
    "float2(-0.5, -0.5) };\n"
    "  VSOut o;\n"
    "  o.pos = float4(p[vid], 0.0, 1.0);\n"
    "  return o;\n"
    "}\n";

const char* const kPixelShaderSource =
    "float4 main() : SV_TARGET {\n"
    "  return float4(1.0f, 0.25f, 0.1f, 1.0f);\n"
    "}\n";

const char* const kComputeShaderSource =
    "[numthreads(1, 1, 1)]\n"
    "void main(uint3 id : SV_DispatchThreadID) {\n"
    "  id.x = id.x + 0;\n"
    "}\n";

LRESULT CALLBACK window_proc(HWND hwnd, UINT message, WPARAM wparam,
                             LPARAM lparam) {
  return DefWindowProcW(hwnd, message, wparam, lparam);
}

template <typename T>
void release_com(T*& pointer) {
  if (pointer != nullptr) {
    pointer->Release();
    pointer = nullptr;
  }
}

struct D3D12Resources {
  ID3D12Device* device = nullptr;
  IDXGIFactory2* factory = nullptr;
  IDXGISwapChain1* swapchain = nullptr;
  IDXGISwapChain3* swapchain3 = nullptr;
  ID3D12CommandQueue* queue = nullptr;
  ID3D12CommandAllocator* allocator = nullptr;
  ID3D12GraphicsCommandList* list = nullptr;
  ID3D12Fence* fence = nullptr;
  HANDLE fence_event = nullptr;
  ID3D12DescriptorHeap* rtv_heap = nullptr;
  D3D12_CPU_DESCRIPTOR_HANDLE rtv_handles[kBackBufferCount] = {};
  ID3D12Resource* backbuffers[kBackBufferCount] = {};
  ID3D12RootSignature* root_signature = nullptr;
  ID3D12PipelineState* pipeline_state = nullptr;
  ID3D12PipelineState* compute_pipeline_state = nullptr;
  ID3D12Resource* index_buffer = nullptr;
  ID3DBlob* vertex_blob = nullptr;
  ID3DBlob* pixel_blob = nullptr;
  ID3DBlob* compute_blob = nullptr;
  UINT64 fence_value = 0;
  UINT rtv_descriptor_size = 0;
  UINT frame_serial = 0;
};

bool create_device(D3D12Resources& res) {
  const D3D_FEATURE_LEVEL level = D3D_FEATURE_LEVEL_11_0;
  const std::wstring force_warp_env =
      get_env_wide(L"PERFCATTLE_TEST_FORCE_WARP");
  const bool force_warp =
      !force_warp_env.empty() && force_warp_env != L"0";
  if (!force_warp) {
    const HRESULT hr =
        D3D12CreateDevice(nullptr, level, IID_PPV_ARGS(&res.device));
    if (SUCCEEDED(hr) && res.device != nullptr) {
      return true;
    }
    release_com(res.device);
  }
  // WARP path: create the factory once and keep it in res until exit so the
  // interposed factory stays alive across hook teardown.
  if (res.factory == nullptr) {
    const HRESULT factory_hr =
        CreateDXGIFactory2(0, IID_PPV_ARGS(&res.factory));
    if (FAILED(factory_hr) || res.factory == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: CreateDXGIFactory2 failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(factory_hr));
      return false;
    }
  }
  IDXGIFactory4* factory4 = nullptr;
  HRESULT hr = res.factory->QueryInterface(IID_PPV_ARGS(&factory4));
  if (FAILED(hr) || factory4 == nullptr) {
    std::fprintf(stderr,
                 "d3d12_triangle: QI IDXGIFactory4 failed (hr=0x%08lx)\n",
                 static_cast<unsigned long>(hr));
    return false;
  }
  IDXGIAdapter1* warp_adapter = nullptr;
  hr = factory4->EnumWarpAdapter(IID_PPV_ARGS(&warp_adapter));
  factory4->Release();
  if (SUCCEEDED(hr) && warp_adapter != nullptr) {
    hr = D3D12CreateDevice(warp_adapter, level, IID_PPV_ARGS(&res.device));
    warp_adapter->Release();
  }
  return SUCCEEDED(hr) && res.device != nullptr;
}

bool wait_for_fence(D3D12Resources& res) {
  if (res.fence == nullptr || res.queue == nullptr) {
    return false;
  }
  const UINT64 value = ++res.fence_value;
  if (FAILED(res.queue->Signal(res.fence, value))) {
    return false;
  }
  if (res.fence->GetCompletedValue() < value) {
    if (FAILED(res.fence->SetEventOnCompletion(value, res.fence_event))) {
      return false;
    }
    if (WaitForSingleObject(res.fence_event, 5000) != WAIT_OBJECT_0) {
      return false;
    }
  }
  return true;
}

bool render_frame(D3D12Resources& res) {
  const UINT index = res.swapchain3->GetCurrentBackBufferIndex();
  ID3D12Resource* backbuffer = res.backbuffers[index];
  if (backbuffer == nullptr) {
    return false;
  }
  D3D12_RESOURCE_BARRIER to_rt{};
  to_rt.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
  to_rt.Transition.pResource = backbuffer;
  to_rt.Transition.Subresource = D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES;
  to_rt.Transition.StateBefore = D3D12_RESOURCE_STATE_PRESENT;
  to_rt.Transition.StateAfter = D3D12_RESOURCE_STATE_RENDER_TARGET;

  D3D12_RESOURCE_BARRIER to_present{};
  to_present.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
  to_present.Transition.pResource = backbuffer;
  to_present.Transition.Subresource = D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES;
  to_present.Transition.StateBefore = D3D12_RESOURCE_STATE_RENDER_TARGET;
  to_present.Transition.StateAfter = D3D12_RESOURCE_STATE_PRESENT;

  HRESULT hr = res.allocator->Reset();
  if (FAILED(hr)) {
    std::fprintf(stderr, "render_frame: allocator Reset hr=0x%08lx\n",
                 static_cast<unsigned long>(hr));
    return false;
  }
  hr = res.list->Reset(res.allocator, nullptr);
  if (FAILED(hr)) {
    std::fprintf(stderr, "render_frame: list Reset hr=0x%08lx\n",
                 static_cast<unsigned long>(hr));
    return false;
  }
  res.list->ResourceBarrier(1, &to_rt);
  const D3D12_CPU_DESCRIPTOR_HANDLE rtv = res.rtv_handles[index];
  res.list->OMSetRenderTargets(1, &rtv, FALSE, nullptr);
  const float clear_color[4] = {0.1f, 0.2f, 0.3f, 1.0f};
  D3D12_RECT clear_rect{};
  clear_rect.right = 128;
  clear_rect.bottom = 128;
  res.list->ClearRenderTargetView(rtv, clear_color, 1, &clear_rect);
  res.list->SetGraphicsRootSignature(res.root_signature);
  res.list->SetPipelineState(res.pipeline_state);
  res.list->IASetPrimitiveTopology(D3D_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
  D3D12_INDEX_BUFFER_VIEW index_view{};
  index_view.BufferLocation = res.index_buffer->GetGPUVirtualAddress();
  index_view.SizeInBytes = 6;
  index_view.Format = DXGI_FORMAT_R16_UINT;
  res.list->IASetIndexBuffer(&index_view);
  if ((res.frame_serial++ % 2u) == 0u) {
    res.list->DrawInstanced(3, 1, 0, 0);
  } else {
    res.list->DrawIndexedInstanced(3, 1, 0, 0, 0);
  }
  res.list->OMSetRenderTargets(0, nullptr, FALSE, nullptr);
  res.list->SetComputeRootSignature(res.root_signature);
  res.list->SetPipelineState(res.compute_pipeline_state);
  res.list->Dispatch(1, 1, 1);
  res.list->ResourceBarrier(1, &to_present);
  hr = res.list->Close();
  if (FAILED(hr)) {
    std::fprintf(stderr, "render_frame: Close hr=0x%08lx\n",
                 static_cast<unsigned long>(hr));
    return false;
  }
  ID3D12CommandList* lists[] = {res.list};
  res.queue->ExecuteCommandLists(1, lists);
  if (!wait_for_fence(res)) {
    std::fprintf(stderr, "render_frame: wait_for_fence failed\n");
    return false;
  }
  const HRESULT present_hr = res.swapchain->Present(0, 0);
  if (FAILED(present_hr)) {
    std::fprintf(stderr, "render_frame: Present hr=0x%08lx\n",
                 static_cast<unsigned long>(present_hr));
  }
  return SUCCEEDED(present_hr);
}

}  // namespace


int main() {
  const std::wstring pid_file = get_env_wide(L"PERFCATTLE_TEST_PID_FILE");
  if (!pid_file.empty()) {
    write_text_file(pid_file,
                    std::to_string(static_cast<unsigned long>(
                        GetCurrentProcessId())) +
                        "\n");
  }
  HINSTANCE instance = GetModuleHandleW(nullptr);
  WNDCLASSW window_class{};
  window_class.lpfnWndProc = window_proc;
  window_class.hInstance = instance;
  window_class.lpszClassName = L"PerfCattleD3D12Triangle";
  if (RegisterClassW(&window_class) == 0 &&
      GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
    std::fprintf(stderr, "d3d12_triangle: RegisterClassW failed (%lu)\n",
                 static_cast<unsigned long>(GetLastError()));
    return 1;
  }
  HWND hwnd = CreateWindowExW(0, window_class.lpszClassName,
                              L"PerfCattle D3D12 Triangle", WS_OVERLAPPEDWINDOW,
                              0, 0, static_cast<int>(kWidth),
                              static_cast<int>(kHeight), nullptr, nullptr,
                              instance, nullptr);
  if (hwnd == nullptr) {
    std::fprintf(stderr, "d3d12_triangle: CreateWindowExW failed (%lu)\n",
                 static_cast<unsigned long>(GetLastError()));
    return 1;
  }

  D3D12Resources res;
  int exit_code = 0;
  ID3DBlob* error_blob = nullptr;

  do {
    if (!create_device(res)) {
      std::fprintf(stderr,
                   "d3d12_triangle: D3D12CreateDevice (hardware and WARP) "
                   "failed\n");
      exit_code = 2;
      break;
    }

    D3D12_COMMAND_QUEUE_DESC queue_desc{};
    queue_desc.Type = D3D12_COMMAND_LIST_TYPE_DIRECT;
    queue_desc.Priority = D3D12_COMMAND_QUEUE_PRIORITY_NORMAL;
    queue_desc.Flags = D3D12_COMMAND_QUEUE_FLAG_NONE;
    HRESULT hr = res.device->CreateCommandQueue(&queue_desc,
                                                IID_PPV_ARGS(&res.queue));
    if (FAILED(hr) || res.queue == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: CreateCommandQueue failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    if (res.factory == nullptr) {
      hr = CreateDXGIFactory2(0, IID_PPV_ARGS(&res.factory));
      if (FAILED(hr) || res.factory == nullptr) {
        std::fprintf(stderr,
                     "d3d12_triangle: CreateDXGIFactory2 failed "
                     "(hr=0x%08lx)\n",
                     static_cast<unsigned long>(hr));
        exit_code = 3;
        break;
      }
    }

    DXGI_SWAP_CHAIN_DESC1 swap_desc{};
    swap_desc.Width = kWidth;
    swap_desc.Height = kHeight;
    swap_desc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    swap_desc.SampleDesc.Count = 1;
    swap_desc.SampleDesc.Quality = 0;
    swap_desc.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    swap_desc.BufferCount = kBackBufferCount;
    swap_desc.SwapEffect = DXGI_SWAP_EFFECT_FLIP_DISCARD;
    hr = res.factory->CreateSwapChainForHwnd(
        res.queue, hwnd, &swap_desc, nullptr, nullptr, &res.swapchain);
    if (FAILED(hr) || res.swapchain == nullptr) {
      std::fprintf(
          stderr,
          "d3d12_triangle: CreateSwapChainForHwnd failed (hr=0x%08lx)\n",
          static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    hr = res.swapchain->QueryInterface(IID_PPV_ARGS(&res.swapchain3));
    if (FAILED(hr) || res.swapchain3 == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: QI IDXGISwapChain3 failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    D3D12_DESCRIPTOR_HEAP_DESC heap_desc{};
    heap_desc.Type = D3D12_DESCRIPTOR_HEAP_TYPE_RTV;
    heap_desc.NumDescriptors = kBackBufferCount;
    heap_desc.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_NONE;
    hr = res.device->CreateDescriptorHeap(&heap_desc,
                                          IID_PPV_ARGS(&res.rtv_heap));
    if (FAILED(hr) || res.rtv_heap == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: CreateDescriptorHeap failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    res.rtv_descriptor_size = res.device->GetDescriptorHandleIncrementSize(
        D3D12_DESCRIPTOR_HEAP_TYPE_RTV);
    const D3D12_CPU_DESCRIPTOR_HANDLE heap_start =
        res.rtv_heap->GetCPUDescriptorHandleForHeapStart();
    for (UINT i = 0; i < kBackBufferCount; ++i) {
      hr = res.swapchain->GetBuffer(i, IID_PPV_ARGS(&res.backbuffers[i]));
      if (FAILED(hr) || res.backbuffers[i] == nullptr) {
        std::fprintf(stderr,
                     "d3d12_triangle: GetBuffer(%u) failed (hr=0x%08lx)\n", i,
                     static_cast<unsigned long>(hr));
        exit_code = 3;
        break;
      }
      res.rtv_handles[i] = heap_start;
      res.rtv_handles[i].ptr +=
          static_cast<SIZE_T>(i) * res.rtv_descriptor_size;
      res.device->CreateRenderTargetView(res.backbuffers[i], nullptr,
                                         res.rtv_handles[i]);
    }
    if (exit_code != 0) {
      break;
    }

    hr = res.device->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT,
                                            IID_PPV_ARGS(&res.allocator));
    if (FAILED(hr) || res.allocator == nullptr) {
      std::fprintf(
          stderr,
          "d3d12_triangle: CreateCommandAllocator failed (hr=0x%08lx)\n",
          static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    hr = res.device->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT,
                                       res.allocator, nullptr,
                                       IID_PPV_ARGS(&res.list));
    if (FAILED(hr) || res.list == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: CreateCommandList failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    // A freshly created command list is open/recording; close it so the
    // command allocator can be Reset before the first frame.
    hr = res.list->Close();
    if (FAILED(hr)) {
      std::fprintf(stderr,
                   "d3d12_triangle: initial Close failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    hr = res.device->CreateFence(0, D3D12_FENCE_FLAG_NONE,
                                 IID_PPV_ARGS(&res.fence));
    if (FAILED(hr) || res.fence == nullptr) {
      std::fprintf(stderr, "d3d12_triangle: CreateFence failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    res.fence_event = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    if (res.fence_event == nullptr) {
      std::fprintf(stderr, "d3d12_triangle: CreateEventW failed (%lu)\n",
                   static_cast<unsigned long>(GetLastError()));
      exit_code = 3;
      break;
    }

    D3D12_ROOT_SIGNATURE_DESC root_desc{};
    root_desc.NumParameters = 0;
    root_desc.pParameters = nullptr;
    root_desc.NumStaticSamplers = 0;
    root_desc.pStaticSamplers = nullptr;
    root_desc.Flags = D3D12_ROOT_SIGNATURE_FLAG_ALLOW_INPUT_ASSEMBLER_INPUT_LAYOUT;
    ID3DBlob* serialized_root = nullptr;
    hr = D3D12SerializeRootSignature(&root_desc, D3D_ROOT_SIGNATURE_VERSION_1,
                                     &serialized_root, &error_blob);
    if (FAILED(hr) || serialized_root == nullptr) {
      std::fprintf(
          stderr, "d3d12_triangle: D3D12SerializeRootSignature failed "
                  "(hr=0x%08lx): %s\n",
          static_cast<unsigned long>(hr),
          error_blob != nullptr
              ? static_cast<const char*>(error_blob->GetBufferPointer())
              : "");
      exit_code = 3;
      break;
    }
    release_com(error_blob);
    hr = res.device->CreateRootSignature(
        0, serialized_root->GetBufferPointer(),
        serialized_root->GetBufferSize(), IID_PPV_ARGS(&res.root_signature));
    const SIZE_T root_blob_size = serialized_root->GetBufferSize();
    release_com(serialized_root);
    if (FAILED(hr) || res.root_signature == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: CreateRootSignature failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    (void)root_blob_size;

    hr = D3DCompile(kVertexShaderSource, std::strlen(kVertexShaderSource), "vs",
                    nullptr, nullptr, "main", "vs_5_0", 0, 0, &res.vertex_blob,
                    &error_blob);
    if (FAILED(hr) || res.vertex_blob == nullptr) {
      std::fprintf(
          stderr, "d3d12_triangle: vertex shader compile failed "
                  "(hr=0x%08lx): %s\n",
          static_cast<unsigned long>(hr),
          error_blob != nullptr
              ? static_cast<const char*>(error_blob->GetBufferPointer())
              : "");
      exit_code = 3;
      break;
    }
    release_com(error_blob);
    hr = D3DCompile(kPixelShaderSource, std::strlen(kPixelShaderSource), "ps",
                    nullptr, nullptr, "main", "ps_5_0", 0, 0, &res.pixel_blob,
                    &error_blob);
    if (FAILED(hr) || res.pixel_blob == nullptr) {
      std::fprintf(
          stderr, "d3d12_triangle: pixel shader compile failed "
                  "(hr=0x%08lx): %s\n",
          static_cast<unsigned long>(hr),
          error_blob != nullptr
              ? static_cast<const char*>(error_blob->GetBufferPointer())
              : "");
      exit_code = 3;
      break;
    }
    release_com(error_blob);

    D3D12_GRAPHICS_PIPELINE_STATE_DESC pso_desc{};
    pso_desc.pRootSignature = res.root_signature;
    pso_desc.VS.pShaderBytecode = res.vertex_blob->GetBufferPointer();
    pso_desc.VS.BytecodeLength = res.vertex_blob->GetBufferSize();
    pso_desc.PS.pShaderBytecode = res.pixel_blob->GetBufferPointer();
    pso_desc.PS.BytecodeLength = res.pixel_blob->GetBufferSize();
    pso_desc.BlendState.AlphaToCoverageEnable = FALSE;
    pso_desc.BlendState.IndependentBlendEnable = FALSE;
    pso_desc.BlendState.RenderTarget[0].BlendEnable = FALSE;
    pso_desc.BlendState.RenderTarget[0].LogicOpEnable = FALSE;
    pso_desc.BlendState.RenderTarget[0].SrcBlend = D3D12_BLEND_ONE;
    pso_desc.BlendState.RenderTarget[0].DestBlend = D3D12_BLEND_ZERO;
    pso_desc.BlendState.RenderTarget[0].BlendOp = D3D12_BLEND_OP_ADD;
    pso_desc.BlendState.RenderTarget[0].SrcBlendAlpha = D3D12_BLEND_ONE;
    pso_desc.BlendState.RenderTarget[0].DestBlendAlpha = D3D12_BLEND_ZERO;
    pso_desc.BlendState.RenderTarget[0].BlendOpAlpha = D3D12_BLEND_OP_ADD;
    pso_desc.BlendState.RenderTarget[0].LogicOp = D3D12_LOGIC_OP_NOOP;
    pso_desc.BlendState.RenderTarget[0].RenderTargetWriteMask =
        D3D12_COLOR_WRITE_ENABLE_ALL;
    pso_desc.SampleMask = 0xFFFFFFFFu;
    pso_desc.RasterizerState.FillMode = D3D12_FILL_MODE_SOLID;
    pso_desc.RasterizerState.CullMode = D3D12_CULL_MODE_NONE;
    pso_desc.RasterizerState.FrontCounterClockwise = FALSE;
    pso_desc.RasterizerState.DepthBias = D3D12_DEFAULT_DEPTH_BIAS;
    pso_desc.RasterizerState.DepthBiasClamp = D3D12_DEFAULT_DEPTH_BIAS_CLAMP;
    pso_desc.RasterizerState.SlopeScaledDepthBias =
        D3D12_DEFAULT_SLOPE_SCALED_DEPTH_BIAS;
    pso_desc.RasterizerState.DepthClipEnable = TRUE;
    pso_desc.RasterizerState.MultisampleEnable = FALSE;
    pso_desc.RasterizerState.AntialiasedLineEnable = FALSE;
    pso_desc.RasterizerState.ForcedSampleCount = 0;
    pso_desc.RasterizerState.ConservativeRaster =
        D3D12_CONSERVATIVE_RASTERIZATION_MODE_OFF;
    pso_desc.DepthStencilState.DepthEnable = FALSE;
    pso_desc.DepthStencilState.StencilEnable = FALSE;
    pso_desc.PrimitiveTopologyType = D3D12_PRIMITIVE_TOPOLOGY_TYPE_TRIANGLE;
    pso_desc.NumRenderTargets = 1;
    pso_desc.RTVFormats[0] = DXGI_FORMAT_R8G8B8A8_UNORM;
    pso_desc.SampleDesc.Count = 1;
    pso_desc.SampleDesc.Quality = 0;
    pso_desc.NodeMask = 0;
    pso_desc.Flags = D3D12_PIPELINE_STATE_FLAG_NONE;
    hr = res.device->CreateGraphicsPipelineState(&pso_desc,
                                                 IID_PPV_ARGS(&res.pipeline_state));
    if (FAILED(hr) || res.pipeline_state == nullptr) {
      std::fprintf(
          stderr,
          "d3d12_triangle: CreateGraphicsPipelineState failed (hr=0x%08lx)\n",
          static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    hr = D3DCompile(kComputeShaderSource, std::strlen(kComputeShaderSource),
                    "cs", nullptr, nullptr, "main", "cs_5_0", 0, 0,
                    &res.compute_blob, &error_blob);
    if (FAILED(hr) || res.compute_blob == nullptr) {
      std::fprintf(
          stderr,
          "d3d12_triangle: compute shader compile failed (hr=0x%08lx): %s\n",
          static_cast<unsigned long>(hr),
          error_blob != nullptr
              ? static_cast<const char*>(error_blob->GetBufferPointer())
              : "");
      exit_code = 3;
      break;
    }
    release_com(error_blob);
    D3D12_COMPUTE_PIPELINE_STATE_DESC compute_desc{};
    compute_desc.pRootSignature = res.root_signature;
    compute_desc.CS.pShaderBytecode = res.compute_blob->GetBufferPointer();
    compute_desc.CS.BytecodeLength = res.compute_blob->GetBufferSize();
    hr = res.device->CreateComputePipelineState(
        &compute_desc, IID_PPV_ARGS(&res.compute_pipeline_state));
    if (FAILED(hr) || res.compute_pipeline_state == nullptr) {
      std::fprintf(
          stderr,
          "d3d12_triangle: CreateComputePipelineState failed (hr=0x%08lx)\n",
          static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    const uint16_t indices[3] = {0, 1, 2};
    D3D12_HEAP_PROPERTIES upload_props{};
    upload_props.Type = D3D12_HEAP_TYPE_UPLOAD;
    D3D12_RESOURCE_DESC index_desc{};
    index_desc.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
    index_desc.Width = 64;
    index_desc.Height = 1;
    index_desc.DepthOrArraySize = 1;
    index_desc.MipLevels = 1;
    index_desc.Format = DXGI_FORMAT_UNKNOWN;
    index_desc.SampleDesc.Count = 1;
    index_desc.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
    hr = res.device->CreateCommittedResource(
        &upload_props, D3D12_HEAP_FLAG_NONE, &index_desc,
        D3D12_RESOURCE_STATE_GENERIC_READ, nullptr,
        IID_PPV_ARGS(&res.index_buffer));
    if (FAILED(hr) || res.index_buffer == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: index buffer creation failed "
                   "(hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    void* mapped_indices = nullptr;
    hr = res.index_buffer->Map(0, nullptr, &mapped_indices);
    if (FAILED(hr) || mapped_indices == nullptr) {
      std::fprintf(stderr,
                   "d3d12_triangle: index buffer Map failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    std::memcpy(mapped_indices, indices, sizeof(indices));
    res.index_buffer->Unmap(0, nullptr);

    // Give the controller time to inject the hook DLL and send Trigger before
    // the first frame is rendered.
    Sleep(400);

    for (int frame = 0; frame < kFrameCount; ++frame) {
      if (!render_frame(res)) {
        std::fprintf(stderr, "d3d12_triangle: render_frame failed\n");
        exit_code = 4;
        break;
      }
      Sleep(50);
    }

    const std::wstring stay_alive_env =
        get_env_wide(L"PERFCATTLE_TEST_STAY_ALIVE_MS");
    const uint32_t stay_alive_ms =
        stay_alive_env.empty()
            ? 0u
            : static_cast<uint32_t>(std::wcstoul(stay_alive_env.c_str(),
                                                  nullptr, 10));
    const std::wstring verify_env =
        get_env_wide(L"PERFCATTLE_TEST_VERIFY_TEARDOWN");
    const bool verify_teardown = !verify_env.empty() && verify_env != L"0";
    const std::wstring report_path =
        get_env_wide(L"PERFCATTLE_TEST_TEARDOWN_REPORT");

    if (exit_code == 0 && stay_alive_ms > 0u) {
      const ULONGLONG start = GetTickCount64();
      bool verified = false;
      bool d3d_after_ok = false;
      int verify_code = -1;
      while (GetTickCount64() - start < stay_alive_ms) {
        if (!render_frame(res)) {
          std::fprintf(stderr, "d3d12_triangle: render_frame failed after stop\n");
          exit_code = 6;
          break;
        }
        if (verify_teardown) {
          HMODULE hook = GetModuleHandleW(L"perfcattle_gpu_hook.dll");
          if (hook != nullptr) {
            using TeardownCompleteFn = int (*)();
            using VerifyTeardownFn = int (*)();
            const TeardownCompleteFn is_complete =
                reinterpret_cast<TeardownCompleteFn>(
                    GetProcAddress(hook,
                                   "perfcattle_hook_is_teardown_complete"));
            if (is_complete != nullptr && is_complete() != 0) {
              const VerifyTeardownFn verify = reinterpret_cast<VerifyTeardownFn>(
                  GetProcAddress(hook, "perfcattle_hook_verify_teardown"));
              verify_code = verify != nullptr ? verify() : 99;

              // Exercise D3D12 through the restored device/swapchain vtables.
              D3D12_HEAP_PROPERTIES heap_props{};
              heap_props.Type = D3D12_HEAP_TYPE_DEFAULT;
              D3D12_RESOURCE_DESC buffer_desc{};
              buffer_desc.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
              buffer_desc.Width = 256;
              buffer_desc.Height = 1;
              buffer_desc.DepthOrArraySize = 1;
              buffer_desc.MipLevels = 1;
              buffer_desc.Format = DXGI_FORMAT_UNKNOWN;
              buffer_desc.SampleDesc.Count = 1;
              buffer_desc.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
              ID3D12Resource* probe_buffer = nullptr;
              const HRESULT probe_hr = res.device->CreateCommittedResource(
                  &heap_props, D3D12_HEAP_FLAG_NONE, &buffer_desc,
                  D3D12_RESOURCE_STATE_COMMON, nullptr,
                  IID_PPV_ARGS(&probe_buffer));
              if (probe_buffer != nullptr) {
                probe_buffer->Release();
              }
              d3d_after_ok = SUCCEEDED(probe_hr);
              for (int i = 0; i < 3 && d3d_after_ok; ++i) {
                d3d_after_ok = render_frame(res);
                Sleep(20);
              }
              verified = true;
              const bool ok = (verify_code == 0) && d3d_after_ok;
              if (!ok) {
                std::fprintf(stderr,
                             "d3d12_triangle: teardown verification failed "
                             "(verify=%d d3d_ok=%d)\n",
                             verify_code, d3d_after_ok ? 1 : 0);
                exit_code = 7;
              } else {
                std::printf("d3d12_triangle: teardown verification ok\n");
              }
              const std::string report =
                  ok ? std::string("ok\n")
                     : std::string("fail verify=") +
                           std::to_string(verify_code) +
                           " d3d_ok=" + std::to_string(d3d_after_ok ? 1 : 0) +
                           "\n";
              write_text_file(report_path, report);
              break;
            }
          }
        }
        Sleep(50);
      }
      if (verify_teardown && !verified && exit_code == 0) {
        std::fprintf(stderr,
                     "d3d12_triangle: timed out waiting for hook teardown\n");
        write_text_file(report_path, "timeout\n");
        exit_code = 8;
      }
    }
  } while (false);

  release_com(error_blob);
  release_com(res.pipeline_state);
  release_com(res.compute_pipeline_state);
  release_com(res.index_buffer);
  release_com(res.root_signature);
  release_com(res.vertex_blob);
  release_com(res.pixel_blob);
  release_com(res.compute_blob);
  release_com(res.fence);
  release_com(res.list);
  release_com(res.allocator);
  release_com(res.backbuffers[0]);
  release_com(res.backbuffers[1]);
  release_com(res.rtv_heap);
  release_com(res.swapchain3);
  release_com(res.swapchain);
  release_com(res.factory);
  release_com(res.queue);
  release_com(res.device);
  if (res.fence_event != nullptr) {
    CloseHandle(res.fence_event);
    res.fence_event = nullptr;
  }
  DestroyWindow(hwnd);
  if (exit_code != 0) {
    return exit_code;
  }
  std::printf("d3d12_triangle: rendered %d frames\n", kFrameCount);
  return 0;
}
