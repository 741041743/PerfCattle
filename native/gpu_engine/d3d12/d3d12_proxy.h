#ifndef PERFCATTLE_GPU_D3D12_D3D12_PROXY_H
#define PERFCATTLE_GPU_D3D12_D3D12_PROXY_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <d3d12.h>
#include <dxgi1_6.h>

#include "d3d12_capture_state.h"

#include <cstddef>
#include <cstdint>
#include <string>
#include <utility>
#include <vector>

namespace perfcattle {

/* Singleton capture state shared by all D3D12 hooks in the hook DLL process. */
D3D12CaptureState& global_d3d12_capture_state();

/* Per-instance vtable interposition (observation only), kept independent from
 * the D3D11 interposition registry so the two backends can be enabled
 * separately inside one hook DLL. Copies the runtime vtable entries up to the
 * highest interface level the object reports (see QueryInterface probing),
 * replaces only the listed slots, and atomically points the object's vptr at
 * the copy. Original vtables are never modified; QueryInterface/AddRef/Release
 * and non-hooked slots keep the real implementation.
 *
 * Idempotent per object: a second call whose vptr still points at our hooked
 * table is a no-op returning false; if pointer reuse changed the object's
 * vptr, it is re-interposed against the new table. Copied tables are retained
 * for the process lifetime after teardown so in-flight calls stay safe. */
bool d3d12_interpose_vtable(
    void* object, size_t slot_count,
    const std::vector<std::pair<size_t, void*>>& overrides);

struct D3D12InterfaceVtableLevel {
  const char* name;
  GUID iid;
  size_t slots;
};

struct D3D12VtableSizeSelection {
  size_t slots = 0;
  const char* interface_name = nullptr;
};

D3D12VtableSizeSelection d3d12_probe_interface_vtable_size(
    void* object, const D3D12InterfaceVtableLevel* levels, size_t level_count,
    size_t fallback_slots, const char* fallback_name);

void set_d3d12_hooks_enabled(bool enabled);
bool d3d12_hooks_enabled();
void d3d12_restore_object_hooks();
size_t d3d12_verify_object_vtables_restored();
size_t d3d12_patched_object_count();

void record_d3d12_teardown_warning(const std::string& warning);
size_t d3d12_teardown_warning_count();
std::vector<std::string> d3d12_teardown_warnings();

/* Test-only helper: drops tracked object records without touching memory. */
void d3d12_reset_object_hook_registry_for_testing();

uint64_t d3d12_pointer_key(const void* pointer);
uint32_t d3d12_resource_id_for_pointer(const void* pointer);
uint32_t d3d12_register_resource_pointer(const void* pointer,
                                         const ResourceRecord& record);
uint32_t d3d12_ensure_resource_for(ID3D12Resource* resource);

/* Installs observation-only hooks on the COM objects created by the target.
 * All are idempotent per object and call the real implementation first. */
void d3d12_install_device_hooks(ID3D12Device* device);
void d3d12_install_command_queue_hooks(ID3D12CommandQueue* queue);
void d3d12_install_command_list_hooks(ID3D12GraphicsCommandList* list);
void d3d12_install_swapchain_hooks(IDXGISwapChain* swapchain);
void d3d12_install_factory_hooks(void* factory);

/* Publishes DXGI adapter vendor/device/description into the capture state. */
void d3d12_record_device_adapter(ID3D12Device* device);

const char* d3d12_dxgi_format_name(DXGI_FORMAT format) noexcept;
std::string d3d12_wide_to_utf8(const wchar_t* text);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D12_D3D12_PROXY_H
