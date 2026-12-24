#ifndef PERFCATTLE_GPU_D3D11_D3D11_HOOK_H
#define PERFCATTLE_GPU_D3D11_D3D11_HOOK_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

namespace perfcattle {

/* Worker thread body of the injected hook DLL.
 *
 * Reads PERFCATTLE_GPU_PIPE and PERFCATTLE_GPU_CAPTURE from the environment,
 * installs the D3D11CreateDevice* function hooks, sends Ready on the control
 * pipe, then serves Trigger/Stop messages until the pipe closes or Stop
 * arrives. Must be started from DllMain on a separate thread so it never
 * performs loader-dependent work under the loader lock. */
DWORD WINAPI d3d11_hook_worker(LPVOID param);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D11_D3D11_HOOK_H
