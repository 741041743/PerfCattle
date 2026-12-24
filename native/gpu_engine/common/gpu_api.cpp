#include "gpu_api.h"

#include <cctype>
#include <cstdlib>
#include <vector>

#ifdef _WIN32
#  ifndef WIN32_LEAN_AND_MEAN
#    define WIN32_LEAN_AND_MEAN
#  endif
#  ifndef NOMINMAX
#    define NOMINMAX
#  endif
#  include <windows.h>
#endif

namespace perfcattle {
namespace {

std::string normalized_name(const std::string& value) {
  size_t begin = 0;
  size_t end = value.size();
  while (begin < end &&
         std::isspace(static_cast<unsigned char>(value[begin])) != 0) {
    ++begin;
  }
  while (end > begin &&
         std::isspace(static_cast<unsigned char>(value[end - 1])) != 0) {
    --end;
  }
  std::string out;
  out.reserve(end - begin);
  for (size_t i = begin; i < end; ++i) {
    out.push_back(static_cast<char>(std::tolower(
        static_cast<unsigned char>(value[i]))));
  }
  return out;
}

std::string environment_value_utf8(const wchar_t* name) {
#ifdef _WIN32
  const DWORD required = GetEnvironmentVariableW(name, nullptr, 0);
  if (required == 0) {
    return std::string();
  }
  std::vector<wchar_t> wide(required);
  const DWORD written =
      GetEnvironmentVariableW(name, wide.data(), required);
  if (written == 0 || written >= required) {
    return std::string();
  }
  const int size = WideCharToMultiByte(CP_UTF8, 0, wide.data(),
                                       static_cast<int>(written), nullptr, 0,
                                       nullptr, nullptr);
  if (size <= 0) {
    return std::string();
  }
  std::string out(static_cast<size_t>(size), '\0');
  WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(written),
                      out.data(), size, nullptr, nullptr);
  return out;
#else
  (void)name;
  const char* raw = std::getenv("PERFCATTLE_GPU_API");
  return raw != nullptr ? std::string(raw) : std::string();
#endif
}

}  // namespace

const char* gpu_backend_name(GpuBackend backend) noexcept {
  switch (backend) {
    case GpuBackend::D3D11:
      return "d3d11";
    case GpuBackend::D3D12:
      return "d3d12";
    default:
      return "unknown";
  }
}

bool parse_gpu_backend(const std::string& name, GpuBackend& out) noexcept {
  const std::string normalized = normalized_name(name);
  if (normalized == "d3d11") {
    out = GpuBackend::D3D11;
    return true;
  }
  if (normalized == "d3d12") {
    out = GpuBackend::D3D12;
    return true;
  }
  return false;
}

bool resolve_gpu_backend_option(const std::string& requested,
                                GpuBackend& out, std::string& error) {
  if (normalized_name(requested).empty()) {
    out = GpuBackend::D3D11;
    return true;
  }
  if (parse_gpu_backend(requested, out)) {
    return true;
  }
  error = "unsupported GPU API '" + requested +
          "' (supported on Windows desktop: d3d11, d3d12)";
  return false;
}

bool resolve_hook_api_from_environment(GpuBackend& out, std::string& error) {
  return resolve_gpu_backend_option(
      environment_value_utf8(L"PERFCATTLE_GPU_API"), out, error);
}

}  // namespace perfcattle
