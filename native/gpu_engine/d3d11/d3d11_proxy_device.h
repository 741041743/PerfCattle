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
 * Copies `slot_count` entries from the object's current vtable into a private
 * array, overwrites the listed slots with our hook functions, and atomically
 * points the object's vptr at the copy. Every non-hooked slot (including
 * IUnknown QueryInterface/AddRef/Release) remains the real implementation, so
 * reference counting and interface queries behave exactly as before. The
 * original vtable is never modified. Idempotent per object: a second call for
 * the same object is a no-op returning false. The copied vtable arrays are
 * intentionally kept alive for the process lifetime because objects can
 * outlive the hook installation call. */
bool interpose_vtable(void* object, size_t slot_count,
                      const std::vector<std::pair<size_t, void*>>& overrides);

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

/* Installs context hooks; defined in d3d11_proxy_context.cpp. */
void install_context_hooks(ID3D11DeviceContext* context);

std::string wide_to_utf8(const wchar_t* text);
const char* dxgi_format_name(DXGI_FORMAT format) noexcept;

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D11_PROXY_DEVICE_H
