#ifndef PERFCATTLE_GPU_D3D11_D3D11_SAFE_MEM_H
#define PERFCATTLE_GPU_D3D11_D3D11_SAFE_MEM_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <tlhelp32.h>

#include <cstddef>
#include <cstdint>
#include <utility>
#include <vector>

namespace perfcattle {

/* Page-level safety checks used by hook teardown.
 *
 * A target may release its D3D11 objects or unload a module before the
 * controller sends Stop or the control pipe breaks. Teardown must not
 * dereference recorded COM object pointers or write recorded IAT/EAT slots
 * that may now point into freed or unmapped memory. These helpers validate
 * the containing pages with VirtualQuery before any read or write. */

inline bool is_memory_accessible(const void* address, size_t size,
                                 bool require_write) {
  if (address == nullptr || size == 0) {
    return false;
  }
  const uintptr_t start = reinterpret_cast<uintptr_t>(address);
  const uintptr_t end = start + size;
  if (end < start) {
    return false;
  }
  uintptr_t cursor = start;
  while (cursor < end) {
    MEMORY_BASIC_INFORMATION info{};
    if (VirtualQuery(reinterpret_cast<const void*>(cursor), &info,
                     sizeof(info)) != sizeof(info)) {
      return false;
    }
    if (info.State != MEM_COMMIT) {
      return false;
    }
    const DWORD protect = info.Protect;
    if ((protect & (PAGE_GUARD | PAGE_NOACCESS)) != 0) {
      return false;
    }
    const DWORD base_protect = protect & 0xFFu;
    const bool readable = base_protect == PAGE_READONLY ||
                          base_protect == PAGE_READWRITE ||
                          base_protect == PAGE_WRITECOPY ||
                          base_protect == PAGE_EXECUTE_READ ||
                          base_protect == PAGE_EXECUTE_READWRITE ||
                          base_protect == PAGE_EXECUTE_WRITECOPY;
    if (!readable) {
      return false;
    }
    if (require_write) {
      const bool writable = base_protect == PAGE_READWRITE ||
                            base_protect == PAGE_WRITECOPY ||
                            base_protect == PAGE_EXECUTE_READWRITE ||
                            base_protect == PAGE_EXECUTE_WRITECOPY;
      if (!writable) {
        return false;
      }
    }
    const uintptr_t region_base =
        reinterpret_cast<uintptr_t>(info.BaseAddress);
    const uintptr_t region_end = region_base + info.RegionSize;
    if (region_end <= cursor) {
      return false;
    }
    cursor = region_end;
  }
  return true;
}

inline bool safe_read_pointer(const void* address, void*& out) {
  if (!is_memory_accessible(address, sizeof(void*), false)) {
    return false;
  }
  out = *reinterpret_cast<void* const*>(address);
  return true;
}

/* Writes a pointer-sized value only to committed, readable, non-guard memory.
 * Read-only pages (e.g., module import tables) are temporarily made writable
 * with VirtualProtect and restored to their previous protection afterwards. */
inline bool safe_write_pointer(void* address, void* value) {
  if (!is_memory_accessible(address, sizeof(void*), false)) {
    return false;
  }
  DWORD old_protect = 0;
  if (!VirtualProtect(address, sizeof(void*), PAGE_READWRITE, &old_protect)) {
    return false;
  }
  InterlockedExchangePointer(reinterpret_cast<PVOID volatile*>(address), value);
  DWORD ignored = 0;
  VirtualProtect(address, sizeof(void*), old_protect, &ignored);
  return true;
}

inline bool safe_read_u32(const void* address, uint32_t& out) {
  if (!is_memory_accessible(address, sizeof(uint32_t), false)) {
    return false;
  }
  out = *reinterpret_cast<const uint32_t*>(address);
  return true;
}

inline bool safe_write_u32(void* address, uint32_t value) {
  if (!is_memory_accessible(address, sizeof(uint32_t), false)) {
    return false;
  }
  DWORD old_protect = 0;
  if (!VirtualProtect(address, sizeof(uint32_t), PAGE_READWRITE,
                      &old_protect)) {
    return false;
  }
  *reinterpret_cast<volatile uint32_t*>(address) = value;
  DWORD ignored = 0;
  VirtualProtect(address, sizeof(uint32_t), old_protect, &ignored);
  return true;
}

struct LoadedModuleRange {
  uintptr_t base = 0;
  uintptr_t end = 0;
};

/* Snapshot of the current process's loaded module address ranges. Used to
 * verify that an IAT slot still belongs to a loaded module before restoring
 * it (the module may have been unloaded before teardown). */
inline std::vector<LoadedModuleRange> loaded_module_ranges() {
  std::vector<LoadedModuleRange> ranges;
  HANDLE snapshot = CreateToolhelp32Snapshot(
      TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, GetCurrentProcessId());
  if (snapshot == INVALID_HANDLE_VALUE) {
    return ranges;
  }
  MODULEENTRY32W entry{};
  entry.dwSize = sizeof(entry);
  if (Module32FirstW(snapshot, &entry)) {
    do {
      LoadedModuleRange range;
      range.base = reinterpret_cast<uintptr_t>(entry.modBaseAddr);
      range.end = range.base + entry.modBaseSize;
      if (range.end > range.base) {
        ranges.push_back(range);
      }
    } while (Module32NextW(snapshot, &entry));
  }
  CloseHandle(snapshot);
  return ranges;
}

inline bool is_address_in_module_ranges(
    const void* address, const std::vector<LoadedModuleRange>& ranges) {
  if (address == nullptr) {
    return false;
  }
  const uintptr_t target = reinterpret_cast<uintptr_t>(address);
  for (const LoadedModuleRange& range : ranges) {
    if (target >= range.base && target < range.end) {
      return true;
    }
  }
  return false;
}

inline bool is_address_in_loaded_module(const void* address) {
  return is_address_in_module_ranges(address, loaded_module_ranges());
}

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D11_D3D11_SAFE_MEM_H
