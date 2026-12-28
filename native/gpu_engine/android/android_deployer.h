#ifndef PERFCATTLE_GPU_ANDROID_ANDROID_DEPLOYER_H
#define PERFCATTLE_GPU_ANDROID_ANDROID_DEPLOYER_H

#include "android_control.h"

#include <cstdint>
#include <functional>
#include <map>
#include <string>
#include <vector>

namespace perfcattle {

struct AndroidCommandResult {
  bool launched = false;
  bool timed_out = false;
  int exit_code = -1;
  std::string stdout_data; /* raw bytes; may contain binary data */
  std::string stderr_data;
};

using AndroidCommandRunner =
    std::function<AndroidCommandResult(const std::vector<std::string>& args,
                                       int timeout_ms)>;

/* Default runner: spawns the process without a host shell, captures stdout /
 * stderr raw bytes, and terminates/reaps on timeout. Returns launched=false
 * with a diagnostic in stderr_data if process creation fails. */
AndroidCommandResult RunAndroidProcess(const std::vector<std::string>& args,
                                       int timeout_ms);

struct AndroidProbeResult {
  bool ok = false;
  std::string serial;
  std::string error;
  int sdk_version = 0;
  std::string android_version;
  std::string abi;
  std::string model;
  bool vulkan_supported = false;
  std::string vulkan_device;
  uint32_t vendor_id = 0;
  uint32_t device_id = 0;
};

struct AndroidCleanupResult {
  bool ok = false;
  bool executed = false;
  std::string serial;
  std::string package;
  AndroidDeviceSnapshot snapshot;
  std::vector<std::string> errors;
  std::map<std::string, std::string> verified_settings;
  std::map<std::string, std::string> verified_properties;
};

struct AndroidCaptureOptions {
  std::string serial;
  std::string package;
  std::string layer_apk;
  std::string app_apk;
  std::string output_dir;
  std::string api = kAndroidApiVulkan;
  uint32_t frames = 1;
  double timeout_seconds = 10.0;
  std::string activity = kAndroidDefaultActivity;
  std::string remote_dir;
  int poll_interval_ms = 200;
  int command_timeout_ms = 30000;
  int install_timeout_ms = 60000;
  /* When true, launch with debug.perfcattle.wait_trigger=1 and set
   * debug.perfcattle.trigger after trigger_delay_ms (>= 0); a negative delay
   * leaves triggering to a manual `gpu_android trigger` call. */
  bool wait_trigger = false;
  int trigger_delay_ms = 0;
};

struct AndroidCaptureResult {
  bool ok = false;
  bool complete = false;
  std::string api;
  std::string error;
  std::string serial;
  std::string package;
  std::string output_dir;
  std::string capture_dir;
  std::string json_path;
  bool wait_trigger = false;
  bool triggered = false;
  size_t event_count = 0;
  size_t resource_count = 0;
  size_t warning_count = 0;
  uint64_t draw_calls = 0;
  uint64_t dispatches = 0;
  uint64_t frame_duration_ns = 0;
  std::map<std::string, uint64_t> events_by_kind;
  std::map<std::string, uint64_t> resources_by_kind;
  std::vector<std::string> warnings;
  AndroidDeviceSnapshot snapshot;
  /* Deterministic pre-mutation snapshot backup at
   * <output_dir>/device-state-snapshot.json; retained on every exit path. */
  std::string snapshot_file;
  AndroidCleanupResult cleanup;
};

/* Result of a remote trigger/cancel control-property write. */
struct AndroidPropertyActionResult {
  bool ok = false;
  std::string action; /* "trigger" or "cancel" */
  std::string serial;
  std::string property;
  std::string value = "1";
  std::string error;
};

class AndroidAdbController {
 public:
  explicit AndroidAdbController(std::string adb = "adb",
                                AndroidCommandRunner runner = nullptr);

  const std::string& adb() const { return adb_; }

  std::vector<AndroidDevice> ListDevices(std::string* error = nullptr);
  AndroidDeviceSelection SelectDevice(const std::string& requested_serial = "");
  AndroidProbeResult Probe(const std::string& serial = "");
  /* When `snapshot` is non-null, restores the exact prior values captured
   * before the capture; when null, clears the API's GPU debug settings and
   * PerfCattle properties (including wait_trigger/trigger/cancel) as an
   * explicit destructive cleanup. */
  AndroidCleanupResult Cleanup(const std::string& serial,
                               const std::string& package,
                               const AndroidDeviceSnapshot* snapshot = nullptr,
                               const std::string& remote_dir = "",
                               const std::string& api = "");
  bool InstallApk(const std::string& serial, const std::string& apk_path,
                  std::string* error, int timeout_ms = 60000,
                  const std::string& replace_package = "");
  AndroidCaptureResult Capture(const AndroidCaptureOptions& options);
  /* Sets debug.perfcattle.trigger=1 / debug.perfcattle.cancel=1 on the selected
   * device (validates serial/device like the other operations). */
  AndroidPropertyActionResult Trigger(const std::string& serial = "");
  AndroidPropertyActionResult Cancel(const std::string& serial = "");

  AndroidCommandResult Run(const std::vector<std::string>& args,
                           int timeout_ms);

 private:
  std::string adb_;
  AndroidCommandRunner runner_;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_ANDROID_ANDROID_DEPLOYER_H
