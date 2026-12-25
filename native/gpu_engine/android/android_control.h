#ifndef PERFCATTLE_GPU_ANDROID_ANDROID_CONTROL_H
#define PERFCATTLE_GPU_ANDROID_ANDROID_CONTROL_H

#include <nlohmann/json.hpp>

#include <cstdint>
#include <map>
#include <string>
#include <vector>

namespace perfcattle {

inline constexpr const char* kAndroidLayerName = "VK_LAYER_perfcattle_capture";
inline constexpr const char* kAndroidLayerPackage = "com.perfcattle.gpulayer";
inline constexpr const char* kAndroidGlesLayerName =
    "libGLESLayer_perfcattle_capture.so";
inline constexpr const char* kAndroidGlesLayerPackage =
    "com.perfcattle.gleslayer";
inline constexpr const char* kAndroidDefaultActivity =
    "android.app.NativeActivity";
inline constexpr const char* kAndroidCaptureDirSuffix = "files/perfcattle";
inline constexpr const char* kAndroidApiVulkan = "vulkan";
inline constexpr const char* kAndroidApiGles = "gles";
/* Maximum frames accepted by the layer/controllers (mirrors the layer clamp). */
inline constexpr uint32_t kAndroidMaxFrames = 1000u;

/* Remote trigger/cancel control properties (shared by Vulkan and GLES). */
inline constexpr const char* kAndroidWaitTriggerProperty =
    "debug.perfcattle.wait_trigger";
inline constexpr const char* kAndroidTriggerProperty =
    "debug.perfcattle.trigger";
inline constexpr const char* kAndroidCancelProperty =
    "debug.perfcattle.cancel";
/* Deterministic warning written into capture.json when a capture is cancelled
 * while active. */
inline constexpr const char* kAndroidCaptureCancelledWarning =
    "capture cancelled by user";

/* Android GPU debug settings applied while capturing a Vulkan frame. */
inline constexpr const char* kAndroidGpuDebugSettings[] = {
    "enable_gpu_debug_layers",
    "gpu_debug_app",
    "gpu_debug_layers",
    "gpu_debug_layer_app",
};

/* PerfCattle layer control properties (Vulkan). */
inline constexpr const char* kAndroidCaptureProperties[] = {
    "debug.perfcattle.capture_dir",
    "debug.perfcattle.frames",
    "debug.perfcattle.wait_trigger",
    "debug.perfcattle.trigger",
    "debug.perfcattle.cancel",
};

/* Android GPU debug settings applied while capturing a GLES frame. GLES
 * captures deliberately do not touch the Vulkan gpu_debug_layers key so both
 * backends stay independent. */
inline constexpr const char* kAndroidGlesDebugSettings[] = {
    "enable_gpu_debug_layers",
    "gpu_debug_app",
    "gpu_debug_layer_app",
    "gpu_debug_layers_gles",
};

/* PerfCattle + Android GLES layer control properties. */
inline constexpr const char* kAndroidGlesCaptureProperties[] = {
    "debug.gles.layers",
    "debug.perfcattle.capture_dir",
    "debug.perfcattle.frames",
    "debug.perfcattle.wait_trigger",
    "debug.perfcattle.trigger",
    "debug.perfcattle.cancel",
};

/* Snapshot of the device state touched by a capture. Values that were unset
 * are stored as returned by the device ("" or "null") and restored by
 * deleting/clearing; previously set values are written back verbatim. */
struct AndroidDeviceSnapshot {
  bool captured = false;
  std::map<std::string, std::string> settings;
  std::map<std::string, std::string> properties;
};

/* Serializes a device snapshot for CLI JSON output. For a supported `api`,
 * every key of that API is emitted with `null` for absent/unset entries
 * (additional keys present in the snapshot are preserved). Returns null when
 * the snapshot is empty and not captured. */
nlohmann::json AndroidSnapshotToJson(const AndroidDeviceSnapshot& snapshot,
                                     const std::string& api);

bool AndroidSettingIsUnset(const std::string& value);
bool AndroidPropertyIsUnset(const std::string& value);
bool IsSupportedAndroidGpuApi(const std::string& api);
const std::vector<std::string>& AndroidApiSettings(const std::string& api);
const std::vector<std::string>& AndroidApiProperties(const std::string& api);
std::string InferAndroidApiFromSnapshot(const AndroidDeviceSnapshot& snapshot,
                                        const std::string& fallback = kAndroidApiVulkan);
/* Returns `value` unchanged when it is a safe literal token, otherwise wraps
 * it in single quotes for /system/bin/sh. */
std::string AndroidShellQuote(const std::string& value);
/* Path for run-as mkdir/rm: relative inside the app data dir when remote_dir
 * is under /data/user/0/<package>/, otherwise the remote path as given. */
std::string AndroidRunAsCapturePath(const std::string& package,
                                    const std::string& remote_dir);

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
/* Remote trigger/cancel commands: `adb -s <serial> shell setprop
 * debug.perfcattle.trigger 1` / `... debug.perfcattle.cancel 1`. */
std::vector<std::string> BuildTriggerAndroidCaptureCommand(
    const std::string& adb, const std::string& serial);
std::vector<std::string> BuildCancelAndroidCaptureCommand(
    const std::string& adb, const std::string& serial);
/* `adb -s <serial> shell setprop <property> <value>` (value quoted for sh). */
std::vector<std::string> BuildSetAndroidPropertyCommand(
    const std::string& adb, const std::string& serial,
    const std::string& property, const std::string& value);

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
  std::string api = kAndroidApiVulkan;
  std::string layer_name;    /* empty -> API default */
  std::string layer_package; /* empty -> API default */
  std::string activity = kAndroidDefaultActivity;
  uint32_t frames = 1;
  /* Wait for debug.perfcattle.trigger before capturing (sets
   * debug.perfcattle.wait_trigger=1 and clears trigger/cancel before launch). */
  bool wait_trigger = false;
};

struct AndroidCapturePlan {
  std::string serial;
  std::string package;
  std::string api;
  std::string remote_dir;
  std::vector<std::string> install_layer;
  std::vector<std::string> install_app;
  std::vector<std::string> mkdir_capture_dir;
  std::vector<std::string> clear_capture_files;
  std::vector<std::vector<std::string>> set_settings;
  std::vector<std::vector<std::string>> set_properties;
  std::vector<std::string> force_stop;
  std::vector<std::string> start_activity;
  /* `setprop debug.perfcattle.trigger 1` / `... cancel 1`. */
  std::vector<std::string> trigger_capture;
  std::vector<std::string> cancel_capture;
  std::vector<std::string> poll_sidecar;
  std::vector<std::string> pull_binary;
  std::vector<std::string> pull_sidecar;
  std::vector<std::string> snapshot_settings;
  std::vector<std::string> snapshot_properties;
  std::vector<std::vector<std::string>> snapshot_commands;
  std::vector<std::vector<std::string>> verify_commands;
};

AndroidCapturePlan BuildAndroidCapturePlan(
    const AndroidCapturePlanOptions& options);

/* Builds restore commands for a captured snapshot: settings/properties that
 * were unset are deleted/cleared, previously set ones are restored, then the
 * target is force-stopped. */
std::vector<std::vector<std::string>> BuildAndroidRestoreCommands(
    const std::string& adb, const std::string& serial,
    const std::string& package, const AndroidDeviceSnapshot& snapshot,
    const std::string& api = kAndroidApiVulkan);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_ANDROID_ANDROID_CONTROL_H
