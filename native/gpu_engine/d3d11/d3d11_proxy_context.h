#ifndef PERFCATTLE_GPU_D3D11_PROXY_CONTEXT_H
#define PERFCATTLE_GPU_D3D11_PROXY_CONTEXT_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <d3d11.h>

namespace perfcattle {

/* Patches an ID3D11DeviceContext instance's vtable (idempotent) and records
 * it as a "context" resource. Observation only: every hook calls the real
 * implementation first, then updates tracked bind state or records an event. */
void install_context_hooks(ID3D11DeviceContext* context);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D11_PROXY_CONTEXT_H
