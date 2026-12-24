// Shared entry point of the injected perfcattle_gpu_hook.dll.
//
// Selects exactly one capture backend from PERFCATTLE_GPU_API (default d3d11)
// before installing any function or vtable hooks. Unknown/unsupported API
// values report an explicit error on the control pipe and exit without
// installing hooks; there is never a silent fallback to D3D11.

#include "d3d11_hook.h"
#include "d3d12_hook.h"
#include "gpu_api.h"
#include "pipe_protocol.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <atomic>
#include <string>
#include <vector>

namespace perfcattle {
namespace {

constexpr uint32_t kPipeConnectTimeoutMs = 10000;
constexpr uint32_t kDispatchTimeoutMs = 5000;

std::wstring get_env_wide(const wchar_t* name) {
  const DWORD required = GetEnvironmentVariableW(name, nullptr, 0);
  if (required == 0) {
    return std::wstring();
  }
  std::vector<wchar_t> buffer(required);
  const DWORD written =
      GetEnvironmentVariableW(name, buffer.data(), required);
  if (written == 0 || written >= required) {
    return std::wstring();
  }
  return std::wstring(buffer.data(), written);
}

HANDLE connect_pipe(const std::wstring& pipe_name, uint32_t timeout_ms) {
  const ULONGLONG deadline = GetTickCount64() + timeout_ms;
  for (;;) {
    HANDLE pipe = CreateFileW(pipe_name.c_str(), GENERIC_READ | GENERIC_WRITE,
                              0, nullptr, OPEN_EXISTING,
                              FILE_FLAG_OVERLAPPED, nullptr);
    if (pipe != INVALID_HANDLE_VALUE) {
      return pipe;
    }
    if (GetLastError() == ERROR_PIPE_BUSY) {
      WaitNamedPipeW(pipe_name.c_str(), 50);
    } else {
      Sleep(10);
    }
    if (GetTickCount64() >= deadline) {
      return INVALID_HANDLE_VALUE;
    }
  }
}

void report_startup_error(const std::string& message) {
  const std::wstring pipe_name = get_env_wide(L"PERFCATTLE_GPU_PIPE");
  if (pipe_name.empty()) {
    return;
  }
  HANDLE pipe = connect_pipe(pipe_name, kPipeConnectTimeoutMs);
  if (pipe == INVALID_HANDLE_VALUE) {
    return;
  }
  const std::vector<uint8_t> payload(message.begin(), message.end());
  send_pipe_message(pipe, PipeMessageType::Error, payload, kDispatchTimeoutMs,
                    nullptr);
  CloseHandle(pipe);
}

}  // namespace

std::atomic<int> g_selected_backend{0};  // 0 = none, 1 = d3d11, 4 = d3d12

DWORD WINAPI hook_worker_entry(LPVOID /*param*/) {
  try {
    GpuBackend backend = GpuBackend::D3D11;
    std::string error;
    if (!resolve_hook_api_from_environment(backend, error)) {
      report_startup_error(error);
      return 0;
    }
    if (backend == GpuBackend::D3D11) {
      g_selected_backend.store(1, std::memory_order_release);
      return d3d11_hook_worker(nullptr);
    }
    if (backend == GpuBackend::D3D12) {
      g_selected_backend.store(4, std::memory_order_release);
      return d3d12_hook_worker(nullptr);
    }
    report_startup_error("unsupported GPU API selected");
    return 0;
  } catch (...) {
    return 0;
  }
}

}  // namespace perfcattle

namespace {

DWORD WINAPI hook_thread_entry(LPVOID param) {
  return perfcattle::hook_worker_entry(param);
}

}  // namespace

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID /*reserved*/) {
  if (reason == DLL_PROCESS_ATTACH) {
    perfcattle::d3d11_set_hook_instance(instance);
    perfcattle::d3d12_set_hook_instance(instance);
    DisableThreadLibraryCalls(instance);
    // Spawn the worker immediately; it blocks on the loader lock until
    // DllMain returns, so all loader-dependent work happens outside this call.
    HANDLE thread =
        CreateThread(nullptr, 0, hook_thread_entry, nullptr, 0, nullptr);
    if (thread != nullptr) {
      CloseHandle(thread);
    }
  }
  return TRUE;
}

extern "C" __declspec(dllexport) int
perfcattle_hook_is_teardown_complete() {
  const int backend = perfcattle::g_selected_backend.load();
  if (backend == 4) {
    return perfcattle::d3d12_hook_teardown_complete() ? 1 : 0;
  }
  if (backend == 1) {
    return perfcattle::d3d11_hook_teardown_complete() ? 1 : 0;
  }
  return 0;
}

extern "C" __declspec(dllexport) int perfcattle_hook_verify_teardown() {
  const int backend = perfcattle::g_selected_backend.load();
  if (backend == 4) {
    return perfcattle::d3d12_hook_verify_teardown();
  }
  if (backend == 1) {
    return perfcattle::d3d11_verify_hook_teardown();
  }
  return 1;
}

extern "C" __declspec(dllexport) int perfcattle_hook_teardown_warning_count() {
  const int backend = perfcattle::g_selected_backend.load();
  if (backend == 4) {
    return perfcattle::d3d12_hook_teardown_warning_count();
  }
  if (backend == 1) {
    return perfcattle::d3d11_hook_teardown_warning_count();
  }
  return 0;
}

extern "C" __declspec(dllexport) int perfcattle_hook_active_api_code() {
  return perfcattle::g_selected_backend.load();
}
