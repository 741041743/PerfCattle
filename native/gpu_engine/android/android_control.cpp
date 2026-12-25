#include "android_control.h"

#include <nlohmann/json.hpp>

#include <cctype>
#include <exception>
#include <iterator>
#include <set>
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

bool AndroidSettingIsUnset(const std::string& value) {
  const std::string trimmed = AndroidTrim(value);
  return trimmed.empty() || trimmed == "null";
}

bool AndroidPropertyIsUnset(const std::string& value) {
  const std::string trimmed = AndroidTrim(value);
  return trimmed.empty() || trimmed == "null";
}

bool IsSupportedAndroidGpuApi(const std::string& api) {
  return api == kAndroidApiVulkan || api == kAndroidApiGles;
}

const std::vector<std::string>& AndroidApiSettings(const std::string& api) {
  static const std::vector<std::string> vulkan_settings(
      std::begin(kAndroidGpuDebugSettings), std::end(kAndroidGpuDebugSettings));
  static const std::vector<std::string> gles_settings(
      std::begin(kAndroidGlesDebugSettings),
      std::end(kAndroidGlesDebugSettings));
  return api == kAndroidApiGles ? gles_settings : vulkan_settings;
}

const std::vector<std::string>& AndroidApiProperties(const std::string& api) {
  static const std::vector<std::string> vulkan_props(
      std::begin(kAndroidCaptureProperties), std::end(kAndroidCaptureProperties));
  static const std::vector<std::string> gles_props(
      std::begin(kAndroidGlesCaptureProperties),
      std::end(kAndroidGlesCaptureProperties));
  return api == kAndroidApiGles ? gles_props : vulkan_props;
}

std::string InferAndroidApiFromSnapshot(const AndroidDeviceSnapshot& snapshot,
                                        const std::string& fallback) {
  const bool has_gles =
      snapshot.settings.count("gpu_debug_layers_gles") != 0 ||
      snapshot.properties.count("debug.gles.layers") != 0;
  const bool has_vulkan = snapshot.settings.count("gpu_debug_layers") != 0;
  if (has_gles && !has_vulkan) {
    return kAndroidApiGles;
  }
  if (has_vulkan && !has_gles) {
    return kAndroidApiVulkan;
  }
  return fallback;
}

std::string AndroidShellQuote(const std::string& value) {
  if (value.empty()) {
    return "''";
  }
  bool safe = true;
  for (char ch : value) {
    const bool allowed =
        std::isalnum(static_cast<unsigned char>(ch)) != 0 || ch == '_' ||
        ch == '.' || ch == '/' || ch == ':' || ch == '@' || ch == '%' ||
        ch == '+' || ch == '=' || ch == ',' || ch == '-';
    if (!allowed) {
      safe = false;
      break;
    }
  }
  if (safe) {
    return value;
  }
  std::string quoted = "'";
  for (char ch : value) {
    if (ch == '\'') {
      quoted += "'\\''";
    } else {
      quoted.push_back(ch);
    }
  }
  quoted.push_back('\'');
  return quoted;
}

std::string AndroidRunAsCapturePath(const std::string& package,
                                    const std::string& remote_dir) {
  const std::string prefix = "/data/user/0/" + package + "/";
  if (remote_dir.size() > prefix.size() &&
      remote_dir.compare(0, prefix.size(), prefix) == 0) {
    return remote_dir.substr(prefix.size());
  }
  return remote_dir;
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

std::vector<std::string> BuildSetAndroidPropertyCommand(
    const std::string& adb, const std::string& serial,
    const std::string& property, const std::string& value) {
  return BuildShellCommand(
      adb, serial, "setprop " + property + " " + AndroidShellQuote(value));
}

std::vector<std::string> BuildTriggerAndroidCaptureCommand(
    const std::string& adb, const std::string& serial) {
  return BuildSetAndroidPropertyCommand(adb, serial, kAndroidTriggerProperty,
                                        "1");
}

std::vector<std::string> BuildCancelAndroidCaptureCommand(
    const std::string& adb, const std::string& serial) {
  return BuildSetAndroidPropertyCommand(adb, serial, kAndroidCancelProperty,
                                        "1");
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
  const std::string api =
      options.api.empty() ? std::string(kAndroidApiVulkan) : options.api;
  plan.serial = options.serial;
  plan.package = options.package;
  plan.api = api;
  if (!IsSupportedAndroidGpuApi(api)) {
    // Reject unknown APIs explicitly instead of coercing them to Vulkan.
    return plan;
  }
  plan.remote_dir = options.remote_dir.empty()
                        ? AndroidCaptureDirectory(options.package)
                        : options.remote_dir;
  const std::string adb = options.adb.empty() ? "adb" : options.adb;
  const std::string serial = options.serial;
  const std::string pkg = options.package;
  const std::string remote = plan.remote_dir;
  const bool gles = plan.api == kAndroidApiGles;

  if (!options.layer_apk.empty()) {
    plan.install_layer = BuildInstallCommand(adb, serial, options.layer_apk);
  }
  if (!options.app_apk.empty()) {
    plan.install_app = BuildInstallCommand(adb, serial, options.app_apk);
  }
  const std::string run_as_dir = AndroidRunAsCapturePath(pkg, remote);
  const std::string quoted_run_as_dir = AndroidShellQuote(run_as_dir);
  plan.mkdir_capture_dir = BuildShellCommand(
      adb, serial, "run-as " + pkg + " mkdir -p " + quoted_run_as_dir);
  plan.clear_capture_files = BuildShellCommand(
      adb, serial,
      "run-as " + pkg + " rm -f " +
          AndroidShellQuote(run_as_dir + "/capture.pccap") + " " +
          AndroidShellQuote(run_as_dir + "/capture.json"));

  const std::string default_layer_name =
      gles ? kAndroidGlesLayerName : kAndroidLayerName;
  const std::string default_layer_package =
      gles ? kAndroidGlesLayerPackage : kAndroidLayerPackage;
  const std::string layer_name =
      options.layer_name.empty() ? default_layer_name : options.layer_name;
  const std::string layer_package =
      options.layer_package.empty() ? default_layer_package
                                    : options.layer_package;
  if (gles) {
    plan.set_settings = {
        BuildShellCommand(adb, serial,
                          "settings put global enable_gpu_debug_layers 1"),
        BuildShellCommand(adb, serial,
                          "settings put global gpu_debug_app " +
                              AndroidShellQuote(pkg)),
        BuildShellCommand(adb, serial,
                          "settings put global gpu_debug_layer_app " +
                              AndroidShellQuote(layer_package)),
        BuildShellCommand(adb, serial,
                          "settings put global gpu_debug_layers_gles " +
                              AndroidShellQuote(layer_name)),
    };
    plan.set_properties = {
        BuildShellCommand(adb, serial,
                          "setprop debug.gles.layers " +
                              AndroidShellQuote(layer_name)),
        BuildShellCommand(adb, serial,
                          "setprop debug.perfcattle.capture_dir " +
                              AndroidShellQuote(remote)),
        BuildShellCommand(adb, serial,
                          "setprop debug.perfcattle.frames " +
                              std::to_string(options.frames)),
        BuildSetAndroidPropertyCommand(
            adb, serial, kAndroidWaitTriggerProperty,
            options.wait_trigger ? "1" : "0"),
        BuildSetAndroidPropertyCommand(adb, serial, kAndroidTriggerProperty, ""),
        BuildSetAndroidPropertyCommand(adb, serial, kAndroidCancelProperty, ""),
    };
  } else {
    plan.set_settings = {
        BuildShellCommand(adb, serial,
                          "settings put global enable_gpu_debug_layers 1"),
        BuildShellCommand(adb, serial,
                          "settings put global gpu_debug_app " +
                              AndroidShellQuote(pkg)),
        BuildShellCommand(adb, serial,
                          "settings put global gpu_debug_layers " +
                              AndroidShellQuote(layer_name)),
        BuildShellCommand(adb, serial,
                          "settings put global gpu_debug_layer_app " +
                              AndroidShellQuote(layer_package)),
    };
    plan.set_properties = {
        BuildShellCommand(adb, serial,
                          "setprop debug.perfcattle.capture_dir " +
                              AndroidShellQuote(remote)),
        BuildShellCommand(adb, serial,
                          "setprop debug.perfcattle.frames " +
                              std::to_string(options.frames)),
        BuildSetAndroidPropertyCommand(
            adb, serial, kAndroidWaitTriggerProperty,
            options.wait_trigger ? "1" : "0"),
        BuildSetAndroidPropertyCommand(adb, serial, kAndroidTriggerProperty, ""),
        BuildSetAndroidPropertyCommand(adb, serial, kAndroidCancelProperty, ""),
    };
  }
  plan.force_stop =
      BuildShellCommand(adb, serial, "am force-stop " + AndroidShellQuote(pkg));
  const std::string activity = options.activity.empty()
                                   ? kAndroidDefaultActivity
                                   : options.activity;
  plan.start_activity = BuildShellCommand(
      adb, serial,
      "am start -n " + AndroidShellQuote(pkg) + "/" +
          AndroidShellQuote(activity));
  plan.trigger_capture = BuildTriggerAndroidCaptureCommand(adb, serial);
  plan.cancel_capture = BuildCancelAndroidCaptureCommand(adb, serial);
  const std::string remote_sidecar =
      AndroidShellQuote(remote + "/capture.json");
  const std::string remote_binary =
      AndroidShellQuote(remote + "/capture.pccap");
  plan.poll_sidecar =
      BuildShellCommand(adb, serial,
                        "run-as " + pkg + " cat " + remote_sidecar);
  plan.pull_binary =
      BuildExecOutCommand(adb, serial,
                          "run-as " + pkg + " cat " + remote_binary);
  plan.pull_sidecar =
      BuildExecOutCommand(adb, serial,
                          "run-as " + pkg + " cat " + remote_sidecar);

  for (const std::string& setting : AndroidApiSettings(plan.api)) {
    plan.snapshot_settings.push_back(setting);
    plan.snapshot_commands.push_back(BuildShellCommand(
        adb, serial, "settings get global " + setting));
    plan.verify_commands.push_back(BuildShellCommand(
        adb, serial, "settings get global " + setting));
  }
  for (const std::string& prop : AndroidApiProperties(plan.api)) {
    plan.snapshot_properties.push_back(prop);
    plan.snapshot_commands.push_back(
        BuildShellCommand(adb, serial, "getprop " + prop));
    plan.verify_commands.push_back(
        BuildShellCommand(adb, serial, "getprop " + prop));
  }
  return plan;
}

nlohmann::json AndroidSnapshotToJson(const AndroidDeviceSnapshot& snapshot,
                                     const std::string& api) {
  if (!snapshot.captured && snapshot.settings.empty() &&
      snapshot.properties.empty()) {
    return nullptr;
  }
  nlohmann::json out = {
      {"settings", nlohmann::json::object()},
      {"properties", nlohmann::json::object()},
  };
  std::set<std::string> written_settings;
  std::set<std::string> written_properties;
  auto emit_setting = [&](const std::string& key, const std::string& value) {
    if (AndroidSettingIsUnset(value)) {
      out["settings"][key] = nullptr;
    } else {
      out["settings"][key] = AndroidTrim(value);
    }
    written_settings.insert(key);
  };
  auto emit_property = [&](const std::string& key, const std::string& value) {
    if (AndroidPropertyIsUnset(value)) {
      out["properties"][key] = nullptr;
    } else {
      out["properties"][key] = AndroidTrim(value);
    }
    written_properties.insert(key);
  };
  if (IsSupportedAndroidGpuApi(api)) {
    // Emit the full key set for the selected API with null for entries that
    // were absent/unset, so the JSON shape is stable for consumers.
    for (const std::string& key : AndroidApiSettings(api)) {
      const auto it = snapshot.settings.find(key);
      emit_setting(key, it == snapshot.settings.end() ? std::string()
                                                       : it->second);
    }
    for (const std::string& key : AndroidApiProperties(api)) {
      const auto it = snapshot.properties.find(key);
      emit_property(key, it == snapshot.properties.end() ? std::string()
                                                          : it->second);
    }
  }
  // Preserve any additional keys present in the snapshot (for example a
  // snapshot file captured for another API).
  for (const auto& entry : snapshot.settings) {
    if (written_settings.count(entry.first) == 0) {
      emit_setting(entry.first, entry.second);
    }
  }
  for (const auto& entry : snapshot.properties) {
    if (written_properties.count(entry.first) == 0) {
      emit_property(entry.first, entry.second);
    }
  }
  return out;
}

std::vector<std::vector<std::string>> BuildAndroidRestoreCommands(
    const std::string& adb, const std::string& serial,
    const std::string& package, const AndroidDeviceSnapshot& snapshot,
    const std::string& api) {
  std::vector<std::vector<std::string>> commands;
  for (const std::string& setting : AndroidApiSettings(api)) {
    const auto it = snapshot.settings.find(setting);
    const std::string value =
        it == snapshot.settings.end() ? std::string() : AndroidTrim(it->second);
    if (AndroidSettingIsUnset(value)) {
      commands.push_back(BuildShellCommand(
          adb, serial, "settings delete global " + setting));
    } else {
      commands.push_back(BuildShellCommand(
          adb, serial, "settings put global " + setting + " " +
                           AndroidShellQuote(value)));
    }
  }
  for (const std::string& prop : AndroidApiProperties(api)) {
    const auto it = snapshot.properties.find(prop);
    const std::string value =
        it == snapshot.properties.end() ? std::string() : AndroidTrim(it->second);
    if (AndroidPropertyIsUnset(value)) {
      commands.push_back(BuildShellCommand(
          adb, serial, "setprop " + prop + " ''"));
    } else {
      commands.push_back(BuildShellCommand(
          adb, serial, "setprop " + prop + " " +
                           AndroidShellQuote(value)));
    }
  }
  if (!package.empty()) {
    commands.push_back(BuildShellCommand(
        adb, serial, "am force-stop " + AndroidShellQuote(package)));
  }
  return commands;
}

}  // namespace perfcattle
