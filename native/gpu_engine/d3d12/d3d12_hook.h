#ifndef PERFCATTLE_GPU_D3D12_D3D12_HOOK_H
#define PERFCATTLE_GPU_D3D12_D3D12_HOOK_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <mutex>
#include <string>
#include <vector>

namespace perfcattle {

/* Worker thread body of the injected hook DLL when PERFCATTLE_GPU_API=d3d12.
 * Installs D3D12CreateDevice / CreateDXGIFactory* function hooks, serves the
 * Ready/Trigger/Stop control protocol, and tears everything down on Stop or
 * pipe loss. Mirrors d3d11_hook_worker(). */
DWORD WINAPI d3d12_hook_worker(LPVOID param);

/* Teardown diagnostics for the dispatcher exports. */
bool d3d12_hook_teardown_complete();
int d3d12_hook_verify_teardown();
int d3d12_hook_teardown_warning_count();

/* Lets the common hook entry point tell the IAT patcher which module is the
 * injected hook DLL itself so it is never patched. */
void d3d12_set_hook_instance(HMODULE module);

/* Function-hook installation, idempotent (a second call is a no-op). Exposed
 * for tests; production calls it once from d3d12_hook_worker(). */
bool d3d12_install_function_hooks(std::string* error);
void d3d12_restore_function_hooks();
size_t d3d12_verify_function_hooks_restored();
void d3d12_function_patch_counts(size_t* iat_count, size_t* export_count);

/* Testable IAT / EAT patch registry. Production uses a single global instance
 * with module-range validation enabled; unit tests exercise restore and
 * VirtualQuery guard behavior with heap-allocated slots. */
class D3D12PatchRegistry {
 public:
  explicit D3D12PatchRegistry(bool require_module_range_for_iat = false);
  ~D3D12PatchRegistry();
  D3D12PatchRegistry(const D3D12PatchRegistry&) = delete;
  D3D12PatchRegistry& operator=(const D3D12PatchRegistry&) = delete;

  bool patch_iat_slot(ULONGLONG* slot, void* original, void* replacement);
  bool patch_export_rva(DWORD* entry, DWORD original_rva, DWORD patched_rva);
  void restore();
  void reset_patch_records();
  size_t verify_restored() const;
  size_t iat_patch_count() const;
  size_t export_patch_count() const;
  std::vector<std::string> warnings() const;
  void clear_warnings();

 private:
  struct IatPatch {
    ULONGLONG* slot = nullptr;
    void* original = nullptr;
    void* replacement = nullptr;
  };
  struct ExportPatch {
    DWORD* entry = nullptr;
    DWORD original_rva = 0;
    DWORD patched_rva = 0;
  };

  void record_warning_locked(const std::string& warning);

  mutable std::mutex mutex_;
  bool require_module_range_for_iat_ = false;
  std::vector<IatPatch> iat_patches_;
  std::vector<ExportPatch> export_patches_;
  mutable std::vector<std::string> warnings_;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D12_D3D12_HOOK_H
