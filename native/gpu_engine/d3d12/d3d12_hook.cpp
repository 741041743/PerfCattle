#include "d3d12_hook.h"

#include "d3d12_capture_state.h"
#include "d3d12_proxy.h"
#include "export_patch.h"
#include "gpu_api.h"
#include "pipe_protocol.h"
#include "result.h"
#include "safe_mem.h"

#include <d3d12.h>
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

using D3D12CreateDeviceFn = HRESULT(WINAPI*)(IUnknown*, D3D_FEATURE_LEVEL,
                                             REFIID, void**);
using CreateDXGIFactoryFn = HRESULT(WINAPI*)(REFIID, void**);
using CreateDXGIFactory1Fn = HRESULT(WINAPI*)(REFIID, void**);
using CreateDXGIFactory2Fn = HRESULT(WINAPI*)(UINT, REFIID, void**);

std::atomic<D3D12CreateDeviceFn> g_real_create_device{nullptr};
thread_local bool g_suppress_factory_hooks = false;
std::atomic<CreateDXGIFactoryFn> g_real_create_factory{nullptr};
std::atomic<CreateDXGIFactory1Fn> g_real_create_factory1{nullptr};
std::atomic<CreateDXGIFactory2Fn> g_real_create_factory2{nullptr};
HMODULE g_hook_instance = nullptr;

std::mutex g_function_patch_mutex;
std::atomic<bool> g_function_hooks_installed{false};
D3D12PatchRegistry g_patch_registry(true);

struct EatTrampolinePage {
  uint8_t* address = nullptr;
  size_t size = 0;
};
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

/* ----------------------------------------------------- function hooks */

void hook_device_if_present(void* device_pointer, REFIID riid) {
  if (device_pointer == nullptr) {
    return;
  }
  try {
    ID3D12Device* device = nullptr;
    IUnknown* unknown = reinterpret_cast<IUnknown*>(device_pointer);
    if (SUCCEEDED(unknown->QueryInterface(
            IID_ID3D12Device, reinterpret_cast<void**>(&device))) &&
        device != nullptr) {
      d3d12_install_device_hooks(device);
      d3d12_record_device_adapter(device);
      device->Release();
    }
  } catch (...) {
  }
  (void)riid;
}

HRESULT WINAPI Hook_D3D12CreateDevice(IUnknown* adapter,
                                      D3D_FEATURE_LEVEL minimum_level,
                                      REFIID riid, void** ppDevice) {
  D3D12CreateDeviceFn real = g_real_create_device.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const bool previous_suppress = g_suppress_factory_hooks;
  g_suppress_factory_hooks = true;
  const HRESULT hr = real(adapter, minimum_level, riid, ppDevice);
  g_suppress_factory_hooks = previous_suppress;
  if (SUCCEEDED(hr) && ppDevice != nullptr && *ppDevice != nullptr) {
    hook_device_if_present(*ppDevice, riid);
  }
  return hr;
}

void hook_factory_if_present(HRESULT hr, void** ppFactory) {
  if (g_suppress_factory_hooks) {
    return;
  }
  if (SUCCEEDED(hr) && ppFactory != nullptr && *ppFactory != nullptr) {
    try {
      d3d12_install_factory_hooks(*ppFactory);
    } catch (...) {
    }
  }
}

HRESULT WINAPI Hook_CreateDXGIFactory(REFIID riid, void** ppFactory) {
  CreateDXGIFactoryFn real = g_real_create_factory.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = real(riid, ppFactory);
  hook_factory_if_present(hr, ppFactory);
  return hr;
}

HRESULT WINAPI Hook_CreateDXGIFactory1(REFIID riid, void** ppFactory) {
  CreateDXGIFactory1Fn real = g_real_create_factory1.load();
  if (real == nullptr) {
    return E_FAIL;
  }
  const HRESULT hr = real(riid, ppFactory);
  hook_factory_if_present(hr, ppFactory);
  return hr;
}

HRESULT WINAPI Hook_CreateDXGIFactory2(UINT flags, REFIID riid,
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

struct ExportPatchTarget {
  const char* name;
  void* wrapper;
  bool found;
  uint8_t* trampoline;
};

void patch_module_exports(HMODULE module, ExportPatchTarget* targets,
                          size_t target_count) {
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
  const IMAGE_DATA_DIRECTORY& export_directory =
      nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_EXPORT];
  if (export_directory.VirtualAddress == 0 || export_directory.Size == 0) {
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

  uint8_t* trampoline_page =
      allocate_near_code(module, kTrampolineSize * target_count);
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
      const DWORD original_rva = *entry;
      if (original_rva >= export_directory.VirtualAddress &&
          original_rva <
              export_directory.VirtualAddress + export_directory.Size) {
        // Forwarder export: never patch entries that point into the export
        // directory. IAT patching remains authoritative for imports.
        continue;
      }
      uint32_t delta = 0;
      if (!compute_export_trampoline_delta(module, targets[t].trampoline,
                                           &delta) ||
          delta == 0u) {
        continue;
      }
      if (g_patch_registry.patch_export_rva(entry, original_rva, delta)) {
        ++patched_count;
      }
    }
  }
  if (patched_count == 0) {
    VirtualFree(trampoline_page, 0, MEM_RELEASE);
  } else {
    // Caller (d3d12_install_function_hooks) holds g_function_patch_mutex.
    g_eat_trampoline_pages.push_back(
        EatTrampolinePage{trampoline_page, kTrampolineSize * target_count});
  }
}

struct ImportHook {
  const char* dll_name;
  const char* name;
  WORD ordinal;
  void* wrapper;
  void* original;
};

WORD find_export_ordinal(HMODULE module, const char* target_name) {
  if (module == nullptr || target_name == nullptr) {
    return 0;
  }
  const uint8_t* base = reinterpret_cast<const uint8_t*>(module);
  const IMAGE_DOS_HEADER* dos =
      reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
  if (dos->e_magic != IMAGE_DOS_SIGNATURE) {
    return 0;
  }
  const IMAGE_NT_HEADERS* nt =
      reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
  if (nt->Signature != IMAGE_NT_SIGNATURE) {
    return 0;
  }
  const IMAGE_DATA_DIRECTORY& export_directory =
      nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_EXPORT];
  if (export_directory.VirtualAddress == 0 || export_directory.Size == 0) {
    return 0;
  }
  const IMAGE_EXPORT_DIRECTORY* exports =
      reinterpret_cast<const IMAGE_EXPORT_DIRECTORY*>(
          base + export_directory.VirtualAddress);
  const DWORD* name_rvas =
      reinterpret_cast<const DWORD*>(base + exports->AddressOfNames);
  const WORD* ordinals =
      reinterpret_cast<const WORD*>(base + exports->AddressOfNameOrdinals);
  for (DWORD i = 0; i < exports->NumberOfNames; ++i) {
    const char* export_name =
        reinterpret_cast<const char*>(base + name_rvas[i]);
    if (std::strcmp(export_name, target_name) == 0) {
      return static_cast<WORD>(exports->Base + ordinals[i]);
    }
  }
  return 0;
}

bool hook_matches_dll(const ImportHook& hook, const char* dll_name) {
  return dll_name != nullptr && _stricmp(dll_name, hook.dll_name) == 0;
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
      if (hook_matches_dll(hooks[i], dll_name)) {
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
          if (!hook_matches_dll(hooks[i], dll_name)) {
            continue;
          }
          g_patch_registry.patch_iat_slot(&iat->u1.Function, hooks[i].original,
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
        const WORD ordinal = static_cast<WORD>(
            name_thunk->u1.Ordinal & 0xFFFFu);
        for (size_t i = 0; i < hook_count; ++i) {
          if (hook_matches_dll(hooks[i], dll_name) &&
              hooks[i].ordinal != 0 && hooks[i].ordinal == ordinal) {
            g_patch_registry.patch_iat_slot(&iat->u1.Function,
                                            hooks[i].original,
                                            hooks[i].wrapper);
            break;
          }
        }
        continue;
      }
      const IMAGE_IMPORT_BY_NAME* import_name =
          reinterpret_cast<const IMAGE_IMPORT_BY_NAME*>(
              base + name_thunk->u1.AddressOfData);
      const char* function_name =
          reinterpret_cast<const char*>(import_name->Name);
      for (size_t i = 0; i < hook_count; ++i) {
        if (hook_matches_dll(hooks[i], dll_name) &&
            std::strcmp(function_name, hooks[i].name) == 0) {
          g_patch_registry.patch_iat_slot(&iat->u1.Function, hooks[i].original,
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
  // Never patch the injected hook DLL or the DXGI/D3D12 system modules
  // themselves: their internal calls (for example D3D12CreateDevice creating
  // an internal DXGI factory) must remain untouched so observation only wraps
  // application-visible objects.
  const HMODULE d3d12_module = GetModuleHandleW(L"d3d12.dll");
  const HMODULE dxgi_module = GetModuleHandleW(L"dxgi.dll");
  const HMODULE d3d12_core_module = GetModuleHandleW(L"D3D12Core.dll");
  MODULEENTRY32W entry{};
  entry.dwSize = sizeof(entry);
  if (Module32FirstW(snapshot, &entry)) {
    do {
      HMODULE module = reinterpret_cast<HMODULE>(entry.modBaseAddr);
      if (module == g_hook_instance || module == d3d12_module ||
          module == dxgi_module || module == d3d12_core_module) {
        continue;
      }
      patch_module_imports(module, hooks, hook_count);
    } while (Module32NextW(snapshot, &entry));
  }
  CloseHandle(snapshot);
}

}  // namespace

/* ------------------------------------------------- D3D12PatchRegistry */

D3D12PatchRegistry::D3D12PatchRegistry(bool require_module_range_for_iat)
    : require_module_range_for_iat_(require_module_range_for_iat) {}

D3D12PatchRegistry::~D3D12PatchRegistry() = default;

void D3D12PatchRegistry::record_warning_locked(const std::string& warning) {
  warnings_.push_back(warning);
}

bool D3D12PatchRegistry::patch_iat_slot(ULONGLONG* slot, void* original,
                                        void* replacement) {
  if (slot == nullptr || replacement == nullptr) {
    return false;
  }
  std::lock_guard<std::mutex> lock(mutex_);
  void* current = nullptr;
  if (!safe_read_pointer(slot, current) || current != original) {
    return false;
  }
  if (!safe_write_pointer(slot, replacement)) {
    return false;
  }
  iat_patches_.push_back(IatPatch{slot, original, replacement});
  return true;
}

bool D3D12PatchRegistry::patch_export_rva(DWORD* entry, DWORD original_rva,
                                          DWORD patched_rva) {
  if (entry == nullptr) {
    return false;
  }
  std::lock_guard<std::mutex> lock(mutex_);
  uint32_t current = 0;
  if (!safe_read_u32(entry, current) || current != original_rva) {
    return false;
  }
  if (!safe_write_u32(entry, patched_rva)) {
    return false;
  }
  export_patches_.push_back(ExportPatch{entry, original_rva, patched_rva});
  return true;
}

void D3D12PatchRegistry::restore() {
  std::lock_guard<std::mutex> lock(mutex_);
  for (const ExportPatch& patch : export_patches_) {
    if (patch.entry == nullptr) {
      record_warning_locked("skipped restoring EAT entry: null entry");
      continue;
    }
    uint32_t current_rva = 0;
    if (!safe_read_u32(patch.entry, current_rva)) {
      record_warning_locked("skipped restoring EAT entry at " +
                            pointer_text(patch.entry) +
                            ": memory is no longer accessible");
      continue;
    }
    if (current_rva != patch.patched_rva) {
      continue;
    }
    if (!safe_write_u32(patch.entry, patch.original_rva)) {
      record_warning_locked("failed to restore EAT entry at " +
                            pointer_text(patch.entry));
    }
  }
  std::vector<LoadedModuleRange> module_ranges;
  if (require_module_range_for_iat_) {
    module_ranges = loaded_module_ranges();
  }
  for (const IatPatch& patch : iat_patches_) {
    if (patch.slot == nullptr) {
      record_warning_locked("skipped restoring IAT slot: null slot");
      continue;
    }
    if (require_module_range_for_iat_ &&
        !is_address_in_module_ranges(patch.slot, module_ranges)) {
      record_warning_locked("skipped restoring IAT slot at " +
                            pointer_text(patch.slot) +
                            ": containing module is no longer loaded");
      continue;
    }
    void* current = nullptr;
    if (!safe_read_pointer(patch.slot, current)) {
      record_warning_locked("skipped restoring IAT slot at " +
                            pointer_text(patch.slot) +
                            ": memory is no longer accessible");
      continue;
    }
    if (current != patch.replacement) {
      continue;
    }
    if (!safe_write_pointer(patch.slot, patch.original)) {
      record_warning_locked("failed to restore IAT slot at " +
                            pointer_text(patch.slot));
    }
  }
}

void D3D12PatchRegistry::reset_patch_records() {
  std::lock_guard<std::mutex> lock(mutex_);
  iat_patches_.clear();
  export_patches_.clear();
}

size_t D3D12PatchRegistry::verify_restored() const {
  std::lock_guard<std::mutex> lock(mutex_);
  size_t mismatches = 0;
  for (const ExportPatch& patch : export_patches_) {
    if (patch.entry == nullptr) {
      ++mismatches;
      continue;
    }
    uint32_t value = 0;
    if (!safe_read_u32(patch.entry, value)) {
      warnings_.push_back("skipped verifying EAT entry at " +
                          pointer_text(patch.entry) +
                          ": memory is no longer accessible");
      // A slot that could not be restored/verified is a teardown failure,
      // not a pass.
      ++mismatches;
      continue;
    }
    if (value != patch.original_rva) {
      ++mismatches;
    }
  }
  std::vector<LoadedModuleRange> module_ranges;
  if (require_module_range_for_iat_) {
    module_ranges = loaded_module_ranges();
  }
  for (const IatPatch& patch : iat_patches_) {
    if (patch.slot == nullptr) {
      ++mismatches;
      continue;
    }
    if (require_module_range_for_iat_ &&
        !is_address_in_module_ranges(patch.slot, module_ranges)) {
      warnings_.push_back("skipped verifying IAT slot at " +
                          pointer_text(patch.slot) +
                          ": containing module is no longer loaded");
      ++mismatches;
      continue;
    }
    void* value = nullptr;
    if (!safe_read_pointer(patch.slot, value)) {
      warnings_.push_back("skipped verifying IAT slot at " +
                          pointer_text(patch.slot) +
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

size_t D3D12PatchRegistry::iat_patch_count() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return iat_patches_.size();
}

size_t D3D12PatchRegistry::export_patch_count() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return export_patches_.size();
}

std::vector<std::string> D3D12PatchRegistry::warnings() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return warnings_;
}

void D3D12PatchRegistry::clear_warnings() {
  std::lock_guard<std::mutex> lock(mutex_);
  warnings_.clear();
}

/* -------------------------------------------------- function hook install */

bool d3d12_install_function_hooks(std::string* error) {
  std::lock_guard<std::mutex> lock(g_function_patch_mutex);
  if (g_function_hooks_installed.load(std::memory_order_acquire)) {
    return true;
  }
  // Records from a previous capture are only cleared once a new install
  // replaces them, never before teardown verification has inspected them.
  g_patch_registry.reset_patch_records();
  HMODULE d3d12 = LoadLibraryW(L"d3d12.dll");
  if (d3d12 == nullptr) {
    if (error != nullptr) {
      *error = "failed to load d3d12.dll (error " +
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
  void* real_create_device =
      reinterpret_cast<void*>(GetProcAddress(d3d12, "D3D12CreateDevice"));
  void* real_factory =
      reinterpret_cast<void*>(GetProcAddress(dxgi, "CreateDXGIFactory"));
  void* real_factory1 =
      reinterpret_cast<void*>(GetProcAddress(dxgi, "CreateDXGIFactory1"));
  void* real_factory2 =
      reinterpret_cast<void*>(GetProcAddress(dxgi, "CreateDXGIFactory2"));
  if (real_create_device == nullptr || real_factory == nullptr ||
      real_factory1 == nullptr || real_factory2 == nullptr) {
    if (error != nullptr) {
      *error = "d3d12.dll/dxgi.dll is missing required D3D12/DXGI exports";
    }
    return false;
  }
  g_real_create_device.store(
      reinterpret_cast<D3D12CreateDeviceFn>(real_create_device));
  g_real_create_factory.store(
      reinterpret_cast<CreateDXGIFactoryFn>(real_factory));
  g_real_create_factory1.store(
      reinterpret_cast<CreateDXGIFactory1Fn>(real_factory1));
  g_real_create_factory2.store(
      reinterpret_cast<CreateDXGIFactory2Fn>(real_factory2));

  ExportPatchTarget d3d12_targets[] = {
      {"D3D12CreateDevice", reinterpret_cast<void*>(&Hook_D3D12CreateDevice),
       false, nullptr},
  };
  patch_module_exports(d3d12, d3d12_targets, 1);

  ExportPatchTarget dxgi_targets[] = {
      {"CreateDXGIFactory", reinterpret_cast<void*>(&Hook_CreateDXGIFactory),
       false, nullptr},
      {"CreateDXGIFactory1",
       reinterpret_cast<void*>(&Hook_CreateDXGIFactory1), false, nullptr},
      {"CreateDXGIFactory2",
       reinterpret_cast<void*>(&Hook_CreateDXGIFactory2), false, nullptr},
  };
  patch_module_exports(dxgi, dxgi_targets, 3);

  ImportHook hooks[] = {
      {"d3d12.dll", "D3D12CreateDevice",
       find_export_ordinal(d3d12, "D3D12CreateDevice"),
       reinterpret_cast<void*>(&Hook_D3D12CreateDevice), real_create_device},
      {"dxgi.dll", "CreateDXGIFactory", find_export_ordinal(dxgi, "CreateDXGIFactory"),
       reinterpret_cast<void*>(&Hook_CreateDXGIFactory), real_factory},
      {"dxgi.dll", "CreateDXGIFactory1", find_export_ordinal(dxgi, "CreateDXGIFactory1"),
       reinterpret_cast<void*>(&Hook_CreateDXGIFactory1), real_factory1},
      {"dxgi.dll", "CreateDXGIFactory2", find_export_ordinal(dxgi, "CreateDXGIFactory2"),
       reinterpret_cast<void*>(&Hook_CreateDXGIFactory2), real_factory2},
  };
  patch_all_module_imports(hooks, 4);
  g_function_hooks_installed.store(true, std::memory_order_release);
  return true;
}

void d3d12_restore_function_hooks() {
  std::lock_guard<std::mutex> lock(g_function_patch_mutex);
  g_patch_registry.restore();
  // Keep the patch records until verification so
  // d3d12_verify_function_hooks_restored()/d3d12_hook_verify_teardown() can
  // actually re-read every patched slot. They are cleared on the next install.
  g_function_hooks_installed.store(false, std::memory_order_release);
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

size_t d3d12_verify_function_hooks_restored() {
  return g_patch_registry.verify_restored();
}

void d3d12_function_patch_counts(size_t* iat_count, size_t* export_count) {
  if (iat_count != nullptr) {
    *iat_count = g_patch_registry.iat_patch_count();
  }
  if (export_count != nullptr) {
    *export_count = g_patch_registry.export_patch_count();
  }
}

void d3d12_set_hook_instance(HMODULE module) {
  g_hook_instance = module;
}

/* --------------------------------------------------------------- teardown */

std::atomic<bool> g_teardown_started{false};
std::atomic<bool> g_teardown_complete{false};

void teardown_hooks() {
  if (g_teardown_started.exchange(true)) {
    return;
  }
  set_d3d12_hooks_enabled(false);
  d3d12_restore_object_hooks();
  d3d12_restore_function_hooks();
  global_d3d12_capture_state().stop_capture();
  g_teardown_complete.store(true, std::memory_order_release);
}

bool d3d12_hook_teardown_complete() {
  return g_teardown_complete.load(std::memory_order_acquire);
}

int d3d12_hook_verify_teardown() {
  int failures = 0;
  if (!d3d12_hook_teardown_complete()) {
    failures |= 1;
  }
  if (d3d12_hooks_enabled()) {
    failures |= 2;
  }
  if (d3d12_verify_object_vtables_restored() != 0) {
    failures |= 4;
  }
  if (d3d12_verify_function_hooks_restored() != 0) {
    failures |= 8;
  }
  return failures;
}

int d3d12_hook_teardown_warning_count() {
  return static_cast<int>(d3d12_teardown_warning_count() +
                          g_patch_registry.warnings().size());
}

}  // namespace perfcattle

DWORD WINAPI perfcattle::d3d12_hook_worker(LPVOID /*param*/) {
  try {
    const std::wstring pipe_name = get_env_wide(L"PERFCATTLE_GPU_PIPE");
    if (pipe_name.empty()) {
      return 0;
    }
    const std::wstring capture_path =
        get_env_wide(L"PERFCATTLE_GPU_CAPTURE");
    if (!capture_path.empty()) {
      global_d3d12_capture_state().set_capture_directory(
          std::filesystem::path(capture_path));
    }

    std::string hook_error;
    if (!d3d12_install_function_hooks(&hook_error)) {
      HANDLE pipe = connect_pipe(pipe_name, kPipeConnectTimeoutMs);
      if (pipe != INVALID_HANDLE_VALUE) {
        const std::string message =
            hook_error.empty() ? "failed to install D3D12 hooks" : hook_error;
        const std::vector<uint8_t> payload(message.begin(), message.end());
        send_pipe_message(pipe, PipeMessageType::Error, payload,
                          kDispatchTimeoutMs, nullptr);
        CloseHandle(pipe);
      }
      return 0;
    }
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
        } else if (!global_d3d12_capture_state().begin_capture(frames)) {
          result_code = global_d3d12_capture_state().capture_finished()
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
