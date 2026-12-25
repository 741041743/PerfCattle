#include "perfcattle_gpu.h"

#include "android_control.h"
#include "android_deployer.h"

#include <nlohmann/json.hpp>

#include <cerrno>
#include <cmath>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <iterator>
#include <string>
#include <vector>

namespace {

const char* kUsage =
    "usage: gpu_android probe [--serial S] [--adb PATH]\n"
    "       gpu_android capture --package P --layer-apk APK --output DIR\n"
    "              [--app-apk APK] [--serial S] [--frames N]\n"
    "              [--api vulkan|gles] [--timeout-seconds N]\n"
    "              [--wait-trigger] [--trigger-delay-ms N]\n"
    "              [--activity NAME] [--remote-dir DIR] [--adb PATH]\n"
    "       gpu_android trigger [--serial S] [--adb PATH]\n"
    "       gpu_android cancel [--serial S] [--adb PATH]\n"
    "       gpu_android cleanup --package P [--serial S] [--snapshot FILE]\n"
    "              [--api vulkan|gles] [--remote-dir DIR] [--adb PATH]\n";

const char* const kAllAndroidSettings[] = {
    "enable_gpu_debug_layers",
    "gpu_debug_app",
    "gpu_debug_layers",
    "gpu_debug_layer_app",
    "gpu_debug_layers_gles",
};

const char* const kAllAndroidProperties[] = {
    "debug.perfcattle.capture_dir",
    "debug.perfcattle.frames",
    "debug.perfcattle.wait_trigger",
    "debug.perfcattle.trigger",
    "debug.perfcattle.cancel",
    "debug.gles.layers",
};

bool load_snapshot_file(const std::string& path,
                        perfcattle::AndroidDeviceSnapshot* snapshot,
                        std::string* error) {
  std::ifstream in(path, std::ios::binary);
  if (!in.is_open()) {
    *error = "cannot open snapshot file: " + path;
    return false;
  }
  const std::string text((std::istreambuf_iterator<char>(in)),
                         std::istreambuf_iterator<char>());
  nlohmann::json parsed;
  try {
    parsed = nlohmann::json::parse(text);
  } catch (const std::exception& exc) {
    *error = std::string("invalid snapshot JSON: ") + exc.what();
    return false;
  }
  if (!parsed.is_object() || !parsed.contains("settings") ||
      !parsed.contains("properties") || !parsed["settings"].is_object() ||
      !parsed["properties"].is_object()) {
    *error = "snapshot JSON must contain settings and properties objects";
    return false;
  }
  perfcattle::AndroidDeviceSnapshot result;
  result.captured = true;
  for (const char* key : kAllAndroidSettings) {
    if (!parsed["settings"].contains(key)) {
      continue;
    }
    const auto& value = parsed["settings"][key];
    if (value.is_null()) {
      result.settings[key] = "";
    } else if (value.is_string()) {
      result.settings[key] = value.get<std::string>();
    } else {
      *error = std::string("snapshot setting ") + key +
               " must be a string or null";
      return false;
    }
  }
  for (const char* prop : kAllAndroidProperties) {
    if (!parsed["properties"].contains(prop)) {
      continue;
    }
    const auto& value = parsed["properties"][prop];
    if (value.is_null()) {
      result.properties[prop] = "";
    } else if (value.is_string()) {
      result.properties[prop] = value.get<std::string>();
    } else {
      *error = std::string("snapshot property ") + prop +
               " must be a string or null";
      return false;
    }
  }
  *snapshot = result;
  return true;
}

bool parse_u32(const std::string& text, uint32_t* out) {
  if (text.empty()) {
    return false;
  }
  uint64_t value = 0;
  for (char ch : text) {
    if (ch < '0' || ch > '9') {
      return false;
    }
    value = value * 10u + static_cast<uint64_t>(ch - '0');
    if (value > 0xFFFFFFFFull) {
      return false;
    }
  }
  *out = static_cast<uint32_t>(value);
  return true;
}

bool parse_double(const std::string& text, double* out) {
  if (text.empty()) {
    return false;
  }
  char* end = nullptr;
  const double value = std::strtod(text.c_str(), &end);
  if (end == text.c_str() || *end != '\0' || !std::isfinite(value) || value <= 0.0) {
    return false;
  }
  *out = value;
  return true;
}

bool parse_int(const std::string& text, int* out) {
  if (text.empty()) {
    return false;
  }
  char* end = nullptr;
  errno = 0;
  const long value = std::strtol(text.c_str(), &end, 10);
  if (end == text.c_str() || *end != '\0' || errno != 0 ||
      value < -2147483648L || value > 2147483647L) {
    return false;
  }
  *out = static_cast<int>(value);
  return true;
}

int probe_command(int argc, char** argv) {
  std::string serial;
  std::string adb = "adb";
  for (int i = 2; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--serial" && i + 1 < argc) {
      serial = argv[++i];
    } else if (arg == "--adb" && i + 1 < argc) {
      adb = argv[++i];
    } else {
      std::cerr << "gpu_android: unknown argument: " << arg << "\n" << kUsage;
      return 2;
    }
  }
  perfcattle::AndroidAdbController controller(adb);
  const perfcattle::AndroidProbeResult probe = controller.Probe(serial);
  nlohmann::json out = {
      {"ok", probe.ok},
      {"serial", probe.serial},
      {"sdk_version", probe.sdk_version},
      {"android_version", probe.android_version},
      {"abi", probe.abi},
      {"model", probe.model},
      {"vulkan_supported", probe.vulkan_supported},
      {"vulkan_device", probe.vulkan_device},
      {"vendor_id", probe.vendor_id},
      {"device_id", probe.device_id},
      {"error", probe.error},
  };
  std::cout << out.dump(2) << "\n";
  return probe.ok ? 0 : 1;
}

int cleanup_command(int argc, char** argv) {
  std::string serial;
  std::string adb = "adb";
  std::string package;
  std::string snapshot_path;
  std::string remote_dir;
  std::string api;
  for (int i = 2; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--serial" && i + 1 < argc) {
      serial = argv[++i];
    } else if (arg == "--adb" && i + 1 < argc) {
      adb = argv[++i];
    } else if (arg == "--package" && i + 1 < argc) {
      package = argv[++i];
    } else if (arg == "--snapshot" && i + 1 < argc) {
      snapshot_path = argv[++i];
    } else if (arg == "--api" && i + 1 < argc) {
      api = argv[++i];
    } else if (arg == "--remote-dir" && i + 1 < argc) {
      remote_dir = argv[++i];
    } else {
      std::cerr << "gpu_android: unknown argument: " << arg << "\n" << kUsage;
      return 2;
    }
  }
  if (!perfcattle::IsValidAndroidPackage(package)) {
    std::cerr << "gpu_android: --package is required and must be a valid package name\n"
              << kUsage;
    return 2;
  }
  perfcattle::AndroidDeviceSnapshot snapshot;
  const perfcattle::AndroidDeviceSnapshot* snapshot_ptr = nullptr;
  if (!snapshot_path.empty()) {
    std::string parse_error;
    if (!load_snapshot_file(snapshot_path, &snapshot, &parse_error)) {
      std::cerr << "gpu_android: " << parse_error << "\n";
      return 2;
    }
    snapshot_ptr = &snapshot;
  }
  if (api.empty()) {
    api = snapshot_ptr != nullptr
              ? perfcattle::InferAndroidApiFromSnapshot(
                    *snapshot_ptr, perfcattle::kAndroidApiVulkan)
              : std::string(perfcattle::kAndroidApiVulkan);
  }
  if (!perfcattle::IsSupportedAndroidGpuApi(api)) {
    std::cerr << "gpu_android: unsupported Android GPU API: " << api
              << " (supported: vulkan, gles)\n";
    return 2;
  }
  perfcattle::AndroidAdbController controller(adb);
  const perfcattle::AndroidCleanupResult cleanup =
      controller.Cleanup(serial, package, snapshot_ptr, remote_dir, api);
  nlohmann::json out = {
      {"ok", cleanup.ok},
      {"executed", cleanup.executed},
      {"serial", cleanup.serial},
      {"package", cleanup.package},
      {"api", api},
      {"snapshot", perfcattle::AndroidSnapshotToJson(cleanup.snapshot, api)},
      {"errors", cleanup.errors},
      {"verified_settings", cleanup.verified_settings},
      {"verified_properties", cleanup.verified_properties},
  };
  std::cout << out.dump(2) << "\n";
  return cleanup.ok ? 0 : 1;
}

int capture_command(int argc, char** argv) {
  perfcattle::AndroidCaptureOptions options;
  std::string adb = "adb";
  for (int i = 2; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--serial" && i + 1 < argc) {
      options.serial = argv[++i];
    } else if (arg == "--adb" && i + 1 < argc) {
      adb = argv[++i];
    } else if (arg == "--package" && i + 1 < argc) {
      options.package = argv[++i];
    } else if (arg == "--layer-apk" && i + 1 < argc) {
      options.layer_apk = argv[++i];
    } else if (arg == "--app-apk" && i + 1 < argc) {
      options.app_apk = argv[++i];
    } else if (arg == "--output" && i + 1 < argc) {
      options.output_dir = argv[++i];
    } else if (arg == "--activity" && i + 1 < argc) {
      options.activity = argv[++i];
    } else if (arg == "--api" && i + 1 < argc) {
      options.api = argv[++i];
    } else if (arg == "--remote-dir" && i + 1 < argc) {
      options.remote_dir = argv[++i];
    } else if (arg == "--frames" && i + 1 < argc) {
      uint32_t frames = 0;
      if (!parse_u32(argv[++i], &frames) || frames == 0 ||
          frames > perfcattle::kAndroidMaxFrames) {
        std::cerr << "gpu_android: --frames must be between 1 and "
                  << perfcattle::kAndroidMaxFrames << "\n";
        return 2;
      }
      options.frames = frames;
    } else if (arg == "--timeout-seconds" && i + 1 < argc) {
      if (!parse_double(argv[++i], &options.timeout_seconds)) {
        std::cerr << "gpu_android: --timeout-seconds must be a positive number\n";
        return 2;
      }
    } else if (arg == "--wait-trigger") {
      options.wait_trigger = true;
    } else if (arg == "--trigger-delay-ms" && i + 1 < argc) {
      if (!parse_int(argv[++i], &options.trigger_delay_ms)) {
        std::cerr << "gpu_android: --trigger-delay-ms must be an integer\n";
        return 2;
      }
    } else {
      std::cerr << "gpu_android: unknown argument: " << arg << "\n" << kUsage;
      return 2;
    }
  }
  if (options.package.empty() || options.layer_apk.empty() ||
      options.output_dir.empty()) {
    std::cerr << "gpu_android: --package, --layer-apk and --output are required\n"
              << kUsage;
    return 2;
  }
  if (options.api.empty()) {
    options.api = perfcattle::kAndroidApiVulkan;
  }
  if (!perfcattle::IsSupportedAndroidGpuApi(options.api)) {
    std::cerr << "gpu_android: unsupported Android GPU API: " << options.api
              << " (supported: vulkan, gles)\n";
    return 2;
  }
  perfcattle::AndroidAdbController controller(adb);
  const perfcattle::AndroidCaptureResult capture = controller.Capture(options);
  nlohmann::json out = {
      {"ok", capture.ok},
      {"complete", capture.complete},
      {"api", capture.api},
      {"error", capture.error},
      {"serial", capture.serial},
      {"package", capture.package},
      {"output_dir", capture.output_dir},
      {"capture_dir", capture.capture_dir},
      {"json_path", capture.json_path},
      {"wait_trigger", capture.wait_trigger},
      {"triggered", capture.triggered},
      {"event_count", capture.event_count},
      {"resource_count", capture.resource_count},
      {"warning_count", capture.warning_count},
      {"draw_calls", capture.draw_calls},
      {"dispatches", capture.dispatches},
      {"frame_duration_ns", capture.frame_duration_ns},
      {"events_by_kind", capture.events_by_kind},
      {"resources_by_kind", capture.resources_by_kind},
      {"warnings", capture.warnings},
      {"snapshot", perfcattle::AndroidSnapshotToJson(capture.snapshot,
                                                     options.api)},
      {"snapshot_file", capture.snapshot_file},
      {"cleanup",
       {
           {"ok", capture.cleanup.ok},
           {"executed", capture.cleanup.executed},
           {"snapshot", perfcattle::AndroidSnapshotToJson(
                            capture.cleanup.snapshot, options.api)},
           {"errors", capture.cleanup.errors},
           {"verified_settings", capture.cleanup.verified_settings},
           {"verified_properties", capture.cleanup.verified_properties},
       }},
  };
  std::cout << out.dump(2) << "\n";
  return capture.ok ? 0 : 1;
}

int trigger_or_cancel_command(int argc, char** argv, bool trigger) {
  std::string serial;
  std::string adb = "adb";
  for (int i = 2; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--serial" && i + 1 < argc) {
      serial = argv[++i];
    } else if (arg == "--adb" && i + 1 < argc) {
      adb = argv[++i];
    } else {
      std::cerr << "gpu_android: unknown argument: " << arg << "\n" << kUsage;
      return 2;
    }
  }
  perfcattle::AndroidAdbController controller(adb);
  const perfcattle::AndroidPropertyActionResult action_result =
      trigger ? controller.Trigger(serial) : controller.Cancel(serial);
  nlohmann::json out = {
      {"ok", action_result.ok},
      {"action", action_result.action},
      {"serial", action_result.serial},
      {"property", action_result.property},
      {"value", action_result.value},
      {"error", action_result.error},
  };
  std::cout << out.dump(2) << "\n";
  return action_result.ok ? 0 : 1;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc == 2 && std::string(argv[1]) == "--version") {
    std::cout << PC_GPU_SCHEMA_VERSION << "\n";
    return 0;
  }
  if (argc < 2) {
    std::cerr << kUsage;
    return 2;
  }
  const std::string command = argv[1];
  if (command == "probe") {
    return probe_command(argc, argv);
  }
  if (command == "capture") {
    return capture_command(argc, argv);
  }
  if (command == "trigger") {
    return trigger_or_cancel_command(argc, argv, true);
  }
  if (command == "cancel") {
    return trigger_or_cancel_command(argc, argv, false);
  }
  if (command == "cleanup") {
    return cleanup_command(argc, argv);
  }
  std::cerr << "gpu_android: unknown command: " << command << "\n" << kUsage;
  return 2;
}
