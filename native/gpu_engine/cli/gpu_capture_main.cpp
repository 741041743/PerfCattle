#include "perfcattle_gpu.h"

#include "capture_reader.h"
#include "gpu_api.h"
#include "result.h"
#include "target_process.h"

#include <nlohmann/json.hpp>

#include <cstdint>
#include <cstdlib>
#include <chrono>
#include <filesystem>
#include <iostream>
#include <string>
#include <system_error>
#include <vector>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

namespace {

const char* kUsage =
    "usage: gpu_capture --probe-d3d11 | --probe-d3d12\n"
    "       gpu_capture --exe <path> [--args <text>] --output <dir> "
    "[--frames N] [--timeout-ms N] [--hook-dll <path>] "
    "[--api d3d11|d3d12]\n";

std::wstring utf8_to_wide(const std::string& text) {
  if (text.empty()) {
    return std::wstring();
  }
  const int length = MultiByteToWideChar(
      CP_UTF8, MB_ERR_INVALID_CHARS, text.data(), static_cast<int>(text.size()),
      nullptr, 0);
  if (length <= 0) {
    return std::wstring();
  }
  std::wstring out(static_cast<size_t>(length), L'\0');
  MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.data(),
                      static_cast<int>(text.size()), out.data(), length);
  return out;
}

std::filesystem::path executable_directory() {
  std::vector<wchar_t> buffer(32768);
  const DWORD length = GetModuleFileNameW(nullptr, buffer.data(),
                                          static_cast<DWORD>(buffer.size()));
  if (length == 0 || length >= buffer.size()) {
    return std::filesystem::current_path();
  }
  return std::filesystem::path(std::wstring(buffer.data(), length))
      .parent_path();
}

bool parse_u32(const std::string& text, uint32_t& out) {
  if (text.empty()) {
    return false;
  }
  uint64_t value = 0;
  for (char ch : text) {
    if (ch < '0' || ch > '9') {
      return false;  // reject signs, whitespace, and non-digits
    }
    value = value * 10u + static_cast<uint64_t>(ch - '0');
    if (value > 0xFFFFFFFFull) {
      return false;
    }
  }
  out = static_cast<uint32_t>(value);
  return true;
}

int64_t now_ms() {
  return static_cast<int64_t>(
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::steady_clock::now().time_since_epoch())
          .count());
}

uint32_t remaining_timeout_ms(int64_t deadline_ms) {
  const int64_t remaining = deadline_ms - now_ms();
  if (remaining <= 0) {
    return 1u;
  }
  if (remaining > 0x7FFFFFFFll) {
    return 0x7FFFFFFFu;
  }
  return static_cast<uint32_t>(remaining);
}

int probe_api(int result, const char* label) {
  if (result == PC_OK) {
    std::cout << "{\"available\": true}\n";
    return 0;
  }
  if (result == PC_ERR_UNAVAILABLE) {
    std::cout << "{\"available\": false}\n";
    return 0;
  }

  std::cerr << "gpu_capture: " << label << " probe failed: "
            << pc_gpu_last_error() << " (code " << result << ")\n";
  return 2;
}

int probe_d3d11() { return probe_api(pc_gpu_probe_d3d11(), "D3D11"); }
int probe_d3d12() { return probe_api(pc_gpu_probe_d3d12(), "D3D12"); }

int capture_main(int argc, char** argv) {
  std::string exe;
  std::string args;
  std::string output;
  std::string hook_dll;
  std::string api = "d3d11";
  uint32_t frames = 1u;
  uint32_t timeout_ms = 10000u;

  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    auto require_value = [&](const char* option) -> bool {
      if (i + 1 >= argc) {
        std::cerr << "gpu_capture: missing value for " << option << "\n"
                  << kUsage;
        return false;
      }
      return true;
    };
    if (arg == "--exe") {
      if (!require_value("--exe")) return 1;
      exe = argv[++i];
    } else if (arg == "--args") {
      if (!require_value("--args")) return 1;
      args = argv[++i];
    } else if (arg == "--output") {
      if (!require_value("--output")) return 1;
      output = argv[++i];
    } else if (arg == "--frames") {
      if (!require_value("--frames")) return 1;
      if (!parse_u32(argv[++i], frames) || frames == 0u) {
        std::cerr << "gpu_capture: --frames must be a positive integer\n";
        return 1;
      }
    } else if (arg == "--timeout-ms") {
      if (!require_value("--timeout-ms")) return 1;
      if (!parse_u32(argv[++i], timeout_ms) || timeout_ms == 0u) {
        std::cerr << "gpu_capture: --timeout-ms must be a positive integer\n";
        return 1;
      }
    } else if (arg == "--hook-dll") {
      if (!require_value("--hook-dll")) return 1;
      hook_dll = argv[++i];
    } else if (arg == "--api") {
      if (!require_value("--api")) return 1;
      const std::string requested = argv[++i];
      perfcattle::GpuBackend backend = perfcattle::GpuBackend::D3D11;
      std::string api_error;
      if (requested.empty() ||
          !perfcattle::resolve_gpu_backend_option(requested, backend,
                                                  api_error)) {
        std::cerr << "gpu_capture: "
                  << (api_error.empty() ? "--api must be d3d11 or d3d12"
                                        : api_error)
                  << "\n"
                  << kUsage;
        return 1;
      }
      api = perfcattle::gpu_backend_name(backend);
    } else {
      std::cerr << "gpu_capture: unknown argument: " << arg << "\n" << kUsage;
      return 1;
    }
  }

  if (exe.empty()) {
    std::cerr << "gpu_capture: --exe is required\n" << kUsage;
    return 1;
  }
  if (output.empty()) {
    std::cerr << "gpu_capture: --output is required\n" << kUsage;
    return 1;
  }

  const std::wstring exe_wide = utf8_to_wide(exe);
  const std::wstring args_wide = utf8_to_wide(args);
  const std::wstring output_wide = utf8_to_wide(output);
  if (exe_wide.empty() || output_wide.empty() ||
      (!args.empty() && args_wide.empty())) {
    std::cerr << "gpu_capture: path arguments must be valid UTF-8\n";
    return 1;
  }

  std::filesystem::path hook_path;
  if (hook_dll.empty()) {
    hook_path = executable_directory() / L"perfcattle_gpu_hook.dll";
  } else {
    hook_path = utf8_to_wide(hook_dll);
    if (hook_path.empty()) {
      std::cerr << "gpu_capture: --hook-dll must be valid UTF-8\n";
      return 1;
    }
  }
  std::error_code hook_ec;
  if (!std::filesystem::exists(hook_path, hook_ec) || hook_ec ||
      !std::filesystem::is_regular_file(hook_path, hook_ec)) {
    std::cerr << "gpu_capture: hook DLL not found: " << hook_path.string()
              << "\n";
    return 1;
  }

  // --timeout-ms bounds the whole capture exchange: launch/injection
  // handshake, trigger acknowledgement, and waiting for capture completion
  // (the finalized capture.json sidecar), not target process exit.
  const int64_t deadline_ms = now_ms() + static_cast<int64_t>(timeout_ms);

  perfcattle::TargetLaunchOptions launch_options;
  launch_options.hook_dll = hook_path;
  launch_options.handshake_timeout_ms = timeout_ms;
  launch_options.api = api;

  perfcattle::TargetSession session;
  const int launch = perfcattle::launch_d3d11_target(
      exe_wide, args_wide, std::filesystem::path(output_wide), &session,
      launch_options);
  if (launch != PC_OK) {
    std::cerr << "gpu_capture: failed to launch target: "
              << perfcattle::last_error() << " (code " << launch << ")\n";
    return 1;
  }

  const int trigger =
      perfcattle::trigger_target(session, frames, remaining_timeout_ms(deadline_ms));
  if (trigger != PC_OK) {
    std::cerr << "gpu_capture: failed to trigger capture: "
              << perfcattle::last_error() << " (code " << trigger << ")\n";
    perfcattle::stop_target(session);
    return 1;
  }

  // Capture completion is signaled by the finalized capture.json sidecar
  // (complete == true). Poll for it instead of waiting for the target process
  // to exit: real targets may keep running long after Present returns, while
  // Trigger{frames} has already finished the capture.
  const std::filesystem::path output_path(output_wide);
  perfcattle::CaptureDocument document;
  bool capture_complete = false;
  bool target_exited = false;
  bool deadline_expired = false;
  for (;;) {
    try {
      document = perfcattle::CaptureReader::read(output_path);
      if (document.complete) {
        capture_complete = true;
        break;
      }
    } catch (const std::exception&) {
      // Capture files may not exist yet or may still be mid-write.
    }
    if (WaitForSingleObject(session.process, 0) == WAIT_OBJECT_0) {
      target_exited = true;
      // One final check in case the sidecar was finalized just before exit.
      try {
        document = perfcattle::CaptureReader::read(output_path);
        if (document.complete) {
          capture_complete = true;
        }
      } catch (const std::exception&) {
      }
      break;
    }
    if (now_ms() >= deadline_ms) {
      deadline_expired = true;
      break;
    }
    Sleep(10);
  }

  // Tear hooks down cleanly after completion (or on failure). stop_target
  // terminates a target that is still alive once its grace period elapses.
  perfcattle::stop_target(session);

  if (!capture_complete) {
    if (deadline_expired) {
      std::cerr << "gpu_capture: timed out after " << timeout_ms
                << " ms waiting for capture to complete\n";
    } else if (target_exited) {
      std::cerr << "gpu_capture: target exited before capture completed: "
                << output << "\n";
    } else {
      std::cerr << "gpu_capture: capture did not complete: " << output
                << "\n";
    }
    try {
      const perfcattle::CaptureDocument failed =
          perfcattle::CaptureReader::read(output_path);
      for (const std::string& warning : failed.warnings) {
        std::cerr << "gpu_capture: warning: " << warning << "\n";
      }
    } catch (const std::exception&) {
    }
    return 1;
  }

  nlohmann::json summary = nlohmann::json::object();
  summary["capture"] = output;
  summary["complete"] = document.complete;
  summary["events"] = document.events.size();
  std::cout << summary.dump() << "\n";
  return 0;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc == 2 && std::string(argv[1]) == "--probe-d3d11") {
    return probe_d3d11();
  }
  if (argc == 2 && std::string(argv[1]) == "--probe-d3d12") {
    return probe_d3d12();
  }
  return capture_main(argc, argv);
}
