#include "d3d11_hook.h"

#include "d3d11_capture_state.h"
#include "d3d11_proxy_context.h"
#include "d3d11_proxy_device.h"
#include "perfcattle_gpu.h"
#include "pipe_protocol.h"

#include <d3d11.h>
#include <dxgi.h>
#include <tlhelp32.h>

#include <atomic>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <string>
#include <vector>

namespace perfcattle {
namespace {

constexpr uint32_t kPipeConnectTimeoutMs = 10000;
constexpr uint32_t kDispatchTimeoutMs = 5000;
constexpr size_t kTrampolineSize = 16;

using D3D11CreateDeviceFn = HRESULT(WINAPI*)(
    IDXGIAdapter*, D3D_DRIVER_TYPE, HMODULE, UINT, const D3D_FEATURE_LEVEL*,
    UINT, UINT, ID3D11Device**, D3D_FEATURE_LEVEL*, ID3D11DeviceContext**);
using D3D11CreateDeviceAndSwapChainFn = HRESULT(WINAPI*)(
    IDXGIAdapter*, D3D_DRIVER_TYPE, HMODULE, UINT, const D3D_FEATURE_LEVEL*,
    UINT, UINT, const DXGI_SWAP_CHAIN_DESC*, IDXGISwapChain**, ID3D11Device**,
    D3D_FEATURE_LEVEL*, ID3D11DeviceContext**);

std::atomic<D3D11CreateDeviceFn> g_real_create_device{nullptr};
std::atomic<D3D11CreateDeviceAndSwapChainFn>
    g_real_create_device_and_swapchain{nullptr};
HINSTANCE g_hook_instance = nullptr;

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

bool send_ack(HANDLE pipe, uint32_t result_code) {
  std::vector<uint8_t> payload;
  encode_u32_payload(result_code, payload);
  return send_pipe_message(pipe, PipeMessageType::Ack, payload,
                           kDispatchTimeoutMs, nullptr);
}

HRESULT WINAPI HookD3D11CreateDevice(
    IDXGIAdapter* adapter, D3D_DRIVER_TYPE driver_type, HMODULE software,
    UINT flags, const D3D_FEATURE_LEVEL* feature_levels,
    UINT feature_level_count, UINT sdk_version, ID3D11Device** device,
    D3D_FEATURE_LEVEL* feature_level,
    ID3D11DeviceContext** immediate_context) {
  D3D11CreateDeviceFn real = g_real_create_device.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = real(adapter, driver_type, software, flags, feature_levels,
                          feature_level_count, sdk_version, device,
                          feature_level, immediate_context);
  if (SUCCEEDED(hr)) {
    try {
      if (device != nullptr && *device != nullptr) {
        install_device_hooks(*device);
        record_device_adapter(*device);
      }
      if (immediate_context != nullptr && *immediate_context != nullptr) {
        install_context_hooks(*immediate_context);
      }
    } catch (...) {
    }
  }
  return hr;
}

HRESULT WINAPI HookD3D11CreateDeviceAndSwapChain(
    IDXGIAdapter* adapter, D3D_DRIVER_TYPE driver_type, HMODULE software,
    UINT flags, const D3D_FEATURE_LEVEL* feature_levels,
    UINT feature_level_count, UINT sdk_version,
    const DXGI_SWAP_CHAIN_DESC* swap_chain_desc, IDXGISwapChain** swap_chain,
    ID3D11Device** device, D3D_FEATURE_LEVEL* feature_level,
    ID3D11DeviceContext** immediate_context) {
  D3D11CreateDeviceAndSwapChainFn real =
      g_real_create_device_and_swapchain.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = real(adapter, driver_type, software, flags, feature_levels,
                          feature_level_count, sdk_version, swap_chain_desc,
                          swap_chain, device, feature_level,
                          immediate_context);
  if (SUCCEEDED(hr)) {
    try {
      if (device != nullptr && *device != nullptr) {
        install_device_hooks(*device);
        record_device_adapter(*device);
      }
      if (immediate_context != nullptr && *immediate_context != nullptr) {
        install_context_hooks(*immediate_context);
      }
      if (swap_chain != nullptr && *swap_chain != nullptr) {
        install_swapchain_hooks(*swap_chain);
      }
    } catch (...) {
    }
  }
  return hr;
}

struct ExportPatchTarget {
  const char* name;
  void* wrapper;
  bool found;
  uint8_t* trampoline;
};

uint8_t* allocate_near_code(HMODULE module, size_t size) {
  const uintptr_t base = reinterpret_cast<uintptr_t>(module);
  const uint64_t max_delta = 0x70000000ull;
  const uint64_t step = 0x100000ull;
  for (int direction = -1; direction <= 1; direction += 2) {
    for (uint64_t offset = step; offset < max_delta; offset += step) {
      uintptr_t candidate = 0;
      if (direction < 0) {
        if (base <= offset) {
          break;
        }
        candidate = base - offset;
      } else {
        candidate = base + offset;
      }
      candidate &= ~static_cast<uintptr_t>(0xFFFF);
      MEMORY_BASIC_INFORMATION info{};
      if (VirtualQuery(reinterpret_cast<void*>(candidate), &info,
                       sizeof(info)) != sizeof(info)) {
        continue;
      }
      if (info.State != MEM_FREE) {
        continue;
      }
      void* allocated = VirtualAlloc(reinterpret_cast<void*>(candidate), size,
                                     MEM_COMMIT | MEM_RESERVE,
                                     PAGE_EXECUTE_READWRITE);
      if (allocated != nullptr) {
        return static_cast<uint8_t*>(allocated);
      }
    }
  }
  return nullptr;
}

void write_trampoline(uint8_t* slot, void* target) {
  const uint64_t address = static_cast<uint64_t>(
      reinterpret_cast<uintptr_t>(target));
  slot[0] = 0x48;  // mov rax, imm64
  slot[1] = 0xB8;
  std::memcpy(slot + 2, &address, sizeof(address));
  slot[10] = 0xFF;  // jmp rax
  slot[11] = 0xE0;
  FlushInstructionCache(GetCurrentProcess(), slot, 12);
}

/* Best-effort replacement of d3d11.dll's export address table entries.
 * Export entries are 32-bit RVAs, so the replacement code must live within
 * 4 GiB of d3d11.dll; allocate_near_code() places a tiny absolute-jump
 * trampoline near the module. IAT patching in patch_module_imports() remains
 * the authoritative mechanism if this cannot be done. */
void patch_d3d11_exports(HMODULE d3d11) {
  const uint8_t* base = reinterpret_cast<const uint8_t*>(d3d11);
  const IMAGE_DOS_HEADER* dos =
      reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
  if (dos->e_magic != IMAGE_DOS_SIGNATURE) {
    return;
  }
  const IMAGE_NT_HEADERS* nt =
      reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
  if (nt->Signature != IMAGE_NT_SIGNATURE) {
    return;
  }
  const IMAGE_DATA_DIRECTORY& export_directory =
      nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_EXPORT];
  if (export_directory.VirtualAddress == 0 ||
      export_directory.Size == 0) {
    return;
  }
  const IMAGE_EXPORT_DIRECTORY* exports =
      reinterpret_cast<const IMAGE_EXPORT_DIRECTORY*>(
          base + export_directory.VirtualAddress);
  const DWORD* name_rvas =
      reinterpret_cast<const DWORD*>(base + exports->AddressOfNames);
  const WORD* ordinals =
      reinterpret_cast<const WORD*>(base + exports->AddressOfNameOrdinals);
  DWORD* function_rvas = reinterpret_cast<DWORD*>(
      const_cast<uint8_t*>(base) + exports->AddressOfFunctions);

  ExportPatchTarget targets[] = {
      {"D3D11CreateDevice",
       reinterpret_cast<void*>(&HookD3D11CreateDevice), false, nullptr},
      {"D3D11CreateDeviceAndSwapChain",
       reinterpret_cast<void*>(&HookD3D11CreateDeviceAndSwapChain), false,
       nullptr},
  };

  bool any_found = false;
  for (DWORD i = 0; i < exports->NumberOfNames; ++i) {
    const char* export_name =
        reinterpret_cast<const char*>(base + name_rvas[i]);
    for (ExportPatchTarget& target : targets) {
      if (std::strcmp(export_name, target.name) == 0) {
        target.found = true;
        any_found = true;
      }
    }
  }
  if (!any_found) {
    return;
  }

  // Allocate trampolines before changing any entries.
  uint8_t* trampoline_page =
      allocate_near_code(d3d11, kTrampolineSize * 2);
  if (trampoline_page == nullptr) {
    return;
  }
  size_t trampoline_index = 0;
  for (ExportPatchTarget& target : targets) {
    if (!target.found) {
      continue;
    }
    target.trampoline = trampoline_page + trampoline_index * kTrampolineSize;
    ++trampoline_index;
    write_trampoline(target.trampoline, target.wrapper);
  }

  for (DWORD i = 0; i < exports->NumberOfNames; ++i) {
    const char* export_name =
        reinterpret_cast<const char*>(base + name_rvas[i]);
    for (ExportPatchTarget& target : targets) {
      if (target.trampoline == nullptr ||
          std::strcmp(export_name, target.name) != 0) {
        continue;
      }
      const DWORD ordinal = ordinals[i];
      DWORD* entry = &function_rvas[ordinal];
      // Forwarder exports point into the export directory; never patch those.
      const DWORD rva = *entry;
      if (rva >= export_directory.VirtualAddress &&
          rva < export_directory.VirtualAddress + export_directory.Size) {
        continue;
      }
      const uint64_t delta = reinterpret_cast<uintptr_t>(target.trampoline) -
                             reinterpret_cast<uintptr_t>(base);
      if (delta == 0 || delta > 0xFFFFFFFFull) {
        continue;
      }
      DWORD old_protect = 0;
      if (!VirtualProtect(entry, sizeof(DWORD), PAGE_READWRITE,
                          &old_protect)) {
        continue;
      }
      *entry = static_cast<DWORD>(delta);
      DWORD ignored = 0;
      VirtualProtect(entry, sizeof(DWORD), old_protect, &ignored);
    }
  }
}

struct ImportHook {
  const char* name;
  void* wrapper;
  void* original;
};

void patch_iat_slot(ULONGLONG* slot, void* original, void* replacement) {
  void* current = reinterpret_cast<void*>(*slot);
  if (current != original) {
    return;
  }
  DWORD old_protect = 0;
  if (!VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &old_protect)) {
    return;
  }
  InterlockedExchangePointer(reinterpret_cast<PVOID volatile*>(slot),
                             replacement);
  DWORD ignored = 0;
  VirtualProtect(slot, sizeof(void*), old_protect, &ignored);
}

void patch_module_imports(HMODULE module, const ImportHook* hooks,
                          size_t hook_count) {
  if (module == nullptr) {
    return;
  }
  const uint8_t* base = reinterpret_cast<const uint8_t*>(module);
  const IMAGE_DOS_HEADER* dos =
      reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
  if (dos->e_magic != IMAGE_DOS_SIGNATURE) {
    return;
  }
  const IMAGE_NT_HEADERS* nt =
      reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
  if (nt->Signature != IMAGE_NT_SIGNATURE) {
    return;
  }
  const IMAGE_DATA_DIRECTORY& import_directory =
      nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
  if (import_directory.VirtualAddress == 0 || import_directory.Size == 0) {
    return;
  }
  const IMAGE_IMPORT_DESCRIPTOR* descriptor =
      reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR*>(
          base + import_directory.VirtualAddress);
  for (; descriptor->Name != 0; ++descriptor) {
    const char* dll_name =
        reinterpret_cast<const char*>(base + descriptor->Name);
    if (_stricmp(dll_name, "d3d11.dll") != 0) {
      continue;
    }
    IMAGE_THUNK_DATA64* iat = reinterpret_cast<IMAGE_THUNK_DATA64*>(
        const_cast<uint8_t*>(base) + descriptor->FirstThunk);
    if (descriptor->OriginalFirstThunk == 0) {
      for (; iat->u1.Function != 0; ++iat) {
        for (size_t i = 0; i < hook_count; ++i) {
          patch_iat_slot(&iat->u1.Function, hooks[i].original,
                         hooks[i].wrapper);
        }
      }
      continue;
    }
    const IMAGE_THUNK_DATA64* name_thunk =
        reinterpret_cast<const IMAGE_THUNK_DATA64*>(
            base + descriptor->OriginalFirstThunk);
    for (; name_thunk->u1.Function != 0; ++name_thunk, ++iat) {
      if ((name_thunk->u1.Ordinal & IMAGE_ORDINAL_FLAG64) != 0) {
        continue;
      }
      const IMAGE_IMPORT_BY_NAME* import_name =
          reinterpret_cast<const IMAGE_IMPORT_BY_NAME*>(
              base + name_thunk->u1.AddressOfData);
      const char* function_name =
          reinterpret_cast<const char*>(import_name->Name);
      for (size_t i = 0; i < hook_count; ++i) {
        if (std::strcmp(function_name, hooks[i].name) == 0) {
          patch_iat_slot(&iat->u1.Function, hooks[i].original,
                         hooks[i].wrapper);
          break;
        }
      }
    }
  }
}

void patch_all_module_imports(const ImportHook* hooks, size_t hook_count) {
  HANDLE snapshot = CreateToolhelp32Snapshot(
      TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, GetCurrentProcessId());
  if (snapshot == INVALID_HANDLE_VALUE) {
    return;
  }
  MODULEENTRY32W entry{};
  entry.dwSize = sizeof(entry);
  if (Module32FirstW(snapshot, &entry)) {
    do {
      HMODULE module = reinterpret_cast<HMODULE>(entry.modBaseAddr);
      if (module == g_hook_instance) {
        continue;
      }
      patch_module_imports(module, hooks, hook_count);
    } while (Module32NextW(snapshot, &entry));
  }
  CloseHandle(snapshot);
}

bool install_function_hooks(std::string* error) {
  HMODULE d3d11 = LoadLibraryW(L"d3d11.dll");
  if (d3d11 == nullptr) {
    if (error != nullptr) {
      *error = "failed to load d3d11.dll (error " +
               std::to_string(static_cast<unsigned long>(GetLastError())) + ")";
    }
    return false;
  }
  void* real_create =
      reinterpret_cast<void*>(GetProcAddress(d3d11, "D3D11CreateDevice"));
  void* real_create_swap = reinterpret_cast<void*>(
      GetProcAddress(d3d11, "D3D11CreateDeviceAndSwapChain"));
  if (real_create == nullptr || real_create_swap == nullptr) {
    if (error != nullptr) {
      *error = "d3d11.dll is missing D3D11CreateDevice exports";
    }
    return false;
  }
  g_real_create_device.store(
      reinterpret_cast<D3D11CreateDeviceFn>(real_create));
  g_real_create_device_and_swapchain.store(
      reinterpret_cast<D3D11CreateDeviceAndSwapChainFn>(real_create_swap));

  patch_d3d11_exports(d3d11);

  ImportHook hooks[] = {
      {"D3D11CreateDevice",
       reinterpret_cast<void*>(&HookD3D11CreateDevice), real_create},
      {"D3D11CreateDeviceAndSwapChain",
       reinterpret_cast<void*>(&HookD3D11CreateDeviceAndSwapChain),
       real_create_swap},
  };
  patch_all_module_imports(hooks, 2);
  return true;
}

}  // namespace

DWORD WINAPI d3d11_hook_worker(LPVOID /*param*/) {
  try {
    const std::wstring pipe_name = get_env_wide(L"PERFCATTLE_GPU_PIPE");
    if (pipe_name.empty()) {
      return 0;
    }
    const std::wstring capture_path =
        get_env_wide(L"PERFCATTLE_GPU_CAPTURE");
    if (!capture_path.empty()) {
      global_d3d11_capture_state().set_capture_directory(
          std::filesystem::path(capture_path));
    }

    std::string hook_error;
    if (!install_function_hooks(&hook_error)) {
      HANDLE pipe = connect_pipe(pipe_name, kPipeConnectTimeoutMs);
      if (pipe != INVALID_HANDLE_VALUE) {
        const std::string message =
            hook_error.empty() ? "failed to install D3D11 hooks" : hook_error;
        const std::vector<uint8_t> payload(message.begin(), message.end());
        send_pipe_message(pipe, PipeMessageType::Error, payload,
                          kDispatchTimeoutMs, nullptr);
        CloseHandle(pipe);
      }
      return 0;
    }

    HANDLE pipe = connect_pipe(pipe_name, kPipeConnectTimeoutMs);
    if (pipe == INVALID_HANDLE_VALUE) {
      return 0;
    }
    if (!send_pipe_message(pipe, PipeMessageType::Ready, {},
                           kDispatchTimeoutMs, nullptr)) {
      CloseHandle(pipe);
      return 0;
    }

    for (;;) {
      PipeMessage message;
      std::string recv_error;
      if (!recv_pipe_message(pipe, message, -1, &recv_error)) {
        break;
      }
      if (message.type == PipeMessageType::Trigger) {
        uint32_t frames = 0;
        std::string decode_error;
        uint32_t result_code = PC_OK;
        if (!decode_u32_payload(message.payload, frames, &decode_error)) {
          result_code = PC_ERR_IO;
        } else if (frames == 0u) {
          result_code = PC_ERR_INVALID_ARGUMENT;
        } else if (!global_d3d11_capture_state().begin_capture(frames)) {
          result_code = PC_ERR_IO;
        }
        if (!send_ack(pipe, result_code)) {
          break;
        }
      } else if (message.type == PipeMessageType::Stop) {
        global_d3d11_capture_state().stop_capture();
        (void)send_ack(pipe, PC_OK);
        CloseHandle(pipe);
        return 0;
      } else if (message.type == PipeMessageType::Error) {
        break;
      }
    }
    global_d3d11_capture_state().stop_capture();
    CloseHandle(pipe);
  } catch (...) {
  }
  return 0;
}

}  // namespace perfcattle

namespace {
DWORD WINAPI hook_thread_entry(LPVOID param) {
  return perfcattle::d3d11_hook_worker(param);
}
}  // namespace

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID /*reserved*/) {
  if (reason == DLL_PROCESS_ATTACH) {
    perfcattle::g_hook_instance = instance;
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
