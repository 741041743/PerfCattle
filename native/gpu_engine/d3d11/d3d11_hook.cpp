#include "d3d11_hook.h"

#include "d3d11_capture_state.h"
#include "d3d11_patch.h"
#include "d3d11_proxy_context.h"
#include "d3d11_proxy_device.h"
#include "d3d11_safe_mem.h"
#include "pipe_protocol.h"
#include "result.h"

#include <d3d11.h>
#include <dxgi.h>
#include <tlhelp32.h>

#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <mutex>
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
using CreateDXGIFactoryFn = HRESULT(WINAPI*)(REFIID, void**);
using CreateDXGIFactory1Fn = HRESULT(WINAPI*)(REFIID, void**);
using CreateDXGIFactory2Fn = HRESULT(WINAPI*)(UINT, REFIID, void**);

std::atomic<D3D11CreateDeviceFn> g_real_create_device{nullptr};
std::atomic<D3D11CreateDeviceAndSwapChainFn>
    g_real_create_device_and_swapchain{nullptr};
std::atomic<CreateDXGIFactoryFn> g_real_create_factory{nullptr};
std::atomic<CreateDXGIFactory1Fn> g_real_create_factory1{nullptr};
std::atomic<CreateDXGIFactory2Fn> g_real_create_factory2{nullptr};
thread_local bool g_suppress_factory_hooks = false;
HINSTANCE g_hook_instance = nullptr;

std::mutex g_patch_mutex;

struct IatPatch {
  ULONGLONG* slot = nullptr;
  void* original = nullptr;
  void* replacement = nullptr;
};

struct EatPatch {
  DWORD* entry = nullptr;
  DWORD original_rva = 0;
  DWORD patched_rva = 0;
};

struct EatTrampolinePage {
  uint8_t* address = nullptr;
  size_t size = 0;
};

std::vector<IatPatch> g_iat_patches;
std::vector<EatPatch> g_eat_patches;
std::vector<EatTrampolinePage> g_eat_trampoline_pages;

std::string pointer_text(const void* pointer) {
  char buffer[32];
  std::snprintf(buffer, sizeof(buffer), "0x%llx",
                static_cast<unsigned long long>(
                    reinterpret_cast<uintptr_t>(pointer)));
  return std::string(buffer);
}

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
  const bool previous_suppress = g_suppress_factory_hooks;
  g_suppress_factory_hooks = true;
  const HRESULT hr = real(adapter, driver_type, software, flags, feature_levels,
                          feature_level_count, sdk_version, device,
                          feature_level, immediate_context);
  g_suppress_factory_hooks = previous_suppress;
  if (SUCCEEDED(hr)) {
    try {
      if (device != nullptr && *device != nullptr) {
        install_device_hooks(*device);
        record_device_adapter(*device);
        install_device_factory_hooks(*device);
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
  const bool previous_suppress = g_suppress_factory_hooks;
  g_suppress_factory_hooks = true;
  const HRESULT hr = real(adapter, driver_type, software, flags, feature_levels,
                          feature_level_count, sdk_version, swap_chain_desc,
                          swap_chain, device, feature_level,
                          immediate_context);
  g_suppress_factory_hooks = previous_suppress;
  if (SUCCEEDED(hr)) {
    try {
      if (device != nullptr && *device != nullptr) {
        install_device_hooks(*device);
        record_device_adapter(*device);
        install_device_factory_hooks(*device);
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

void hook_factory_if_present(HRESULT hr, void** ppFactory) {
  if (g_suppress_factory_hooks) {
    return;
  }
  if (SUCCEEDED(hr) && ppFactory != nullptr && *ppFactory != nullptr) {
    try {
      install_factory_hooks(*ppFactory);
    } catch (...) {
    }
  }
}

HRESULT WINAPI HookCreateDXGIFactory(REFIID riid, void** ppFactory) {
  CreateDXGIFactoryFn real = g_real_create_factory.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = real(riid, ppFactory);
  hook_factory_if_present(hr, ppFactory);
  return hr;
}

HRESULT WINAPI HookCreateDXGIFactory1(REFIID riid, void** ppFactory) {
  CreateDXGIFactory1Fn real = g_real_create_factory1.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = real(riid, ppFactory);
  hook_factory_if_present(hr, ppFactory);
  return hr;
}

HRESULT WINAPI HookCreateDXGIFactory2(UINT flags, REFIID riid,
                                      void** ppFactory) {
  CreateDXGIFactory2Fn real = g_real_create_factory2.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = real(flags, riid, ppFactory);
  hook_factory_if_present(hr, ppFactory);
  return hr;
}

uint8_t* allocate_near_code(HMODULE module, size_t size) {
  // Export entries are 32-bit unsigned RVAs, so the trampoline must live
  // above the module base at a delta in (0, 0xFFFFFFFF]. Only scan upward;
  // a below-base page would wrap when subtracted from the module base.
  const uintptr_t base = reinterpret_cast<uintptr_t>(module);
  const uint64_t max_delta = 0x70000000ull;
  const uint64_t step = 0x100000ull;
  for (uint64_t offset = step; offset + size < max_delta; offset += step) {
    uintptr_t candidate = (base + offset) & ~static_cast<uintptr_t>(0xFFFF);
    if (candidate <= base) {
      continue;
    }
    uint32_t ignored_delta = 0;
    if (!compute_export_trampoline_delta(module,
                                         reinterpret_cast<void*>(candidate),
                                         &ignored_delta)) {
      continue;
    }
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
struct ExportPatchTarget {
  const char* name;
  void* wrapper;
  bool found;
  uint8_t* trampoline;
};

void patch_module_exports(HMODULE module, ExportPatchTarget* targets,
                          size_t target_count) {
  if (module == nullptr || targets == nullptr || target_count == 0) {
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

  bool any_found = false;
  for (DWORD i = 0; i < exports->NumberOfNames; ++i) {
    const char* export_name =
        reinterpret_cast<const char*>(base + name_rvas[i]);
    for (size_t t = 0; t < target_count; ++t) {
      if (std::strcmp(export_name, targets[t].name) == 0) {
        targets[t].found = true;
        any_found = true;
      }
    }
  }
  if (!any_found) {
    return;
  }

  // Allocate trampolines before changing any entries.
  const size_t trampoline_page_size = kTrampolineSize * target_count;
  uint8_t* trampoline_page =
      allocate_near_code(module, trampoline_page_size);
  if (trampoline_page == nullptr) {
    return;
  }
  size_t trampoline_index = 0;
  for (size_t t = 0; t < target_count; ++t) {
    if (!targets[t].found) {
      continue;
    }
    targets[t].trampoline =
        trampoline_page + trampoline_index * kTrampolineSize;
    ++trampoline_index;
    write_trampoline(targets[t].trampoline, targets[t].wrapper);
  }

  size_t patched_count = 0;
  for (DWORD i = 0; i < exports->NumberOfNames; ++i) {
    const char* export_name =
        reinterpret_cast<const char*>(base + name_rvas[i]);
    for (size_t t = 0; t < target_count; ++t) {
      if (targets[t].trampoline == nullptr ||
          std::strcmp(export_name, targets[t].name) != 0) {
        continue;
      }
      const DWORD ordinal = ordinals[i];
      DWORD* entry = &function_rvas[ordinal];
      // Forwarder exports point into the export directory; never patch those.
      const DWORD original_rva = *entry;
      if (original_rva >= export_directory.VirtualAddress &&
          original_rva < export_directory.VirtualAddress + export_directory.Size) {
        continue;
      }
      uint32_t delta = 0;
      if (!compute_export_trampoline_delta(
              module, targets[t].trampoline, &delta) ||
          delta == 0u) {
        continue;
      }
      DWORD old_protect = 0;
      if (!VirtualProtect(entry, sizeof(DWORD), PAGE_READWRITE,
                          &old_protect)) {
        continue;
      }
      *entry = delta;
      DWORD ignored = 0;
      VirtualProtect(entry, sizeof(DWORD), old_protect, &ignored);
      ++patched_count;
      std::lock_guard<std::mutex> lock(g_patch_mutex);
      g_eat_patches.push_back(
          EatPatch{entry, original_rva, static_cast<DWORD>(delta)});
    }
  }
  if (patched_count == 0) {
    // Nothing could be redirected; release the unused trampoline page.
    VirtualFree(trampoline_page, 0, MEM_RELEASE);
  } else {
    // The trampoline page is kept for the process lifetime (an in-flight
    // caller may still be executing the jump stub after teardown restores the
    // export entry). It starts RWX only so write_trampoline() can populate it;
    // teardown drops it to PAGE_EXECUTE_READ once EAT restoration completes.
    std::lock_guard<std::mutex> lock(g_patch_mutex);
    g_eat_trampoline_pages.push_back(
        EatTrampolinePage{trampoline_page, trampoline_page_size});
  }
}

struct ImportHook {
  const char* dll_name;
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
  std::lock_guard<std::mutex> lock(g_patch_mutex);
  g_iat_patches.push_back(IatPatch{slot, original, replacement});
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
    bool any_hook = false;
    for (size_t i = 0; i < hook_count; ++i) {
      if (_stricmp(dll_name, hooks[i].dll_name) == 0) {
        any_hook = true;
        break;
      }
    }
    if (!any_hook) {
      continue;
    }
    IMAGE_THUNK_DATA64* iat = reinterpret_cast<IMAGE_THUNK_DATA64*>(
        const_cast<uint8_t*>(base) + descriptor->FirstThunk);
    if (descriptor->OriginalFirstThunk == 0) {
      for (; iat->u1.Function != 0; ++iat) {
        for (size_t i = 0; i < hook_count; ++i) {
          if (_stricmp(dll_name, hooks[i].dll_name) != 0) {
            continue;
          }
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
        if (_stricmp(dll_name, hooks[i].dll_name) == 0 &&
            std::strcmp(function_name, hooks[i].name) == 0) {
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
  // Never patch the injected hook DLL or the system D3D11/DXGI modules: their
  // internal calls (for example internal factory creation inside
  // D3D11CreateDevice) must remain untouched so observation only wraps
  // application-visible objects.
  const HMODULE d3d11_module = GetModuleHandleW(L"d3d11.dll");
  const HMODULE dxgi_module = GetModuleHandleW(L"dxgi.dll");
  MODULEENTRY32W entry{};
  entry.dwSize = sizeof(entry);
  if (Module32FirstW(snapshot, &entry)) {
    do {
      HMODULE module = reinterpret_cast<HMODULE>(entry.modBaseAddr);
      if (module == g_hook_instance || module == d3d11_module ||
          module == dxgi_module) {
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
  HMODULE dxgi = LoadLibraryW(L"dxgi.dll");
  if (dxgi == nullptr) {
    if (error != nullptr) {
      *error = "failed to load dxgi.dll (error " +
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
  void* real_factory =
      reinterpret_cast<void*>(GetProcAddress(dxgi, "CreateDXGIFactory"));
  void* real_factory1 =
      reinterpret_cast<void*>(GetProcAddress(dxgi, "CreateDXGIFactory1"));
  void* real_factory2 =
      reinterpret_cast<void*>(GetProcAddress(dxgi, "CreateDXGIFactory2"));
  if (real_factory == nullptr || real_factory1 == nullptr ||
      real_factory2 == nullptr) {
    if (error != nullptr) {
      *error = "dxgi.dll is missing CreateDXGIFactory exports";
    }
    return false;
  }
  g_real_create_device.store(
      reinterpret_cast<D3D11CreateDeviceFn>(real_create));
  g_real_create_device_and_swapchain.store(
      reinterpret_cast<D3D11CreateDeviceAndSwapChainFn>(real_create_swap));
  g_real_create_factory.store(
      reinterpret_cast<CreateDXGIFactoryFn>(real_factory));
  g_real_create_factory1.store(
      reinterpret_cast<CreateDXGIFactory1Fn>(real_factory1));
  g_real_create_factory2.store(
      reinterpret_cast<CreateDXGIFactory2Fn>(real_factory2));

  ExportPatchTarget d3d11_targets[] = {
      {"D3D11CreateDevice",
       reinterpret_cast<void*>(&HookD3D11CreateDevice), false, nullptr},
      {"D3D11CreateDeviceAndSwapChain",
       reinterpret_cast<void*>(&HookD3D11CreateDeviceAndSwapChain), false,
       nullptr},
  };
  patch_module_exports(d3d11, d3d11_targets, 2);

  ExportPatchTarget dxgi_targets[] = {
      {"CreateDXGIFactory", reinterpret_cast<void*>(&HookCreateDXGIFactory),
       false, nullptr},
      {"CreateDXGIFactory1",
       reinterpret_cast<void*>(&HookCreateDXGIFactory1), false, nullptr},
      {"CreateDXGIFactory2",
       reinterpret_cast<void*>(&HookCreateDXGIFactory2), false, nullptr},
  };
  patch_module_exports(dxgi, dxgi_targets, 3);

  ImportHook hooks[] = {
      {"d3d11.dll", "D3D11CreateDevice",
       reinterpret_cast<void*>(&HookD3D11CreateDevice), real_create},
      {"d3d11.dll", "D3D11CreateDeviceAndSwapChain",
       reinterpret_cast<void*>(&HookD3D11CreateDeviceAndSwapChain),
       real_create_swap},
      {"dxgi.dll", "CreateDXGIFactory",
       reinterpret_cast<void*>(&HookCreateDXGIFactory), real_factory},
      {"dxgi.dll", "CreateDXGIFactory1",
       reinterpret_cast<void*>(&HookCreateDXGIFactory1), real_factory1},
      {"dxgi.dll", "CreateDXGIFactory2",
       reinterpret_cast<void*>(&HookCreateDXGIFactory2), real_factory2},
  };
  patch_all_module_imports(hooks, 5);
  return true;
}

void restore_function_hooks() {
  std::lock_guard<std::mutex> lock(g_patch_mutex);
  for (const EatPatch& patch : g_eat_patches) {
    if (patch.entry == nullptr) {
      continue;
    }
    uint32_t current_rva = 0;
    if (!safe_read_u32(patch.entry, current_rva)) {
      record_d3d11_teardown_warning(
          "skipped restoring EAT entry at " + pointer_text(patch.entry) +
          ": memory is no longer accessible");
      continue;
    }
    if (current_rva != patch.patched_rva) {
      continue;
    }
    if (!safe_write_u32(patch.entry, patch.original_rva)) {
      record_d3d11_teardown_warning(
          "failed to restore EAT entry at " + pointer_text(patch.entry));
    }
  }
  const std::vector<LoadedModuleRange> module_ranges = loaded_module_ranges();
  for (const IatPatch& patch : g_iat_patches) {
    if (patch.slot == nullptr) {
      continue;
    }
    // The importing module may have been unloaded before Stop/pipe loss. Its
    // IAT page can be unmapped or reused for unrelated memory; only restore
    // slots that still belong to a loaded module and remain accessible.
    if (!is_address_in_module_ranges(patch.slot, module_ranges)) {
      record_d3d11_teardown_warning(
          "skipped restoring IAT slot at " + pointer_text(patch.slot) +
          ": containing module is no longer loaded");
      continue;
    }
    void* current = nullptr;
    if (!safe_read_pointer(patch.slot, current)) {
      record_d3d11_teardown_warning(
          "skipped restoring IAT slot at " + pointer_text(patch.slot) +
          ": memory is no longer accessible");
      continue;
    }
    if (current != patch.replacement) {
      continue;
    }
    if (!safe_write_pointer(patch.slot, patch.original)) {
      record_d3d11_teardown_warning(
          "failed to restore IAT slot at " + pointer_text(patch.slot));
    }
  }
  // All EAT entries pointing at the trampoline are restored; no further writes
  // are needed. Keep the pages executable for any in-flight caller but drop
  // write permission.
  for (const EatTrampolinePage& page : g_eat_trampoline_pages) {
    if (page.address == nullptr || page.size == 0) {
      continue;
    }
    if (!is_memory_accessible(page.address, page.size, false)) {
      continue;
    }
    DWORD old_protect = 0;
    VirtualProtect(page.address, page.size, PAGE_EXECUTE_READ, &old_protect);
  }
}

size_t verify_function_hooks_restored() {
  std::lock_guard<std::mutex> lock(g_patch_mutex);
  size_t mismatches = 0;
  for (const EatPatch& patch : g_eat_patches) {
    if (patch.entry == nullptr) {
      ++mismatches;
      continue;
    }
    uint32_t value = 0;
    if (!safe_read_u32(patch.entry, value)) {
      record_d3d11_teardown_warning(
          "skipped verifying EAT entry at " + pointer_text(patch.entry) +
          ": memory is no longer accessible");
      // A slot that could not be verified is a teardown failure, not a pass
      // (same contract as D3D12PatchRegistry::verify_restored()).
      ++mismatches;
      continue;
    }
    if (value != patch.original_rva) {
      ++mismatches;
    }
  }
  const std::vector<LoadedModuleRange> module_ranges = loaded_module_ranges();
  for (const IatPatch& patch : g_iat_patches) {
    if (patch.slot == nullptr) {
      ++mismatches;
      continue;
    }
    if (!is_address_in_module_ranges(patch.slot, module_ranges)) {
      record_d3d11_teardown_warning(
          "skipped verifying IAT slot at " + pointer_text(patch.slot) +
          ": containing module is no longer loaded");
      ++mismatches;
      continue;
    }
    void* value = nullptr;
    if (!safe_read_pointer(patch.slot, value)) {
      record_d3d11_teardown_warning(
          "skipped verifying IAT slot at " + pointer_text(patch.slot) +
          ": memory is no longer accessible");
      ++mismatches;
      continue;
    }
    if (value != patch.original) {
      ++mismatches;
    }
  }
  return mismatches;
}

std::atomic<bool> g_teardown_started{false};
std::atomic<bool> g_teardown_complete{false};

/* Restores every patch installed by this worker: function import/export
 * entries and per-object vptrs, stops/finalizes any active capture, and marks
 * the DLL inert. Idempotent. The DLL stays mapped and copied vtables /
 * trampolines stay allocated for the process lifetime so in-flight calls can
 * finish reading them safely; no hook or patch remains active after this. */
void teardown_hooks() {
  if (g_teardown_started.exchange(true)) {
    return;
  }
  set_d3d11_hooks_enabled(false);
  restore_d3d11_object_hooks();
  restore_function_hooks();
  // stop_capture() finalizes an active capture incomplete and always clears
  // tracked resources/bind state (active or not), so teardown needs only this.
  global_d3d11_capture_state().stop_capture();
  g_teardown_complete.store(true, std::memory_order_release);
}

bool hook_teardown_complete() {
  return g_teardown_complete.load(std::memory_order_acquire);
}

/* Bitmask: 0 = fully restored; 1 = teardown not complete; 2 = hooks still
 * enabled; 4 = an object vptr still points at a hooked table; 8 = an IAT/EAT
 * slot still differs from its original value. */
int verify_hook_teardown() {
  int failures = 0;
  if (!hook_teardown_complete()) {
    failures |= 1;
  }
  if (d3d11_hooks_enabled()) {
    failures |= 2;
  }
  if (d3d11_verify_object_vtables_restored() != 0) {
    failures |= 4;
  }
  if (verify_function_hooks_restored() != 0) {
    failures |= 8;
  }
  return failures;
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
    // Every exit path below (Stop, pipe loss, connect/Ready failure) restores
    // all vtable/IAT/EAT patches and finalizes any active capture.
    struct TeardownGuard {
      ~TeardownGuard() { teardown_hooks(); }
    } teardown_guard;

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
        // Controller gone/crashed or pipe broken: tear down and exit.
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
          // A second trigger after a capture has already completed or been
          // stopped is rejected explicitly; the target's hooks stay attached
          // but the recorder maps were cleared at capture end, so a second
          // capture cannot reconstruct pre-existing resource/bind state.
          result_code = global_d3d11_capture_state().capture_finished()
                            ? PC_ERR_INVALID_ARGUMENT
                            : PC_ERR_IO;
        }
        if (!send_ack(pipe, result_code)) {
          break;
        }
      } else if (message.type == PipeMessageType::Stop) {
        teardown_hooks();
        (void)send_ack(pipe, PC_OK);
        CloseHandle(pipe);
        return 0;
      } else if (message.type == PipeMessageType::Error) {
        break;
      }
    }
    teardown_hooks();
    CloseHandle(pipe);
  } catch (...) {
  }
  return 0;
}

void d3d11_set_hook_instance(HMODULE module) {
  g_hook_instance = module;
}

bool d3d11_hook_teardown_complete() {
  return hook_teardown_complete();
}

int d3d11_verify_hook_teardown() {
  return verify_hook_teardown();
}

int d3d11_hook_teardown_warning_count() {
  return static_cast<int>(d3d11_teardown_warning_count());
}

}  // namespace perfcattle
