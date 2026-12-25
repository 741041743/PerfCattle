#ifndef PERFCATTLE_GPU_D3D11_PROXY_DEVICE_H
#define PERFCATTLE_GPU_D3D11_PROXY_DEVICE_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>

#include "d3d11_capture_state.h"

#include <cstddef>
#include <cstdint>
#include <string>
#include <utility>
#include <vector>

namespace perfcattle {

/* Singleton capture state shared by all D3D11 hooks in the hook DLL process. */
D3D11CaptureState& global_d3d11_capture_state();

/* Per-instance vtable interposition (observation only).
 *
 * Copies the runtime vtable entries of the object up to the slot count for
 * the highest interface level the object reports (see
 * probe_interface_vtable_size) into a private array, overwrites the listed
 * slots with our hook functions, and atomically points the object's vptr at
 * the copy. Every non-hooked slot (including IUnknown
 * QueryInterface/AddRef/Release) remains the real implementation, so
 * reference counting and interface queries behave exactly as before. The
 * original vtable is never modified.
 *
 * Idempotent per object: a second call for the same object whose vptr still
 * points at our hooked table is a no-op returning false. If the address now
 * holds a different object (its vptr changed, e.g. pointer reuse after
 * release), it is re-interposed against the new vtable and returns true.
 *
 * Copied vtable arrays are intentionally retained for the process lifetime
 * even after teardown, because an in-flight call may still be reading the
 * hooked table. restore_d3d11_object_hooks() restores every object's vptr to
 * its original table; the arrays themselves are not freed. */
bool interpose_vtable(void* object, size_t slot_count,
                      const std::vector<std::pair<size_t, void*>>& overrides);

/* Interface-level probing contract: QueryInterface each level from highest to
 * lowest on the real object, release every successful query reference, and
 * use the slot count of the first supported interface (falling back to the
 * base interface count if nothing succeeds). This prevents copying more
 * slots than the runtime vtable actually has on older implementations. */
struct InterfaceVtableLevel {
  const char* name;
  GUID iid;
  size_t slots;
};

struct VtableSizeSelection {
  size_t slots = 0;
  const char* interface_name = nullptr;
};

VtableSizeSelection probe_interface_vtable_size(
    void* object, const InterfaceVtableLevel* levels, size_t level_count,
    size_t fallback_slots, const char* fallback_name);

/* Global hook enable flag and teardown support. Teardown sets the flag false
 * first so no new object is interposed, then restores all patched vptrs.
 * Restoring validates target memory with VirtualQuery and skips stale objects
 * (released COM objects) with a recorded teardown warning instead of
 * dereferencing freed memory. Both operations are idempotent and safe while
 * the target is rendering. */
void set_d3d11_hooks_enabled(bool enabled);
bool d3d11_hooks_enabled();
void restore_d3d11_object_hooks();
/* Returns the number of accessible recorded objects whose vptr does not match
 * the original table. Unreadable (freed) object addresses are skipped with a
 * warning rather than dereferenced. */
size_t d3d11_verify_object_vtables_restored();
size_t d3d11_patched_object_count();

/* Teardown diagnostics: when a recorded object or patch target is no longer
 * backed by accessible memory (released COM object, unloaded module), teardown
 * skips it and records a warning here instead of crashing the target. */
void record_d3d11_teardown_warning(const std::string& warning);
size_t d3d11_teardown_warning_count();
std::vector<std::string> d3d11_teardown_warnings();

/* Test-only helper: drops tracked object records without touching memory.
 * Unit tests use it to isolate themselves from objects that were stack
 * allocated in other tests and have since gone out of scope. */
void d3d11_reset_object_hook_registry_for_testing();

/* Maps a COM object pointer to its registered resource ID (0 if unknown). */
uint32_t resource_id_for_pointer(const void* pointer);

/* Registers `resource` as a texture2d or buffer resource if it is not known
 * yet, and returns its stable ID (0 if the resource is neither). Any
 * QueryInterface reference is released. */
uint32_t ensure_resource_for(ID3D11Resource* resource);

/* Registers metadata for a created ID3D11Texture2D/ID3D11Buffer. */
uint32_t register_texture2d_resource(ID3D11Texture2D* texture,
                                     const D3D11_TEXTURE2D_DESC* desc);
void register_buffer_resource(ID3D11Buffer* buffer,
                              const D3D11_BUFFER_DESC* desc);

/* Patches an ID3D11Device instance's vtable (idempotent). */
void install_device_hooks(ID3D11Device* device);
/* Publishes DXGI adapter vendor/device/description into the capture state. */
void record_device_adapter(ID3D11Device* device);
/* Registers the swapchain descriptor and patches Present (idempotent). */
void install_swapchain_hooks(IDXGISwapChain* swapchain);

/* Interposes DXGI factory swapchain creation (CreateSwapChain,
 * CreateSwapChainForHwnd, CreateSwapChainForComposition) so a swapchain
 * created after D3D11CreateDevice (not only via
 * D3D11CreateDeviceAndSwapChain) still gets Present hooked when the passed
 * device is a D3D11 device. Observation only and idempotent per factory. */
void install_factory_hooks(void* factory);

/* Resolves IDXGIDevice::GetAdapter()->GetParent() from a D3D11 device and
 * installs factory hooks on that factory (covers apps that never call
 * CreateDXGIFactory* themselves). */
void install_device_factory_hooks(ID3D11Device* device);

/* Installs context hooks; defined in d3d11_proxy_context.cpp. */
void install_context_hooks(ID3D11DeviceContext* context);

std::string wide_to_utf8(const wchar_t* text);
const char* dxgi_format_name(DXGI_FORMAT format) noexcept;

/* Thread-local guard used while the hook itself performs internal D3D11 work
 * (backbuffer thumbnail readback). While active, hook observers skip
 * recording/installing so internal COM objects and calls never appear in the
 * capture or recurse into interception. Nests safely. */
bool d3d11_internal_call_suppressed() noexcept;
class ScopedD3D11InternalCall {
 public:
  ScopedD3D11InternalCall() noexcept;
  ~ScopedD3D11InternalCall();
  ScopedD3D11InternalCall(const ScopedD3D11InternalCall&) = delete;
  ScopedD3D11InternalCall& operator=(const ScopedD3D11InternalCall&) = delete;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D11_PROXY_DEVICE_H
