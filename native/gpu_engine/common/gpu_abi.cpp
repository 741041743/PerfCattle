#include "perfcattle_gpu.h"

#include "d3d11_replay.h"
#include "gpu_api.h"
#include "result.h"
#include "target_process.h"

#include <filesystem>
#include <iomanip>
#include <mutex>
#include <sstream>
#include <string>
#include <system_error>
#include <unordered_map>
#include <vector>

#include <nlohmann/json.hpp>

#ifdef _WIN32
#  define WIN32_LEAN_AND_MEAN
#  define NOMINMAX
#  include <windows.h>
#  include <d3d11.h>
#  include <d3d12.h>
#  include <dxgi1_4.h>
#endif

namespace {

bool is_null_or_empty(const char* value) {
  return value == nullptr || value[0] == '\0';
}

int invalid_argument(const char* message) {
  perfcattle::set_last_error(message);
  return PC_ERR_INVALID_ARGUMENT;
}

int invalid_argument(const std::string& message) {
  perfcattle::set_last_error(message);
  return PC_ERR_INVALID_ARGUMENT;
}

int unknown_session(uint32_t session_id) {
  perfcattle::set_last_error("unknown capture session: " + std::to_string(session_id));
  return PC_ERR_NOT_FOUND;
}

std::mutex g_sessions_mutex;
std::unordered_map<uint32_t, perfcattle::TargetSession> g_sessions;

#ifdef _WIN32
std::string format_hresult(HRESULT hr) {
  std::ostringstream out;
  out << "0x" << std::hex << std::uppercase << std::setw(8) << std::setfill('0')
      << static_cast<uint32_t>(hr);
  return out.str();
}

bool utf8_to_wide(const char* value, std::wstring& out) {
  if (value == nullptr) {
    out.clear();
    return true;
  }
  const int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value, -1,
                                         nullptr, 0);
  if (length <= 0) {
    return false;
  }
  std::vector<wchar_t> buffer(static_cast<size_t>(length));
  const int written = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value, -1,
                                         buffer.data(), length);
  if (written <= 0) {
    return false;
  }
  out.assign(buffer.data());
  return true;
}
#endif

bool parse_start_options(const char* options_json,
                         perfcattle::TargetLaunchOptions& out,
                         std::string& error) {
  out = perfcattle::TargetLaunchOptions{};
  if (options_json == nullptr || options_json[0] == '\0') {
    return true;
  }
  try {
    const nlohmann::json parsed = nlohmann::json::parse(options_json);
    if (!parsed.is_object()) {
      error = "invalid options_json: expected a JSON object";
      return false;
    }
    if (parsed.contains("handshake_timeout_ms")) {
      const nlohmann::json& value = parsed.at("handshake_timeout_ms");
      if (!value.is_number_integer()) {
        error = "invalid options_json: handshake_timeout_ms must be an integer";
        return false;
      }
      if (value.is_number_unsigned()) {
        const uint64_t raw = value.get<uint64_t>();
        if (raw > 0xFFFFFFFFull) {
          error = "invalid options_json: handshake_timeout_ms is out of range";
          return false;
        }
        out.handshake_timeout_ms = static_cast<uint32_t>(raw);
      } else {
        const int64_t raw = value.get<int64_t>();
        if (raw < 0 || raw > 0xFFFFFFFFll) {
          error = "invalid options_json: handshake_timeout_ms must be in range "
                  "0..4294967295";
          return false;
        }
        out.handshake_timeout_ms = static_cast<uint32_t>(raw);
      }
    }
    if (parsed.contains("api")) {
      const nlohmann::json& value = parsed.at("api");
      if (!value.is_string()) {
        error = "invalid options_json: api must be a string";
        return false;
      }
      const std::string requested = value.get<std::string>();
      if (requested.empty()) {
        error = "invalid options_json: api must not be empty";
        return false;
      }
      perfcattle::GpuBackend backend = perfcattle::GpuBackend::D3D11;
      std::string api_error;
      if (!perfcattle::resolve_gpu_backend_option(requested, backend,
                                                  api_error)) {
        error = "invalid options_json: " + api_error;
        return false;
      }
      out.api = perfcattle::gpu_backend_name(backend);
    }
    if (parsed.contains("hook_dll")) {
      const nlohmann::json& value = parsed.at("hook_dll");
      if (!value.is_string()) {
        error = "invalid options_json: hook_dll must be a string";
        return false;
      }
      const std::string hook_path = value.get<std::string>();
      if (!hook_path.empty()) {
        try {
          out.hook_dll = std::filesystem::u8path(hook_path);
        } catch (const std::exception& exception) {
          error = std::string("invalid options_json: invalid hook_dll path: ") +
                  exception.what();
          return false;
        }
      }
    }
    return true;
  } catch (const std::exception& exception) {
    error = std::string("invalid options_json: ") + exception.what();
    return false;
  }
}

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

PC_EXPORT int pc_gpu_probe_d3d12(void) {
#ifdef _WIN32
  auto try_create = [](IUnknown* adapter, HRESULT* out_hr) -> bool {
    ID3D12Device* device = nullptr;
    const HRESULT hr = D3D12CreateDevice(
        adapter, D3D_FEATURE_LEVEL_11_0, IID_ID3D12Device,
        reinterpret_cast<void**>(&device));
    if (out_hr != nullptr) {
      *out_hr = hr;
    }
    if (device != nullptr) {
      device->Release();
    }
    return SUCCEEDED(hr) && device != nullptr;
  };

  HRESULT hardware_hr = E_FAIL;
  if (try_create(nullptr, &hardware_hr)) {
    perfcattle::clear_last_error();
    return PC_OK;
  }
  HRESULT warp_hr = E_FAIL;
  IDXGIFactory4* factory = nullptr;
  if (SUCCEEDED(CreateDXGIFactory1(IID_IDXGIFactory4,
                                   reinterpret_cast<void**>(&factory))) &&
      factory != nullptr) {
    IDXGIAdapter1* warp_adapter = nullptr;
    if (SUCCEEDED(factory->EnumWarpAdapter(
            IID_IDXGIAdapter1, reinterpret_cast<void**>(&warp_adapter))) &&
        warp_adapter != nullptr) {
      ID3D12Device* device = nullptr;
      warp_hr = D3D12CreateDevice(
          warp_adapter, D3D_FEATURE_LEVEL_11_0, IID_ID3D12Device,
          reinterpret_cast<void**>(&device));
      if (SUCCEEDED(warp_hr) && device != nullptr) {
        device->Release();
        warp_adapter->Release();
        factory->Release();
        perfcattle::clear_last_error();
        return PC_OK;
      }
      if (device != nullptr) {
        device->Release();
      }
      warp_adapter->Release();
    }
    factory->Release();
  }

  std::ostringstream message;
  message << "D3D12 device creation failed: hardware HRESULT="
          << format_hresult(hardware_hr)
          << ", WARP HRESULT=" << format_hresult(warp_hr);
  perfcattle::set_last_error(message.str());
  return PC_ERR_UNAVAILABLE;
#else
  perfcattle::set_last_error("D3D12 probing is only supported on Windows");
  return PC_ERR_UNAVAILABLE;
#endif
}

PC_EXPORT int pc_gpu_start_capture(const char* target_exe, const char* target_args,
                                   const char* output_path, const char* options_json,
                                   uint32_t* session_id) {
  if (is_null_or_empty(target_exe)) {
    return invalid_argument("target_exe must not be null or empty");
  }
  if (is_null_or_empty(output_path)) {
    return invalid_argument("output_path must not be null or empty");
  }
  if (session_id == nullptr) {
    return invalid_argument("session_id must not be null");
  }
  *session_id = 0;

  perfcattle::TargetLaunchOptions options;
  std::string options_error;
  if (!parse_start_options(options_json, options, options_error)) {
    return invalid_argument(options_error);
  }

#ifdef _WIN32
  std::wstring exe_wide;
  std::wstring args_wide;
  std::wstring output_wide;
  if (!utf8_to_wide(target_exe, exe_wide)) {
    return invalid_argument("target_exe is not valid UTF-8");
  }
  if (!utf8_to_wide(target_args, args_wide)) {
    return invalid_argument("target_args is not valid UTF-8");
  }
  if (!utf8_to_wide(output_path, output_wide)) {
    return invalid_argument("output_path is not valid UTF-8");
  }

  perfcattle::TargetSession session;
  const int result = perfcattle::launch_d3d11_target(
      exe_wide, args_wide, std::filesystem::path(output_wide), &session, options);
  if (result != PC_OK) {
    return result;
  }

  {
    std::lock_guard<std::mutex> lock(g_sessions_mutex);
    const uint32_t id = session.id;
    g_sessions[id] = session;
    *session_id = id;
  }
  return PC_OK;
#else
  (void)target_args;
  (void)options_json;
  perfcattle::set_last_error("capture start is only supported on Windows");
  return PC_ERR_UNAVAILABLE;
#endif
}

PC_EXPORT int pc_gpu_trigger_capture(uint32_t session_id, uint32_t frame_count) {
  if (frame_count == 0u) {
    return invalid_argument("frame_count must be greater than zero");
  }

  std::lock_guard<std::mutex> lock(g_sessions_mutex);
  const auto it = g_sessions.find(session_id);
  if (it == g_sessions.end()) {
    return unknown_session(session_id);
  }
  return perfcattle::trigger_target(it->second, frame_count);
}

PC_EXPORT int pc_gpu_stop_capture(uint32_t session_id) {
  perfcattle::TargetSession session;
  {
    std::lock_guard<std::mutex> lock(g_sessions_mutex);
    const auto it = g_sessions.find(session_id);
    if (it == g_sessions.end()) {
      return unknown_session(session_id);
    }
    session = it->second;
    g_sessions.erase(it);
  }
  return perfcattle::stop_target(session);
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

  try {
    return perfcattle::export_capture_json(std::filesystem::u8path(capture_path),
                                           std::filesystem::u8path(json_path));
  } catch (const std::exception& exception) {
    perfcattle::set_last_error(std::string("failed to export capture JSON: ") +
                               exception.what());
    return PC_ERR_INTERNAL;
  }
}

PC_EXPORT int pc_gpu_shutdown(void) {
  std::unordered_map<uint32_t, perfcattle::TargetSession> sessions;
  {
    std::lock_guard<std::mutex> lock(g_sessions_mutex);
    sessions.swap(g_sessions);
  }
  for (auto& entry : sessions) {
    perfcattle::stop_target(entry.second);
  }
  perfcattle::clear_last_error();
  return PC_OK;
}

}  // extern "C"
