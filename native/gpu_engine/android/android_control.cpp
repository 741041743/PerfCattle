#include "android_control.h"

#include <nlohmann/json.hpp>

#include <cctype>
#include <exception>
#include <sstream>

namespace perfcattle {
namespace {

std::vector<std::string> AdbWithArgv(const std::string& adb,
                                     const std::string& serial,
                                     const std::vector<std::string>& rest) {
  std::vector<std::string> args = AdbBase(adb, serial);
  args.insert(args.end(), rest.begin(), rest.end());
  return args;
}

bool IsSpace(char ch) {
  return std::isspace(static_cast<unsigned char>(ch)) != 0;
}

std::vector<std::string> SplitWhitespace(const std::string& line) {
  std::vector<std::string> parts;
  std::string current;
  for (char ch : line) {
    if (IsSpace(ch)) {
      if (!current.empty()) {
        parts.push_back(current);
        current.clear();
      }
    } else {
      current.push_back(ch);
    }
  }
  if (!current.empty()) {
    parts.push_back(current);
  }
  return parts;
}

}  // namespace

std::string AndroidTrim(const std::string& text) {
  size_t begin = 0;
  size_t end = text.size();
  while (begin < end && IsSpace(text[begin])) {
    ++begin;
  }
  while (end > begin && IsSpace(text[end - 1])) {
    --end;
  }
  return text.substr(begin, end - begin);
}

std::string AndroidCaptureDirectory(const std::string& package) {
  return "/data/user/0/" + package + "/" + kAndroidCaptureDirSuffix;
}

bool IsValidAndroidPackage(const std::string& package) {
  if (package.empty() || package.size() > 255) {
    return false;
  }
  bool has_dot = false;
  bool segment_start = true;
  for (char ch : package) {
    if (ch == '.') {
      if (segment_start) {
        return false;
      }
      has_dot = true;
      segment_start = true;
      continue;
    }
    if (!(std::isalnum(static_cast<unsigned char>(ch)) != 0 || ch == '_')) {
      return false;
    }
    segment_start = false;
  }
  return has_dot && !segment_start;
}

std::vector<std::string> AdbBase(const std::string& adb,
                                 const std::string& serial) {
  std::vector<std::string> args;
  args.push_back(adb);
  if (!serial.empty()) {
    args.push_back("-s");
    args.push_back(serial);
  }
  return args;
}

std::vector<std::string> BuildDevicesCommand(const std::string& adb) {
  std::vector<std::string> args;
  args.push_back(adb);
  args.push_back("devices");
  return args;
}

std::vector<std::string> BuildShellCommand(const std::string& adb,
                                           const std::string& serial,
                                           const std::string& shell_command) {
  return AdbWithArgv(adb, serial, {"shell", shell_command});
}

std::vector<std::string> BuildExecOutCommand(const std::string& adb,
                                             const std::string& serial,
                                             const std::string& remote_command) {
  return AdbWithArgv(adb, serial, {"exec-out", remote_command});
}

std::vector<std::string> BuildInstallCommand(const std::string& adb,
                                             const std::string& serial,
                                             const std::string& apk_path) {
  return AdbWithArgv(adb, serial, {"install", "-r", "-t", apk_path});
}

std::vector<std::string> BuildVulkanProbeCommand(const std::string& adb,
                                                 const std::string& serial) {
  return BuildShellCommand(adb, serial, "cmd gpu vkjson");
}

std::vector<std::string> BuildPropCommand(const std::string& adb,
                                          const std::string& serial,
                                          const std::string& prop) {
  return BuildShellCommand(adb, serial, "getprop " + prop);
}

std::vector<AndroidDevice> ParseAdbDevices(const std::string& output) {
  std::vector<AndroidDevice> devices;
  std::istringstream stream(output);
  std::string line;
  while (std::getline(stream, line)) {
    const std::string trimmed = AndroidTrim(line);
    if (trimmed.empty()) {
      continue;
    }
    if (trimmed.rfind("List of devices attached", 0) == 0) {
      continue;
    }
    if (trimmed[0] == '*') {
      continue;
    }
    const std::vector<std::string> parts = SplitWhitespace(trimmed);
    if (parts.size() < 2) {
      continue;
    }
    AndroidDevice device;
    device.serial = parts[0];
    device.state = parts[1];
    devices.push_back(device);
  }
  return devices;
}

AndroidDeviceSelection SelectAndroidDevice(
    const std::vector<AndroidDevice>& devices,
    const std::string& requested_serial) {
  AndroidDeviceSelection selection;
  if (!requested_serial.empty()) {
    bool found = false;
    for (const AndroidDevice& device : devices) {
      if (device.serial != requested_serial) {
        continue;
      }
      found = true;
      if (device.state == "device") {
        selection.ok = true;
        selection.serial = requested_serial;
        return selection;
      }
      selection.error = "Android device " + requested_serial +
                        " is not online (adb state is '" + device.state + "')";
      return selection;
    }
    if (!found) {
      selection.error = "Android device " + requested_serial +
                        " is not connected or online";
    }
    return selection;
  }

  std::vector<std::string> online;
  for (const AndroidDevice& device : devices) {
    if (device.state == "device") {
      online.push_back(device.serial);
    }
  }
  if (online.empty()) {
    if (devices.empty()) {
      selection.error = "no Android device connected";
    } else {
      std::string summary;
      for (size_t i = 0; i < devices.size(); ++i) {
        if (!summary.empty()) {
          summary += ", ";
        }
        summary += devices[i].serial + "=" + devices[i].state;
      }
      selection.error =
          "no Android device is online (found: " + summary + ")";
    }
    return selection;
  }
  if (online.size() > 1) {
    std::string summary;
    for (size_t i = 0; i < online.size(); ++i) {
      if (!summary.empty()) {
        summary += ", ";
      }
      summary += online[i];
    }
    selection.error = "multiple Android devices connected (" + summary +
                      "); pass serial explicitly";
    return selection;
  }
  selection.ok = true;
  selection.serial = online[0];
  return selection;
}

VulkanProbeInfo ParseVulkanProbe(const std::string& vkjson_text) {
  VulkanProbeInfo info;
  if (AndroidTrim(vkjson_text).empty()) {
    return info;
  }
  try {
    const nlohmann::json parsed = nlohmann::json::parse(vkjson_text);
    if (!parsed.is_object()) {
      return info;
    }
    const auto devices_it = parsed.find("devices");
    if (devices_it == parsed.end() || !devices_it->is_array() ||
        devices_it->empty()) {
      return info;
    }
    const nlohmann::json& first = (*devices_it)[0];
    if (!first.is_object()) {
      return info;
    }
    info.supported = true;
    info.device_name = "Vulkan device";
    const auto properties_it = first.find("properties");
    if (properties_it != first.end() && properties_it->is_object()) {
      const auto name_it = properties_it->find("deviceName");
      if (name_it != properties_it->end() && name_it->is_string()) {
        info.device_name = name_it->get<std::string>();
      }
      const auto vendor_it = properties_it->find("vendorID");
      if (vendor_it != properties_it->end() && vendor_it->is_number()) {
        info.vendor_id = static_cast<uint32_t>(vendor_it->get<double>());
      }
      const auto device_it = properties_it->find("deviceID");
      if (device_it != properties_it->end() && device_it->is_number()) {
        info.device_id = static_cast<uint32_t>(device_it->get<double>());
      }
    }
    if (info.device_name.empty()) {
      info.device_name = "Vulkan device";
    }
  } catch (const std::exception&) {
    return VulkanProbeInfo{};
  }
  return info;
}

AndroidCapturePlan BuildAndroidCapturePlan(
    const AndroidCapturePlanOptions& options) {
  AndroidCapturePlan plan;
  plan.serial = options.serial;
  plan.package = options.package;
  plan.remote_dir = options.remote_dir.empty()
                        ? AndroidCaptureDirectory(options.package)
                        : options.remote_dir;
  const std::string adb = options.adb.empty() ? "adb" : options.adb;
  const std::string serial = options.serial;
  const std::string pkg = options.package;
  const std::string remote = plan.remote_dir;

  if (!options.layer_apk.empty()) {
    plan.install_layer = BuildInstallCommand(adb, serial, options.layer_apk);
  }
  if (!options.app_apk.empty()) {
    plan.install_app = BuildInstallCommand(adb, serial, options.app_apk);
  }
  plan.mkdir_capture_dir =
      BuildShellCommand(adb, serial, "run-as " + pkg + " mkdir -p " + kAndroidCaptureDirSuffix);
  plan.clear_capture_files = BuildShellCommand(
      adb, serial,
      "run-as " + pkg + " rm -f " + std::string(kAndroidCaptureDirSuffix) +
          "/capture.pccap " + std::string(kAndroidCaptureDirSuffix) +
          "/capture.json");

  const std::string layer_name =
      options.layer_name.empty() ? kAndroidLayerName : options.layer_name;
  const std::string layer_package =
      options.layer_package.empty() ? kAndroidLayerPackage : options.layer_package;
  plan.set_settings = {
      BuildShellCommand(adb, serial,
                        "settings put global enable_gpu_debug_layers 1"),
      BuildShellCommand(adb, serial, "settings put global gpu_debug_app " + pkg),
      BuildShellCommand(adb, serial,
                        "settings put global gpu_debug_layers " + layer_name),
      BuildShellCommand(adb, serial,
                        "settings put global gpu_debug_layer_app " + layer_package),
  };
  plan.set_properties = {
      BuildShellCommand(adb, serial,
                        "setprop debug.perfcattle.capture_dir " + remote),
      BuildShellCommand(adb, serial,
                        "setprop debug.perfcattle.frames " +
                            std::to_string(options.frames)),
  };
  plan.force_stop = BuildShellCommand(adb, serial, "am force-stop " + pkg);
  const std::string activity = options.activity.empty()
                                   ? kAndroidDefaultActivity
                                   : options.activity;
  plan.start_activity = BuildShellCommand(
      adb, serial,
      "am start -n " + pkg + "/" + activity);
  plan.poll_sidecar =
      BuildShellCommand(adb, serial,
                        "run-as " + pkg + " cat " + remote + "/capture.json");
  plan.pull_binary =
      BuildExecOutCommand(adb, serial,
                          "run-as " + pkg + " cat " + remote + "/capture.pccap");
  plan.pull_sidecar =
      BuildExecOutCommand(adb, serial,
                          "run-as " + pkg + " cat " + remote + "/capture.json");

  for (const char* setting : kAndroidGpuDebugSettings) {
    plan.cleanup_settings.push_back(setting);
    plan.cleanup_commands.push_back(BuildShellCommand(
        adb, serial, std::string("settings delete global ") + setting));
  }
  for (const char* prop : kAndroidCaptureProperties) {
    plan.cleanup_properties.push_back(prop);
    plan.cleanup_commands.push_back(BuildShellCommand(
        adb, serial, std::string("setprop ") + prop + " ''"));
  }
  plan.cleanup_commands.push_back(
      BuildShellCommand(adb, serial, "am force-stop " + pkg));

  for (const char* setting : kAndroidGpuDebugSettings) {
    plan.verify_commands.push_back(BuildShellCommand(
        adb, serial, std::string("settings get global ") + setting));
  }
  for (const char* prop : kAndroidCaptureProperties) {
    plan.verify_commands.push_back(
        BuildShellCommand(adb, serial, std::string("getprop ") + prop));
  }
  return plan;
}

}  // namespace perfcattle
