#ifndef PERFCATTLE_GPU_ANDROID_ANDROID_CONTROL_H
#define PERFCATTLE_GPU_ANDROID_ANDROID_CONTROL_H

#include <cstdint>
#include <string>
#include <vector>

namespace perfcattle {

inline constexpr const char* kAndroidLayerName = "VK_LAYER_perfcattle_capture";
inline constexpr const char* kAndroidLayerPackage = "com.perfcattle.gpulayer";
inline constexpr const char* kAndroidDefaultActivity =
    "android.app.NativeActivity";
inline constexpr const char* kAndroidCaptureDirSuffix = "files/perfcattle";

/* Android GPU debug settings applied while capturing. */
inline constexpr const char* kAndroidGpuDebugSettings[] = {
    "enable_gpu_debug_layers",
    "gpu_debug_app",
    "gpu_debug_layers",
    "gpu_debug_layer_app",
};

/* PerfCattle layer control properties. */
inline constexpr const char* kAndroidCaptureProperties[] = {
    "debug.perfcattle.capture_dir",
    "debug.perfcattle.frames",
};

struct AndroidDevice {
  std::string serial;
  std::string state;
};

struct AndroidDeviceSelection {
  bool ok = false;
  std::string serial;
  std::string error;
};

struct VulkanProbeInfo {
  bool supported = false;
  std::string device_name;
  uint32_t vendor_id = 0;
  uint32_t device_id = 0;
};

/* Pure plan helpers (unit-tested on the host). */
std::string AndroidCaptureDirectory(const std::string& package);
bool IsValidAndroidPackage(const std::string& package);
std::string AndroidTrim(const std::string& text);

std::vector<std::string> AdbBase(const std::string& adb,
                                 const std::string& serial);
std::vector<std::string> BuildDevicesCommand(const std::string& adb);
std::vector<std::string> BuildShellCommand(const std::string& adb,
                                           const std::string& serial,
                                           const std::string& shell_command);
std::vector<std::string> BuildExecOutCommand(const std::string& adb,
                                             const std::string& serial,
                                             const std::string& remote_command);
std::vector<std::string> BuildInstallCommand(const std::string& adb,
                                             const std::string& serial,
                                             const std::string& apk_path);
std::vector<std::string> BuildVulkanProbeCommand(const std::string& adb,
                                                 const std::string& serial);
std::vector<std::string> BuildPropCommand(const std::string& adb,
                                          const std::string& serial,
                                          const std::string& prop);

std::vector<AndroidDevice> ParseAdbDevices(const std::string& output);
AndroidDeviceSelection SelectAndroidDevice(
    const std::vector<AndroidDevice>& devices,
    const std::string& requested_serial);
VulkanProbeInfo ParseVulkanProbe(const std::string& vkjson_text);

struct AndroidCapturePlanOptions {
  std::string adb = "adb";
  std::string serial;
  std::string package;
  std::string layer_apk;
  std::string app_apk;
  std::string remote_dir; /* empty -> /data/user/0/<package>/files/perfcattle */
  std::string layer_name = kAndroidLayerName;
  std::string layer_package = kAndroidLayerPackage;
  std::string activity = kAndroidDefaultActivity;
  uint32_t frames = 1;
};

struct AndroidCapturePlan {
  std::string serial;
  std::string package;
  std::string remote_dir;
  std::vector<std::string> install_layer;
  std::vector<std::string> install_app;
  std::vector<std::string> mkdir_capture_dir;
  std::vector<std::string> clear_capture_files;
  std::vector<std::vector<std::string>> set_settings;
  std::vector<std::vector<std::string>> set_properties;
  std::vector<std::string> force_stop;
  std::vector<std::string> start_activity;
  std::vector<std::string> poll_sidecar;
  std::vector<std::string> pull_binary;
  std::vector<std::string> pull_sidecar;
  std::vector<std::string> cleanup_settings;
  std::vector<std::string> cleanup_properties;
  std::vector<std::vector<std::string>> cleanup_commands;
  std::vector<std::vector<std::string>> verify_commands;
};

AndroidCapturePlan BuildAndroidCapturePlan(
    const AndroidCapturePlanOptions& options);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_ANDROID_ANDROID_CONTROL_H
