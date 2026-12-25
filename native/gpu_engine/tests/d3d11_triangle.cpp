// Synthetic D3D11 target used by the native capture end-to-end test.
//
// Creates a hidden Win32 window, a D3D11 device + swapchain, a backbuffer RTV,
// a minimal vertex/pixel shader pair, a vertex buffer, an index buffer and an
// input layout. Sleeps briefly so the controller can inject its hook DLL and
// send Trigger, then renders three frames (clear + indexed triangle draw +
// Present) and exits with code 0.

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <d3d11.h>
#include <d3dcompiler.h>
#include <dxgi.h>
#include <dxgi1_2.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cwchar>
#include <string>

namespace {

constexpr UINT kWidth = 256;
constexpr UINT kHeight = 256;
constexpr int kFrameCount = 3;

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
    "struct VSIn { float2 pos : POSITION; };\n"
    "float4 main(VSIn input) : SV_POSITION {\n"
    "  return float4(input.pos, 0.0f, 1.0f);\n"
    "}\n";

const char* const kPixelShaderSource =
    "float4 main() : SV_TARGET {\n"
    "  return float4(1.0f, 0.25f, 0.1f, 1.0f);\n"
    "}\n";

const float kVertices[6] = {
    -0.5f, -0.5f,
     0.0f,  0.5f,
     0.5f, -0.5f,
};

const uint16_t kIndices[3] = {0, 1, 2};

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

struct D3D11Resources {
  ID3D11RenderTargetView* rtv = nullptr;
  ID3D11VertexShader* vertex_shader = nullptr;
  ID3D11PixelShader* pixel_shader = nullptr;
  ID3D11Buffer* vertex_buffer = nullptr;
  ID3D11Buffer* index_buffer = nullptr;
  ID3D11InputLayout* input_layout = nullptr;
};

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
  window_class.lpszClassName = L"PerfCattleD3D11Triangle";
  if (RegisterClassW(&window_class) == 0 &&
      GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
    std::fprintf(stderr, "d3d11_triangle: RegisterClassW failed (%lu)\n",
                 static_cast<unsigned long>(GetLastError()));
    return 1;
  }
  HWND hwnd = CreateWindowExW(0, window_class.lpszClassName,
                              L"PerfCattle D3D11 Triangle", WS_OVERLAPPEDWINDOW,
                              0, 0, static_cast<int>(kWidth),
                              static_cast<int>(kHeight), nullptr, nullptr,
                              instance, nullptr);
  if (hwnd == nullptr) {
    std::fprintf(stderr, "d3d11_triangle: CreateWindowExW failed (%lu)\n",
                 static_cast<unsigned long>(GetLastError()));
    return 1;
  }

  DXGI_SWAP_CHAIN_DESC swapchain_desc{};
  swapchain_desc.BufferCount = 2;
  swapchain_desc.BufferDesc.Width = kWidth;
  swapchain_desc.BufferDesc.Height = kHeight;
  swapchain_desc.BufferDesc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
  swapchain_desc.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
  swapchain_desc.OutputWindow = hwnd;
  swapchain_desc.SampleDesc.Count = 1;
  swapchain_desc.Windowed = TRUE;
  swapchain_desc.SwapEffect = DXGI_SWAP_EFFECT_DISCARD;

  IDXGISwapChain* swapchain = nullptr;
  ID3D11Device* device = nullptr;
  ID3D11DeviceContext* context = nullptr;
  D3D_FEATURE_LEVEL feature_level = D3D_FEATURE_LEVEL_11_0;
  HRESULT create_hr = E_FAIL;
  const D3D_DRIVER_TYPE driver_types[] = {D3D_DRIVER_TYPE_HARDWARE,
                                          D3D_DRIVER_TYPE_WARP};
  // Keep the interposed DXGI factory alive until after teardown verification
  // (mirrors d3d12_triangle): releasing it earlier leaves a stale patched
  // object record whose freed memory may be reused before hooks are restored.
  IDXGIFactory2* keep_factory = nullptr;
  // Default mode uses D3D11CreateDeviceAndSwapChain. The "factory" and
  // "getparent" modes exercise D3D11CreateDevice followed by DXGI factory
  // swapchain creation (CreateSwapChainForHwnd), via a newly created factory
  // or IDXGIDevice::GetAdapter()->GetParent() respectively.
  const std::wstring swapchain_mode_env =
      get_env_wide(L"PERFCATTLE_TEST_SWAPCHAIN_MODE");
  if (swapchain_mode_env == L"factory" ||
      swapchain_mode_env == L"getparent") {
    DXGI_SWAP_CHAIN_DESC1 desc1{};
    desc1.Width = kWidth;
    desc1.Height = kHeight;
    desc1.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    desc1.SampleDesc.Count = 1;
    desc1.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    desc1.BufferCount = 2;
    desc1.SwapEffect = DXGI_SWAP_EFFECT_DISCARD;
    desc1.Scaling = DXGI_SCALING_STRETCH;
    for (D3D_DRIVER_TYPE driver_type : driver_types) {
      release_com(keep_factory);
      release_com(swapchain);
      release_com(context);
      release_com(device);
      feature_level = D3D_FEATURE_LEVEL_11_0;
      create_hr = D3D11CreateDevice(
          nullptr, driver_type, nullptr, 0, nullptr, 0, D3D11_SDK_VERSION,
          &device, &feature_level, &context);
      if (FAILED(create_hr) || device == nullptr || context == nullptr) {
        continue;
      }
      IDXGIFactory2* factory2 = nullptr;
      if (swapchain_mode_env == L"getparent") {
        IDXGIDevice* dxgi_device = nullptr;
        IDXGIAdapter* adapter = nullptr;
        IDXGIFactory* factory = nullptr;
        if (SUCCEEDED(device->QueryInterface(
                IID_IDXGIDevice, reinterpret_cast<void**>(&dxgi_device))) &&
            dxgi_device != nullptr) {
          if (SUCCEEDED(dxgi_device->GetAdapter(&adapter)) &&
              adapter != nullptr) {
            if (SUCCEEDED(adapter->GetParent(
                    IID_IDXGIFactory,
                    reinterpret_cast<void**>(&factory))) &&
                factory != nullptr) {
              factory->QueryInterface(
                  IID_IDXGIFactory2,
                  reinterpret_cast<void**>(&factory2));
              factory->Release();
            }
            adapter->Release();
          }
          dxgi_device->Release();
        }
      } else {
        IDXGIFactory1* factory1 = nullptr;
        if (SUCCEEDED(CreateDXGIFactory1(
                IID_IDXGIFactory1, reinterpret_cast<void**>(&factory1))) &&
            factory1 != nullptr) {
          factory1->QueryInterface(IID_IDXGIFactory2,
                                   reinterpret_cast<void**>(&factory2));
          factory1->Release();
        }
      }
      if (factory2 == nullptr) {
        continue;
      }
      keep_factory = factory2;
      IDXGISwapChain1* swapchain1 = nullptr;
      create_hr = keep_factory->CreateSwapChainForHwnd(
          device, hwnd, &desc1, nullptr, nullptr, &swapchain1);
      if (FAILED(create_hr) || swapchain1 == nullptr) {
        release_com(swapchain1);
        DXGI_SWAP_CHAIN_DESC1 flip_desc = desc1;
        flip_desc.SwapEffect = DXGI_SWAP_EFFECT_FLIP_DISCARD;
        create_hr = keep_factory->CreateSwapChainForHwnd(
            device, hwnd, &flip_desc, nullptr, nullptr, &swapchain1);
      }
      if (SUCCEEDED(create_hr) && swapchain1 != nullptr) {
        swapchain = swapchain1;
        break;
      }
      release_com(swapchain1);
    }
  } else {
    for (D3D_DRIVER_TYPE driver_type : driver_types) {
      release_com(swapchain);
      release_com(context);
      release_com(device);
      feature_level = D3D_FEATURE_LEVEL_11_0;
      create_hr = D3D11CreateDeviceAndSwapChain(
          nullptr, driver_type, nullptr, 0, nullptr, 0, D3D11_SDK_VERSION,
          &swapchain_desc, &swapchain, &device, &feature_level, &context);
      if (SUCCEEDED(create_hr) && swapchain != nullptr && device != nullptr &&
          context != nullptr) {
        break;
      }
    }
  }
  if (FAILED(create_hr) || swapchain == nullptr || device == nullptr ||
      context == nullptr) {
    std::fprintf(stderr,
                 "d3d11_triangle: D3D11CreateDeviceAndSwapChain failed "
                 "(hr=0x%08lx)\n",
                 static_cast<unsigned long>(create_hr));
    release_com(swapchain);
    release_com(context);
    release_com(device);
    DestroyWindow(hwnd);
    return 2;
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

  int exit_code = 0;
  ID3D11Texture2D* backbuffer = nullptr;
  D3D11Resources resources;
  ID3DBlob* vertex_blob = nullptr;
  ID3DBlob* pixel_blob = nullptr;
  ID3DBlob* error_blob = nullptr;
  UINT vertex_stride = static_cast<UINT>(sizeof(float) * 2);
  UINT vertex_offset = 0;

  do {
    HRESULT hr = swapchain->GetBuffer(0, IID_ID3D11Texture2D,
                                      reinterpret_cast<void**>(&backbuffer));
    if (FAILED(hr) || backbuffer == nullptr) {
      std::fprintf(stderr, "d3d11_triangle: GetBuffer failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    hr = device->CreateRenderTargetView(backbuffer, nullptr, &resources.rtv);
    if (FAILED(hr) || resources.rtv == nullptr) {
      std::fprintf(stderr,
                   "d3d11_triangle: CreateRenderTargetView failed "
                   "(hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    hr = D3DCompile(kVertexShaderSource, std::strlen(kVertexShaderSource), "vs",
                    nullptr, nullptr, "main", "vs_4_0", 0, 0, &vertex_blob,
                    &error_blob);
    if (FAILED(hr) || vertex_blob == nullptr) {
      std::fprintf(
          stderr, "d3d11_triangle: vertex shader compile failed (hr=0x%08lx): %s\n",
          static_cast<unsigned long>(hr),
          error_blob != nullptr
              ? static_cast<const char*>(error_blob->GetBufferPointer())
              : "");
      exit_code = 3;
      break;
    }
    release_com(error_blob);
    hr = D3DCompile(kPixelShaderSource, std::strlen(kPixelShaderSource), "ps",
                    nullptr, nullptr, "main", "ps_4_0", 0, 0, &pixel_blob,
                    &error_blob);
    if (FAILED(hr) || pixel_blob == nullptr) {
      std::fprintf(
          stderr, "d3d11_triangle: pixel shader compile failed (hr=0x%08lx): %s\n",
          static_cast<unsigned long>(hr),
          error_blob != nullptr
              ? static_cast<const char*>(error_blob->GetBufferPointer())
              : "");
      exit_code = 3;
      break;
    }
    release_com(error_blob);

    hr = device->CreateVertexShader(vertex_blob->GetBufferPointer(),
                                    vertex_blob->GetBufferSize(), nullptr,
                                    &resources.vertex_shader);
    if (FAILED(hr) || resources.vertex_shader == nullptr) {
      std::fprintf(stderr,
                   "d3d11_triangle: CreateVertexShader failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }
    hr = device->CreatePixelShader(pixel_blob->GetBufferPointer(),
                                   pixel_blob->GetBufferSize(), nullptr,
                                   &resources.pixel_shader);
    if (FAILED(hr) || resources.pixel_shader == nullptr) {
      std::fprintf(stderr,
                   "d3d11_triangle: CreatePixelShader failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    D3D11_BUFFER_DESC vertex_buffer_desc{};
    vertex_buffer_desc.ByteWidth = static_cast<UINT>(sizeof(kVertices));
    vertex_buffer_desc.Usage = D3D11_USAGE_IMMUTABLE;
    vertex_buffer_desc.BindFlags = D3D11_BIND_VERTEX_BUFFER;
    D3D11_SUBRESOURCE_DATA vertex_data{};
    vertex_data.pSysMem = kVertices;
    hr = device->CreateBuffer(&vertex_buffer_desc, &vertex_data,
                              &resources.vertex_buffer);
    if (FAILED(hr) || resources.vertex_buffer == nullptr) {
      std::fprintf(stderr,
                   "d3d11_triangle: vertex buffer creation failed "
                   "(hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    D3D11_BUFFER_DESC index_buffer_desc{};
    index_buffer_desc.ByteWidth = static_cast<UINT>(sizeof(kIndices));
    index_buffer_desc.Usage = D3D11_USAGE_IMMUTABLE;
    index_buffer_desc.BindFlags = D3D11_BIND_INDEX_BUFFER;
    D3D11_SUBRESOURCE_DATA index_data{};
    index_data.pSysMem = kIndices;
    hr = device->CreateBuffer(&index_buffer_desc, &index_data,
                              &resources.index_buffer);
    if (FAILED(hr) || resources.index_buffer == nullptr) {
      std::fprintf(stderr,
                   "d3d11_triangle: index buffer creation failed "
                   "(hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    const D3D11_INPUT_ELEMENT_DESC input_elements[] = {
        {"POSITION", 0, DXGI_FORMAT_R32G32_FLOAT, 0, 0,
         D3D11_INPUT_PER_VERTEX_DATA, 0},
    };
    hr = device->CreateInputLayout(
        input_elements, 1, vertex_blob->GetBufferPointer(),
        vertex_blob->GetBufferSize(), &resources.input_layout);
    if (FAILED(hr) || resources.input_layout == nullptr) {
      std::fprintf(stderr,
                   "d3d11_triangle: CreateInputLayout failed (hr=0x%08lx)\n",
                   static_cast<unsigned long>(hr));
      exit_code = 3;
      break;
    }

    D3D11_VIEWPORT viewport{};
    viewport.TopLeftX = 0.0f;
    viewport.TopLeftY = 0.0f;
    viewport.Width = static_cast<float>(kWidth);
    viewport.Height = static_cast<float>(kHeight);
    viewport.MinDepth = 0.0f;
    viewport.MaxDepth = 1.0f;
    context->RSSetViewports(1, &viewport);
    context->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);

    // Give the controller time to inject the hook DLL and send Trigger before
    // the first frame is rendered.
    Sleep(400);

    const float clear_color[4] = {0.1f, 0.2f, 0.3f, 1.0f};
    ID3D11RenderTargetView* render_targets[] = {resources.rtv};
    for (int frame = 0; frame < kFrameCount; ++frame) {
      context->OMSetRenderTargets(1, render_targets, nullptr);
      context->ClearRenderTargetView(resources.rtv, clear_color);
      context->IASetInputLayout(resources.input_layout);
      context->IASetVertexBuffers(0, 1, &resources.vertex_buffer,
                                  &vertex_stride, &vertex_offset);
      context->IASetIndexBuffer(resources.index_buffer, DXGI_FORMAT_R16_UINT, 0);
      context->VSSetShader(resources.vertex_shader, nullptr, 0);
      context->PSSetShader(resources.pixel_shader, nullptr, 0);
      context->DrawIndexed(3, 0, 0);
      const HRESULT present_hr = swapchain->Present(0, 0);
      if (FAILED(present_hr)) {
        std::fprintf(stderr, "d3d11_triangle: Present failed (hr=0x%08lx)\n",
                     static_cast<unsigned long>(present_hr));
        exit_code = 4;
        break;
      }
      Sleep(50);
    }

    // Optional test-only stay-alive mode: after rendering the three startup
    // frames, keep presenting while the controller sends Stop. In teardown
    // verification mode, wait for the injected hook DLL to report that all
    // patches were restored, verify its bookkeeping, then exercise normal
    // D3D11 calls through the restored vtables before exiting.
    if (exit_code == 0 && stay_alive_ms > 0u) {
      const ULONGLONG start = GetTickCount64();
      bool verified = false;
      bool d3d_after_ok = false;
      int verify_code = -1;
      while (GetTickCount64() - start < stay_alive_ms) {
        context->OMSetRenderTargets(1, render_targets, nullptr);
        context->ClearRenderTargetView(resources.rtv, clear_color);
        context->IASetInputLayout(resources.input_layout);
        context->IASetVertexBuffers(0, 1, &resources.vertex_buffer,
                                    &vertex_stride, &vertex_offset);
        context->IASetIndexBuffer(resources.index_buffer,
                                  DXGI_FORMAT_R16_UINT, 0);
        context->VSSetShader(resources.vertex_shader, nullptr, 0);
        context->PSSetShader(resources.pixel_shader, nullptr, 0);
        context->DrawIndexed(3, 0, 0);
        if (FAILED(swapchain->Present(0, 0))) {
          std::fprintf(stderr, "d3d11_triangle: Present failed after stop\n");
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
                    GetProcAddress(hook, "perfcattle_hook_is_teardown_complete"));
            if (is_complete != nullptr && is_complete() != 0) {
              const VerifyTeardownFn verify = reinterpret_cast<VerifyTeardownFn>(
                  GetProcAddress(hook, "perfcattle_hook_verify_teardown"));
              verify_code = verify != nullptr ? verify() : 99;

              // Exercise D3D11 through the restored device/context/swapchain
              // vtables after hooks are gone.
              D3D11_BUFFER_DESC probe_desc{};
              probe_desc.ByteWidth = 16;
              probe_desc.Usage = D3D11_USAGE_DEFAULT;
              probe_desc.BindFlags = 0;
              ID3D11Buffer* probe_buffer = nullptr;
              const HRESULT probe_hr =
                  device->CreateBuffer(&probe_desc, nullptr, &probe_buffer);
              if (probe_buffer != nullptr) {
                probe_buffer->Release();
              }
              d3d_after_ok = SUCCEEDED(probe_hr);
              for (int i = 0; i < 3 && d3d_after_ok; ++i) {
                context->ClearRenderTargetView(resources.rtv, clear_color);
                context->DrawIndexed(3, 0, 0);
                d3d_after_ok = SUCCEEDED(swapchain->Present(0, 0));
                Sleep(20);
              }
              verified = true;
              const bool ok = (verify_code == 0) && d3d_after_ok;
              if (!ok) {
                std::fprintf(stderr,
                             "d3d11_triangle: teardown verification failed "
                             "(verify=%d d3d_ok=%d)\n",
                             verify_code, d3d_after_ok ? 1 : 0);
                exit_code = 7;
              } else {
                std::printf("d3d11_triangle: teardown verification ok\n");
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
                     "d3d11_triangle: timed out waiting for hook teardown\n");
        write_text_file(report_path, "timeout\n");
        exit_code = 8;
      }
    }
  } while (false);

  release_com(resources.input_layout);
  release_com(resources.index_buffer);
  release_com(resources.vertex_buffer);
  release_com(resources.pixel_shader);
  release_com(resources.vertex_shader);
  release_com(resources.rtv);
  release_com(backbuffer);
  release_com(error_blob);
  release_com(pixel_blob);
  release_com(vertex_blob);
  context->ClearState();
  release_com(context);
  release_com(swapchain);
  release_com(keep_factory);
  release_com(device);
  DestroyWindow(hwnd);
  if (exit_code != 0) {
    return exit_code;
  }
  std::printf(
      "d3d11_triangle: rendered %d frames (feature_level=0x%x)\n", kFrameCount,
      static_cast<unsigned>(feature_level));
  return 0;
}
