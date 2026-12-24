#ifndef PERFCATTLE_GPU_COMMON_GPU_API_H
#define PERFCATTLE_GPU_COMMON_GPU_API_H

#include <string>

namespace perfcattle {

/* Desktop capture backends selectable by the Windows hook DLL and controller.
 * The numeric values intentionally match the on-disk Api codes in
 * capture_schema.h. */
enum class GpuBackend {
  D3D11 = 1,
  D3D12 = 4,
};

const char* gpu_backend_name(GpuBackend backend) noexcept;

/* Parses an explicit API name ("d3d11" or "d3d12"). Case-insensitive and
 * surrounding ASCII whitespace is ignored. Returns false for anything else
 * (including empty, "vulkan", "gles", "metal", unknown values). */
bool parse_gpu_backend(const std::string& name, GpuBackend& out) noexcept;

/* Resolves a requested API option. An empty string selects D3D11 for backward
 * compatibility; any non-empty value must name a supported desktop backend.
 * On failure `error` contains an explicit "unsupported GPU API" message. */
bool resolve_gpu_backend_option(const std::string& requested,
                                GpuBackend& out, std::string& error);

/* Reads PERFCATTLE_GPU_API from the process environment and resolves it.
 * Unset/empty defaults to D3D11; an unsupported value fails with an explicit
 * error instead of silently falling back. */
bool resolve_hook_api_from_environment(GpuBackend& out, std::string& error);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_COMMON_GPU_API_H
