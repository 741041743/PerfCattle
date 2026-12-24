#include "perfcattle_gpu.h"

#include "result.h"

#include <filesystem>
#include <iomanip>
#include <sstream>
#include <string>
#include <system_error>

#ifdef _WIN32
#  define WIN32_LEAN_AND_MEAN
#  define NOMINMAX
#  include <windows.h>
#  include <d3d11.h>
#endif

namespace {

bool is_null_or_empty(const char* value) {
  return value == nullptr || value[0] == '\0';
}

int invalid_argument(const char* message) {
  perfcattle::set_last_error(message);
  return PC_ERR_INVALID_ARGUMENT;
}

int unknown_session(uint32_t session_id) {
  perfcattle::set_last_error("unknown capture session: " + std::to_string(session_id));
  return PC_ERR_NOT_FOUND;
}

#ifdef _WIN32
std::string format_hresult(HRESULT hr) {
  std::ostringstream out;
  out << "0x" << std::hex << std::uppercase << std::setw(8) << std::setfill('0')
      << static_cast<uint32_t>(hr);
  return out.str();
}
#endif

}  // namespace

extern "C" {

PC_EXPORT uint32_t pc_gpu_engine_version(void) {
  perfcattle::clear_last_error();
  return PC_GPU_ABI_VERSION;
}

PC_EXPORT const char* pc_gpu_last_error(void) {
  return perfcattle::last_error();
}

PC_EXPORT int pc_gpu_probe_d3d11(void) {
#ifdef _WIN32
  ID3D11Device* device = nullptr;
  D3D_FEATURE_LEVEL feature_level = D3D_FEATURE_LEVEL_11_0;

  const HRESULT hardware_hr =
      D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, 0, nullptr, 0,
                        D3D11_SDK_VERSION, &device, &feature_level, nullptr);
  HRESULT warp_hr = E_FAIL;
  if (FAILED(hardware_hr) || device == nullptr) {
    if (device != nullptr) {
      device->Release();
      device = nullptr;
    }
    warp_hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, 0, nullptr, 0,
                                D3D11_SDK_VERSION, &device, &feature_level, nullptr);
  }

  if (device != nullptr && (SUCCEEDED(hardware_hr) || SUCCEEDED(warp_hr))) {
    device->Release();
    perfcattle::clear_last_error();
    return PC_OK;
  }
  if (device != nullptr) {
    device->Release();
  }

  std::ostringstream message;
  message << "D3D11 device creation failed: hardware HRESULT="
          << format_hresult(hardware_hr) << ", WARP HRESULT=" << format_hresult(warp_hr);
  perfcattle::set_last_error(message.str());
  return PC_ERR_UNAVAILABLE;
#else
  perfcattle::set_last_error("D3D11 probing is only supported on Windows");
  return PC_ERR_UNAVAILABLE;
#endif
}

PC_EXPORT int pc_gpu_start_capture(const char* target_exe, const char* target_args,
                                   const char* output_path, const char* options_json,
                                   uint32_t* session_id) {
  (void)target_args;
  (void)options_json;

  if (is_null_or_empty(target_exe)) {
    return invalid_argument("target_exe must not be null or empty");
  }
  if (is_null_or_empty(output_path)) {
    return invalid_argument("output_path must not be null or empty");
  }
  if (session_id == nullptr) {
    return invalid_argument("session_id must not be null");
  }

  perfcattle::set_last_error("capture start is not implemented in this build");
  return PC_ERR_NOT_IMPLEMENTED;
}

PC_EXPORT int pc_gpu_trigger_capture(uint32_t session_id, uint32_t frame_count) {
  if (frame_count == 0u) {
    return invalid_argument("frame_count must be greater than zero");
  }
  return unknown_session(session_id);
}

PC_EXPORT int pc_gpu_stop_capture(uint32_t session_id) {
  return unknown_session(session_id);
}

PC_EXPORT int pc_gpu_replay_to_json(const char* capture_path, const char* json_path,
                                    const char* options_json) {
  (void)options_json;

  if (is_null_or_empty(capture_path)) {
    return invalid_argument("capture_path must not be null or empty");
  }
  if (is_null_or_empty(json_path)) {
    return invalid_argument("json_path must not be null or empty");
  }

  const std::filesystem::path capture_file(capture_path);
  std::error_code ec;
  const bool exists = std::filesystem::exists(capture_file, ec);
  if (ec) {
    perfcattle::set_last_error("failed to inspect capture path '" +
                               std::string(capture_path) + "': " + ec.message());
    return PC_ERR_IO;
  }
  if (!exists) {
    perfcattle::set_last_error("capture file not found: " + std::string(capture_path));
    return PC_ERR_NOT_FOUND;
  }
  const bool regular_file = std::filesystem::is_regular_file(capture_file, ec);
  if (ec) {
    perfcattle::set_last_error("failed to inspect capture path '" +
                               std::string(capture_path) + "': " + ec.message());
    return PC_ERR_IO;
  }
  if (!regular_file) {
    perfcattle::set_last_error("capture path is not a regular file: " +
                               std::string(capture_path));
    return PC_ERR_IO;
  }

  perfcattle::set_last_error("capture replay is not implemented in this build");
  return PC_ERR_NOT_IMPLEMENTED;
}

PC_EXPORT int pc_gpu_shutdown(void) {
  perfcattle::clear_last_error();
  return PC_OK;
}

}  // extern "C"
