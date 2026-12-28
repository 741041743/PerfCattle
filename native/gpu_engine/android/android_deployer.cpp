#include "android_deployer.h"

#include "capture_reader.h"
#include "capture_schema.h"

#include <nlohmann/json.hpp>

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <thread>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace perfcattle {
namespace {

std::string JoinCommand(const std::vector<std::string>& args) {
  std::string out;
  for (const std::string& arg : args) {
    if (!out.empty()) {
      out.push_back(' ');
    }
    out += arg;
  }
  return out;
}

std::string CommandFailureDetail(const AndroidCommandResult& result) {
  if (!result.launched) {
    const std::string message = AndroidTrim(result.stderr_data);
    return message.empty() ? "process was not launched" : message;
  }
  if (result.timed_out) {
    return "timed out";
  }
  std::string detail = AndroidTrim(result.stderr_data);
  if (detail.empty()) {
    detail = AndroidTrim(result.stdout_data);
  }
  if (detail.empty()) {
    detail = "exit code " + std::to_string(result.exit_code);
  }
  return detail;
}

std::string LayerPackageForApk(const std::string& apk_path,
                               const std::string& api) {
  std::string name = std::filesystem::path(apk_path).filename().string();
  std::transform(name.begin(), name.end(), name.begin(), [](unsigned char ch) {
    return static_cast<char>(std::tolower(ch));
  });
  if (name.find("gles") != std::string::npos) {
    return "com.perfcattle.gleslayer";
  }
  if (name.find("gpulayer") != std::string::npos ||
      name.find("vklayer") != std::string::npos ||
      name.find("vulkan") != std::string::npos) {
    return "com.perfcattle.gpulayer";
  }
  return api == "gles" ? "com.perfcattle.gleslayer"
                       : "com.perfcattle.gpulayer";
}

bool WriteBinaryFile(const std::filesystem::path& path, const std::string& data,
                     std::string* error) {
  std::ofstream out(path, std::ios::binary | std::ios::trunc);
  if (!out.is_open()) {
    *error = "failed to open '" + path.string() + "' for writing";
    return false;
  }
  out.write(data.data(), static_cast<std::streamsize>(data.size()));
  out.flush();
  if (!out.good()) {
    *error = "failed to write '" + path.string() + "'";
    return false;
  }
  return true;
}

bool ReplaceFileAtomic(const std::filesystem::path& source,
                       const std::filesystem::path& target,
                       std::string* error) {
#ifdef _WIN32
  if (!MoveFileExW(source.wstring().c_str(), target.wstring().c_str(),
                   MOVEFILE_REPLACE_EXISTING)) {
    *error = "failed to replace '" + target.string() + "' (win32 error " +
             std::to_string(GetLastError()) + ")";
    return false;
  }
  return true;
#else
  std::error_code rename_ec;
  std::filesystem::rename(source, target, rename_ec);
  if (rename_ec) {
    *error = "failed to replace '" + target.string() + "': " +
             rename_ec.message();
    return false;
  }
  return true;
#endif
}

struct TempDirGuard {
  std::filesystem::path path;
  bool active = false;
  ~TempDirGuard() {
    if (active && !path.empty()) {
      std::error_code remove_ec;
      std::filesystem::remove_all(path, remove_ec);
    }
  }
};

bool WriteDeviceStateSnapshotFile(
    const std::filesystem::path& output_root,
    const AndroidDeviceSnapshot& snapshot, const std::string& api,
    const std::string& serial, const std::string& package,
    std::string* out_path, std::string* error) {
  std::error_code create_ec;
  std::filesystem::create_directories(output_root, create_ec);
  if (create_ec) {
    *error = "failed to create output directory '" + output_root.string() +
             "': " + create_ec.message();
    return false;
  }
  nlohmann::json document = AndroidSnapshotToJson(snapshot, api);
  if (!document.is_object()) {
    document = {{"settings", nlohmann::json::object()},
                {"properties", nlohmann::json::object()}};
  }
  document["format"] = "perfcattle-device-state-snapshot";
  document["format_version"] = 1;
  document["api"] = api;
  document["serial"] = serial;
  document["package"] = package;
  const std::filesystem::path snapshot_path =
      output_root / "device-state-snapshot.json";
  const std::filesystem::path temp_path =
      output_root / ".device-state-snapshot.json.tmp";
  const std::string text = document.dump(2) + "\n";
  if (!WriteBinaryFile(temp_path, text, error)) {
    return false;
  }
  if (!ReplaceFileAtomic(temp_path, snapshot_path, error)) {
    std::error_code remove_ec;
    std::filesystem::remove(temp_path, remove_ec);
    return false;
  }
  *out_path = snapshot_path.string();
  return true;
}

std::string MakeTempDirName() {
  static std::atomic<uint32_t> counter{0};
  const uint32_t index = counter.fetch_add(1);
  const uint64_t stamp = static_cast<uint64_t>(
      std::chrono::steady_clock::now().time_since_epoch().count());
  return ".perfcattle_capture_tmp_" + std::to_string(stamp) + "_" +
         std::to_string(index);
}

std::string JoinErrors(const std::vector<std::string>& errors) {
  std::string out;
  for (const std::string& item : errors) {
    if (!out.empty()) {
      out += "; ";
    }
    out += item;
  }
  return out;
}

/* Builds a quoting-safe Windows command line for UTF-8 arguments. */
#ifdef _WIN32
std::wstring Utf8ToWide(const std::string& text) {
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

std::wstring QuoteWindowsArgument(const std::wstring& arg) {
  if (arg.empty()) {
    return L"\"\"";
  }
  bool needs_quotes = false;
  for (wchar_t ch : arg) {
    if (ch == L' ' || ch == L'\t' || ch == L'"' || ch == L'\n') {
      needs_quotes = true;
      break;
    }
  }
  if (!needs_quotes) {
    return arg;
  }
  std::wstring out;
  out.push_back(L'"');
  size_t backslashes = 0;
  for (wchar_t ch : arg) {
    if (ch == L'\\') {
      ++backslashes;
    } else if (ch == L'"') {
      out.append(backslashes * 2 + 1, L'\\');
      out.push_back(L'"');
      backslashes = 0;
    } else {
      out.append(backslashes, L'\\');
      backslashes = 0;
      out.push_back(ch);
    }
  }
  out.append(backslashes * 2, L'\\');
  out.push_back(L'"');
  return out;
}

struct PipeReader {
  HANDLE pipe = nullptr;
  std::string data;
  std::thread thread;

  void Start() {
    thread = std::thread([this]() {
      char buffer[4096];
      DWORD read = 0;
      while (ReadFile(pipe, buffer, sizeof(buffer), &read, nullptr) && read > 0) {
        data.append(buffer, read);
      }
    });
  }
  void Join() {
    if (thread.joinable()) {
      thread.join();
    }
  }
};
#endif

}  // namespace

AndroidCommandResult RunAndroidProcess(const std::vector<std::string>& args,
                                       int timeout_ms) {
  AndroidCommandResult result;
  if (args.empty()) {
    result.stderr_data = "empty command";
    return result;
  }
#ifdef _WIN32
  std::wstring command_line;
  for (size_t i = 0; i < args.size(); ++i) {
    if (i > 0) {
      command_line.push_back(L' ');
    }
    command_line += QuoteWindowsArgument(Utf8ToWide(args[i]));
  }

  SECURITY_ATTRIBUTES security{};
  security.nLength = sizeof(security);
  security.bInheritHandle = TRUE;

  HANDLE stdout_read = nullptr;
  HANDLE stdout_write = nullptr;
  HANDLE stderr_read = nullptr;
  HANDLE stderr_write = nullptr;
  if (!CreatePipe(&stdout_read, &stdout_write, &security, 0) ||
      !CreatePipe(&stderr_read, &stderr_write, &security, 0)) {
    if (stdout_read) CloseHandle(stdout_read);
    if (stdout_write) CloseHandle(stdout_write);
    if (stderr_read) CloseHandle(stderr_read);
    if (stderr_write) CloseHandle(stderr_write);
    result.stderr_data = "failed to create pipes for adb";
    return result;
  }
  SetHandleInformation(stdout_read, HANDLE_FLAG_INHERIT, 0);
  SetHandleInformation(stderr_read, HANDLE_FLAG_INHERIT, 0);

  STARTUPINFOW startup{};
  startup.cb = sizeof(startup);
  startup.dwFlags = STARTF_USESTDHANDLES;
  startup.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
  startup.hStdOutput = stdout_write;
  startup.hStdError = stderr_write;

  PROCESS_INFORMATION process_info{};
  std::vector<wchar_t> mutable_command(command_line.begin(),
                                       command_line.end());
  mutable_command.push_back(L'\0');
  const BOOL created =
      CreateProcessW(nullptr, mutable_command.data(), nullptr, nullptr, TRUE,
                     CREATE_NO_WINDOW, nullptr, nullptr, &startup, &process_info);
  CloseHandle(stdout_write);
  CloseHandle(stderr_write);
  if (!created) {
    const DWORD error = GetLastError();
    CloseHandle(stdout_read);
    CloseHandle(stderr_read);
    result.stderr_data = "failed to launch process '" + args[0] +
                         "' (win32 error " + std::to_string(error) + ")";
    return result;
  }

  result.launched = true;
  PipeReader stdout_reader;
  stdout_reader.pipe = stdout_read;
  stdout_reader.Start();
  PipeReader stderr_reader;
  stderr_reader.pipe = stderr_read;
  stderr_reader.Start();

  const DWORD wait_ms =
      timeout_ms <= 0 ? INFINITE : static_cast<DWORD>(timeout_ms);
  DWORD wait_result = WaitForSingleObject(process_info.hProcess, wait_ms);
  if (wait_result == WAIT_TIMEOUT) {
    result.timed_out = true;
    TerminateProcess(process_info.hProcess, 1);
    WaitForSingleObject(process_info.hProcess, 5000);
  }
  DWORD exit_code = 0xFFFFFFFFu;
  if (wait_result == WAIT_OBJECT_0 || wait_result == WAIT_TIMEOUT) {
    GetExitCodeProcess(process_info.hProcess, &exit_code);
  }
  result.exit_code = static_cast<int>(exit_code);
  CloseHandle(process_info.hThread);
  CloseHandle(process_info.hProcess);

  stdout_reader.Join();
  stderr_reader.Join();
  result.stdout_data = std::move(stdout_reader.data);
  result.stderr_data = std::move(stderr_reader.data);
  CloseHandle(stdout_read);
  CloseHandle(stderr_read);
  return result;
#else
  (void)timeout_ms;
  result.stderr_data =
      "default process runner is only implemented on Windows; inject a runner";
  return result;
#endif
}

AndroidAdbController::AndroidAdbController(std::string adb,
                                           AndroidCommandRunner runner)
    : adb_(adb.empty() ? "adb" : std::move(adb)),
      runner_(runner ? std::move(runner) : RunAndroidProcess) {}

AndroidCommandResult AndroidAdbController::Run(
    const std::vector<std::string>& args, int timeout_ms) {
  try {
    return runner_(args, timeout_ms);
  } catch (const std::exception& error) {
    AndroidCommandResult result;
    result.stderr_data = error.what();
    return result;
  } catch (...) {
    AndroidCommandResult result;
    result.stderr_data = "adb runner threw an unknown exception";
    return result;
  }
}

std::vector<AndroidDevice> AndroidAdbController::ListDevices(
    std::string* error) {
  const AndroidCommandResult result = Run(BuildDevicesCommand(adb_), 15000);
  if (!result.launched || result.timed_out || result.exit_code != 0) {
    if (error != nullptr) {
      *error = "adb devices failed: " + CommandFailureDetail(result);
    }
    return {};
  }
  return ParseAdbDevices(result.stdout_data);
}

AndroidDeviceSelection AndroidAdbController::SelectDevice(
    const std::string& requested_serial) {
  std::string list_error;
  const std::vector<AndroidDevice> devices = ListDevices(&list_error);
  if (!list_error.empty()) {
    AndroidDeviceSelection selection;
    selection.error = list_error;
    return selection;
  }
  return SelectAndroidDevice(devices, requested_serial);
}

AndroidProbeResult AndroidAdbController::Probe(const std::string& serial) {
  AndroidProbeResult probe;
  probe.serial = serial;
  const AndroidDeviceSelection selection = SelectDevice(serial);
  if (!selection.ok) {
    probe.error = selection.error;
    return probe;
  }
  probe.serial = selection.serial;
  const std::string device_serial = selection.serial;

  auto getprop = [&](const char* name, std::string* out) -> bool {
    const AndroidCommandResult result =
        Run(BuildPropCommand(adb_, device_serial, name), 15000);
    if (!result.launched || result.timed_out || result.exit_code != 0) {
      probe.error = std::string("getprop ") + name + " failed: " +
                    CommandFailureDetail(result);
      return false;
    }
    *out = AndroidTrim(result.stdout_data);
    return true;
  };

  std::string sdk_text;
  if (!getprop("ro.build.version.sdk", &sdk_text)) {
    return probe;
  }
  if (!getprop("ro.build.version.release", &probe.android_version)) {
    return probe;
  }
  if (!getprop("ro.product.cpu.abi", &probe.abi)) {
    return probe;
  }
  if (!getprop("ro.product.model", &probe.model)) {
    return probe;
  }
  if (!sdk_text.empty()) {
    char* end = nullptr;
    const long parsed = std::strtol(sdk_text.c_str(), &end, 10);
    if (end != sdk_text.c_str() && parsed > 0) {
      probe.sdk_version = static_cast<int>(parsed);
    }
  }

  const AndroidCommandResult vk_result =
      Run(BuildVulkanProbeCommand(adb_, device_serial), 15000);
  if (vk_result.launched && !vk_result.timed_out && vk_result.exit_code == 0) {
    const VulkanProbeInfo info = ParseVulkanProbe(vk_result.stdout_data);
    probe.vulkan_supported = info.supported;
    probe.vulkan_device = info.device_name;
    probe.vendor_id = info.vendor_id;
    probe.device_id = info.device_id;
  }
  probe.ok = true;
  return probe;
}

bool AndroidAdbController::InstallApk(const std::string& serial,
                                      const std::string& apk_path,
                                      std::string* error, int timeout_ms,
                                      const std::string& replace_package) {
  std::error_code ec;
  if (apk_path.empty() || !std::filesystem::is_regular_file(apk_path, ec)) {
    if (error != nullptr) {
      *error = "APK not found: " + apk_path;
    }
    return false;
  }
  std::vector<std::string> install_command =
      BuildInstallCommand(adb_, serial, apk_path);
  if (!replace_package.empty()) {
    // Android 11+ package visibility hides a separate layer package from the
    // target unless the target declares <queries>; --force-queryable sets the
    // package-level override used by the GPU debug layer lookup.
    install_command.insert(install_command.end() - 1, "--force-queryable");
  }
  AndroidCommandResult result = Run(install_command, timeout_ms);
  if (!result.launched || result.timed_out || result.exit_code != 0 ||
      result.stdout_data.find("Success") == std::string::npos) {
    const std::string first_detail = CommandFailureDetail(result);
    std::string lower_detail = first_detail;
    std::transform(lower_detail.begin(), lower_detail.end(),
                   lower_detail.begin(), [](unsigned char ch) {
                     return static_cast<char>(std::tolower(ch));
                   });
    const bool flag_rejected =
        lower_detail.find("unknown option") != std::string::npos ||
        lower_detail.find("unrecognized option") != std::string::npos;
    if (!replace_package.empty() && flag_rejected) {
      install_command = BuildInstallCommand(adb_, serial, apk_path);
      result = Run(install_command, timeout_ms);
    }
  }
  if (!result.launched || result.timed_out || result.exit_code != 0 ||
      result.stdout_data.find("Success") == std::string::npos) {
    const std::string detail = CommandFailureDetail(result);
    const bool signature_mismatch =
        detail.find("INSTALL_FAILED_UPDATE_INCOMPATIBLE") !=
            std::string::npos ||
        detail.find("signatures do not match") != std::string::npos;
    if (signature_mismatch && !replace_package.empty()) {
      const AndroidCommandResult uninstall =
          Run({adb_, "-s", serial, "uninstall", replace_package}, timeout_ms);
      if (uninstall.launched && !uninstall.timed_out &&
          uninstall.exit_code == 0) {
        result = Run(install_command, timeout_ms);
        if (result.launched && !result.timed_out && result.exit_code == 0 &&
            result.stdout_data.find("Success") != std::string::npos) {
          return true;
        }
      }
    }
    if (error != nullptr) {
      *error = "APK install failed for " + apk_path + ": " +
               CommandFailureDetail(result);
    }
    return false;
  }
  return true;
}

namespace {

AndroidPropertyActionResult SetAndroidControlProperty(
    AndroidAdbController& controller, const std::string& adb,
    const std::string& serial, const std::string& action,
    const std::string& property) {
  AndroidPropertyActionResult result;
  result.action = action;
  result.property = property;
  const AndroidDeviceSelection selection = controller.SelectDevice(serial);
  if (!selection.ok) {
    result.error = "cannot resolve device: " + selection.error;
    return result;
  }
  result.serial = selection.serial;
  const std::vector<std::string> command =
      action == "trigger"
          ? BuildTriggerAndroidCaptureCommand(adb, selection.serial)
          : BuildCancelAndroidCaptureCommand(adb, selection.serial);
  const AndroidCommandResult run = controller.Run(command, 30000);
  if (!run.launched || run.timed_out || run.exit_code != 0) {
    result.error = "setprop " + property + " failed: " +
                   CommandFailureDetail(run);
    return result;
  }
  result.ok = true;
  return result;
}

}  // namespace

AndroidPropertyActionResult AndroidAdbController::Trigger(
    const std::string& serial) {
  return SetAndroidControlProperty(*this, adb_, serial, "trigger",
                                   kAndroidTriggerProperty);
}

AndroidPropertyActionResult AndroidAdbController::Cancel(
    const std::string& serial) {
  return SetAndroidControlProperty(*this, adb_, serial, "cancel",
                                   kAndroidCancelProperty);
}

AndroidCleanupResult AndroidAdbController::Cleanup(
    const std::string& serial, const std::string& package,
    const AndroidDeviceSnapshot* snapshot, const std::string& remote_dir,
    const std::string& api) {
  AndroidCleanupResult cleanup;
  cleanup.serial = serial;
  cleanup.package = package;
  if (snapshot != nullptr) {
    cleanup.snapshot = *snapshot;
  }
  const std::string api_value =
      api.empty()
          ? (snapshot != nullptr
                 ? InferAndroidApiFromSnapshot(*snapshot, kAndroidApiVulkan)
                 : std::string(kAndroidApiVulkan))
          : api;
  if (!IsSupportedAndroidGpuApi(api_value)) {
    cleanup.errors.push_back("unsupported Android GPU API: " + api +
                             " (supported: vulkan, gles)");
    return cleanup;
  }
  if (!IsValidAndroidPackage(package)) {
    cleanup.errors.push_back("invalid Android package name: " + package);
    return cleanup;
  }
  const AndroidDeviceSelection selection = SelectDevice(serial);
  if (!selection.ok) {
    cleanup.errors.push_back("cannot resolve device for cleanup: " +
                             selection.error);
    return cleanup;
  }
  cleanup.serial = selection.serial;
  cleanup.executed = true;

  const AndroidDeviceSnapshot restore_snapshot =
      snapshot != nullptr ? *snapshot : AndroidDeviceSnapshot{};

  AndroidCapturePlanOptions options;
  options.adb = adb_;
  options.serial = cleanup.serial;
  options.package = package;
  options.api = api_value;
  options.remote_dir = remote_dir;
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(options);

  const std::vector<std::vector<std::string>> restore_commands =
      BuildAndroidRestoreCommands(adb_, cleanup.serial, package,
                                  restore_snapshot, api_value);
  for (const std::vector<std::string>& command : restore_commands) {
    const AndroidCommandResult result = Run(command, 30000);
    if (!result.launched || result.timed_out || result.exit_code != 0) {
      cleanup.errors.push_back("cleanup command failed (" + JoinCommand(command) +
                               "): " + CommandFailureDetail(result));
    }
  }

  // Best-effort removal of on-device capture files (ignore failures: the app
  // may be uninstalled or not debuggable in an explicit cleanup).
  const std::string target_remote =
      remote_dir.empty() ? AndroidCaptureDirectory(package) : remote_dir;
  const std::string run_as_dir = AndroidShellQuote(
      AndroidRunAsCapturePath(package, target_remote));
  Run(BuildShellCommand(adb_, cleanup.serial,
                        "run-as " + AndroidShellQuote(package) + " rm -f " +
                            run_as_dir + "/capture.pccap " + run_as_dir +
                            "/capture.json"),
      30000);
  Run(BuildShellCommand(adb_, cleanup.serial,
                        "run-as " + AndroidShellQuote(package) + " rm -f " +
                            run_as_dir + "/" + kCaptureThumbnailRgbaFilename +
                            " " + run_as_dir + "/" +
                            kCaptureThumbnailPngFilename),
      30000);

  size_t verify_index = 0;
  for (const std::string& key : plan.snapshot_settings) {
    if (verify_index >= plan.verify_commands.size()) {
      break;
    }
    const std::vector<std::string>& command = plan.verify_commands[verify_index++];
    const AndroidCommandResult result = Run(command, 30000);
    if (!result.launched || result.timed_out || result.exit_code != 0) {
      cleanup.errors.push_back("verify setting " + key + " failed: " +
                               CommandFailureDetail(result));
      continue;
    }
    const std::string value = AndroidTrim(result.stdout_data);
    cleanup.verified_settings[key] = value;
    const auto it = restore_snapshot.settings.find(key);
    const std::string expected =
        it == restore_snapshot.settings.end() ? std::string()
                                              : AndroidTrim(it->second);
    if (AndroidSettingIsUnset(expected)) {
      if (!AndroidSettingIsUnset(value)) {
        cleanup.errors.push_back("setting " + key + " is still set: " + value);
      }
    } else if (value != expected) {
      cleanup.errors.push_back("setting " + key +
                               " was not restored: expected '" + expected +
                               "', got '" + value + "'");
    }
  }
  for (const std::string& prop : plan.snapshot_properties) {
    if (verify_index >= plan.verify_commands.size()) {
      break;
    }
    const std::vector<std::string>& command = plan.verify_commands[verify_index++];
    const AndroidCommandResult result = Run(command, 30000);
    if (!result.launched || result.timed_out || result.exit_code != 0) {
      cleanup.errors.push_back("verify property " + prop + " failed: " +
                               CommandFailureDetail(result));
      continue;
    }
    const std::string value = AndroidTrim(result.stdout_data);
    cleanup.verified_properties[prop] = value;
    const auto it = restore_snapshot.properties.find(prop);
    const std::string expected =
        it == restore_snapshot.properties.end() ? std::string()
                                                : AndroidTrim(it->second);
    if (AndroidPropertyIsUnset(expected)) {
      if (!AndroidPropertyIsUnset(value)) {
        cleanup.errors.push_back("property " + prop + " is still set: " + value);
      }
    } else if (value != expected) {
      cleanup.errors.push_back("property " + prop +
                               " was not restored: expected '" + expected +
                               "', got '" + value + "'");
    }
  }
  cleanup.ok = cleanup.errors.empty();
  return cleanup;
}

AndroidCaptureResult AndroidAdbController::Capture(
    const AndroidCaptureOptions& options) {
  AndroidCaptureResult result;
  result.serial = options.serial;
  result.package = options.package;
  result.output_dir = options.output_dir;
  result.wait_trigger = options.wait_trigger;

  if (!IsValidAndroidPackage(options.package)) {
    result.error = "invalid Android package name: " + options.package;
    return result;
  }
  const std::string api_value =
      options.api.empty() ? std::string(kAndroidApiVulkan) : options.api;
  if (!IsSupportedAndroidGpuApi(api_value)) {
    result.error = "unsupported Android GPU API: " + options.api +
                   " (supported: vulkan, gles)";
    return result;
  }
  if (options.frames == 0 || options.frames > kAndroidMaxFrames) {
    result.error = "frames must be between 1 and " +
                   std::to_string(kAndroidMaxFrames);
    return result;
  }
  if (!(options.timeout_seconds > 0.0)) {
    result.error = "timeout must be a positive number";
    return result;
  }
  if (options.output_dir.empty()) {
    result.error = "output directory is required";
    return result;
  }
  std::error_code ec;
  if (std::filesystem::exists(options.output_dir, ec) &&
      !std::filesystem::is_directory(options.output_dir, ec)) {
    result.error = "output path is not a directory: " + options.output_dir;
    return result;
  }
  if (options.layer_apk.empty()) {
    result.error = "layer APK path is required";
    return result;
  }
  if (!std::filesystem::is_regular_file(options.layer_apk, ec)) {
    result.error = "layer APK not found: " + options.layer_apk;
    return result;
  }
  if (!options.app_apk.empty() &&
      !std::filesystem::is_regular_file(options.app_apk, ec)) {
    result.error = "app APK not found: " + options.app_apk;
    return result;
  }

  const AndroidDeviceSelection selection = SelectDevice(options.serial);
  if (!selection.ok) {
    result.error = selection.error;
    return result;
  }
  result.serial = selection.serial;
  const std::string serial = selection.serial;
  const std::string package = options.package;

  AndroidCapturePlanOptions plan_options;
  plan_options.adb = adb_;
  plan_options.serial = serial;
  plan_options.package = package;
  plan_options.api = api_value;
  plan_options.remote_dir = options.remote_dir;
  plan_options.activity = options.activity;
  plan_options.frames = options.frames;
  plan_options.wait_trigger = options.wait_trigger;
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(plan_options);

  // Snapshot all touched device state before any mutation so every cleanup
  // path can restore exact prior values.
  AndroidDeviceSnapshot snapshot;
  {
    size_t command_index = 0;
    for (const std::string& key : plan.snapshot_settings) {
      if (command_index >= plan.snapshot_commands.size()) {
        break;
      }
      const AndroidCommandResult snap_result =
          Run(plan.snapshot_commands[command_index++], options.command_timeout_ms);
      if (!snap_result.launched || snap_result.timed_out ||
          snap_result.exit_code != 0) {
        result.error = "snapshot setting " + key + " failed: " +
                       CommandFailureDetail(snap_result);
        return result;
      }
      snapshot.settings[key] = AndroidTrim(snap_result.stdout_data);
    }
    for (const std::string& prop : plan.snapshot_properties) {
      if (command_index >= plan.snapshot_commands.size()) {
        break;
      }
      const AndroidCommandResult snap_result =
          Run(plan.snapshot_commands[command_index++], options.command_timeout_ms);
      if (!snap_result.launched || snap_result.timed_out ||
          snap_result.exit_code != 0) {
        result.error = "snapshot property " + prop + " failed: " +
                       CommandFailureDetail(snap_result);
        return result;
      }
      snapshot.properties[prop] = AndroidTrim(snap_result.stdout_data);
    }
    snapshot.captured = true;
  }
  result.snapshot = snapshot;

  // Persist the snapshot to disk BEFORE any mutation. A failure here aborts
  // the capture with no device changes; the file is never deleted afterwards
  // (including failure/timeout/cancel) so manual restore is always possible
  // with `gpu_android cleanup --package P --snapshot <file>`.
  const std::filesystem::path output_root(options.output_dir);
  std::string snapshot_write_error;
  if (!WriteDeviceStateSnapshotFile(output_root, snapshot, api_value, serial,
                                    package, &result.snapshot_file,
                                    &snapshot_write_error)) {
    result.error =
        "failed to persist device state snapshot: " + snapshot_write_error;
    return result;
  }

  auto finish_with_cleanup = [&](std::string error) {
    const AndroidCleanupResult cleanup =
        Cleanup(serial, package, &snapshot, options.remote_dir, api_value);
    result.cleanup = cleanup;
    if (!cleanup.ok) {
      const std::string cleanup_text = JoinErrors(cleanup.errors);
      result.warnings.push_back("Android GPU cleanup incomplete: " + cleanup_text);
      if (!error.empty()) {
        error += "; cleanup failed: " + cleanup_text;
      }
    }
    result.error = error;
    result.ok = error.empty() && result.complete;
  };

  std::string error;
  try {
    if (!InstallApk(serial, options.layer_apk, &error,
                    options.install_timeout_ms,
                    LayerPackageForApk(options.layer_apk, options.api))) {
      finish_with_cleanup(error);
      return result;
    }
    if (!options.app_apk.empty() &&
        !InstallApk(serial, options.app_apk, &error, options.install_timeout_ms)) {
      finish_with_cleanup(error);
      return result;
    }

    auto run_required = [&](const std::vector<std::string>& command,
                            const char* label, bool soft = false) -> bool {
      const AndroidCommandResult run_result = Run(command, options.command_timeout_ms);
      const bool failed = !run_result.launched || run_result.timed_out ||
                          run_result.exit_code != 0;
      if (failed && !soft) {
        error = std::string(label) + " failed: " + CommandFailureDetail(run_result);
        return false;
      }
      return true;
    };

    if (!run_required(plan.mkdir_capture_dir, "create capture directory")) {
      finish_with_cleanup(error);
      return result;
    }
    if (!run_required(plan.clear_capture_files, "clear capture files", true)) {
      finish_with_cleanup(error);
      return result;
    }
    for (const std::vector<std::string>& command : plan.set_settings) {
      if (!run_required(command, "settings put")) {
        finish_with_cleanup(error);
        return result;
      }
    }
    for (const std::vector<std::string>& command : plan.set_properties) {
      if (!run_required(command, "setprop")) {
        finish_with_cleanup(error);
        return result;
      }
    }
    if (!run_required(plan.force_stop, "am force-stop", true)) {
      finish_with_cleanup(error);
      return result;
    }

    const AndroidCommandResult start_result =
        Run(plan.start_activity, std::max(options.command_timeout_ms, 30000));
    const std::string start_text =
        start_result.stdout_data + "\n" + start_result.stderr_data;
    if (!start_result.launched || start_result.timed_out ||
        start_result.exit_code != 0 ||
        start_text.find("Error:") != std::string::npos ||
        start_text.find("Error type") != std::string::npos) {
      error = "failed to start " + package + "/" + options.activity + ": " +
              CommandFailureDetail(start_result);
      finish_with_cleanup(error);
      return result;
    }

    // Wait-trigger mode: delay (>= 0) then set debug.perfcattle.trigger=1. A
    // negative delay leaves triggering to an external `gpu_android trigger`.
    if (options.wait_trigger && options.trigger_delay_ms >= 0) {
      if (options.trigger_delay_ms > 0) {
        std::this_thread::sleep_for(
            std::chrono::milliseconds(options.trigger_delay_ms));
      }
      if (!run_required(plan.trigger_capture, "trigger capture")) {
        finish_with_cleanup(error);
        return result;
      }
      result.triggered = true;
    }

    // Poll for capture.json until complete or timeout.
    std::string last_status = "capture.json not found";
    bool have_sidecar = false;
    const auto deadline =
        std::chrono::steady_clock::now() +
        std::chrono::duration_cast<std::chrono::steady_clock::duration>(
            std::chrono::duration<double>(options.timeout_seconds));
    while (true) {
      const AndroidCommandResult poll_result =
          Run(plan.poll_sidecar, options.command_timeout_ms);
      if (poll_result.launched && !poll_result.timed_out &&
          poll_result.exit_code == 0) {
        const std::string text = AndroidTrim(poll_result.stdout_data);
        if (text.empty()) {
          last_status = "capture.json is empty";
        } else {
          try {
            const nlohmann::json document = nlohmann::json::parse(text);
            if (!document.is_object()) {
              last_status = "capture.json is not a JSON object";
            } else {
              // A cancelled capture finalizes incomplete with the
              // deterministic cancel warning; surface it immediately instead
              // of waiting for the timeout.
              bool cancel_warning = false;
              const auto warnings_it = document.find("warnings");
              if (warnings_it != document.end() && warnings_it->is_array()) {
                for (const auto& item : *warnings_it) {
                  if (item.is_string() &&
                      item.get<std::string>().find(
                          kAndroidCaptureCancelledWarning) !=
                          std::string::npos) {
                    cancel_warning = true;
                    break;
                  }
                }
              }
              if (cancel_warning) {
                error = std::string("Android GPU capture cancelled: ") +
                        kAndroidCaptureCancelledWarning;
                break;
              }
              const auto complete_it = document.find("complete");
              if (complete_it != document.end() && complete_it->is_boolean()) {
                if (complete_it->get<bool>()) {
                  have_sidecar = true;
                  break;
                }
                // The writer only emits capture.json on finish, so a finalized
                // complete=false sidecar will never become complete.
                std::string warnings_text;
                const auto incomplete_warnings = document.find("warnings");
                if (incomplete_warnings != document.end() &&
                    incomplete_warnings->is_array()) {
                  for (const auto& item : *incomplete_warnings) {
                    if (item.is_string()) {
                      if (!warnings_text.empty()) {
                        warnings_text += "; ";
                      }
                      warnings_text += item.get<std::string>();
                    }
                  }
                }
                error =
                    "Android GPU capture incomplete: capture.json reports "
                    "complete=false" +
                    (warnings_text.empty() ? std::string()
                                           : " (" + warnings_text + ")");
                break;
              }
              last_status = "capture.json is incomplete";
            }
          } catch (const std::exception&) {
            last_status = "invalid capture.json";
          }
        }
      } else {
        last_status = "capture.json not found";
      }
      const auto now = std::chrono::steady_clock::now();
      if (now >= deadline) {
        break;
      }
      const auto remaining_ms =
          std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now)
              .count();
      const int sleep_ms = static_cast<int>(
          std::max<long long>(1, std::min<long long>(options.poll_interval_ms, remaining_ms)));
      std::this_thread::sleep_for(std::chrono::milliseconds(sleep_ms));
    }
    if (!have_sidecar) {
      if (error.empty()) {
        std::ostringstream message;
        message << "timed out after " << options.timeout_seconds
                << "s waiting for capture from " << package << ": "
                << last_status;
        error = message.str();
      }
      finish_with_cleanup(error);
      return result;
    }

    const AndroidCommandResult binary_result =
        Run(plan.pull_binary, std::max(options.command_timeout_ms, 30000));
    if (!binary_result.launched || binary_result.timed_out ||
        binary_result.exit_code != 0) {
      error = "failed to pull capture.pccap: " +
              CommandFailureDetail(binary_result);
      finish_with_cleanup(error);
      return result;
    }
    if (binary_result.stdout_data.size() < 16 ||
        binary_result.stdout_data.compare(0, 8, "PCGPUCAP") != 0) {
      error = "invalid capture: capture.pccap is missing the PCGPUCAP header";
      finish_with_cleanup(error);
      return result;
    }
    const AndroidCommandResult sidecar_result =
        Run(plan.pull_sidecar, std::max(options.command_timeout_ms, 30000));
    if (!sidecar_result.launched || sidecar_result.timed_out ||
        sidecar_result.exit_code != 0) {
      error = "failed to pull capture.json: " +
              CommandFailureDetail(sidecar_result);
      finish_with_cleanup(error);
      return result;
    }

    // Validate pulled bytes in a temporary directory before replacing any
    // output artifacts, then atomically move them into place.
    TempDirGuard temp_dir;
    temp_dir.path = output_root / MakeTempDirName();
    std::error_code temp_ec;
    std::filesystem::create_directories(temp_dir.path, temp_ec);
    if (temp_ec) {
      error = "failed to create temporary capture directory '" +
              temp_dir.path.string() + "': " + temp_ec.message();
      finish_with_cleanup(error);
      return result;
    }
    temp_dir.active = true;
    const std::filesystem::path temp_binary = temp_dir.path / "capture.pccap";
    const std::filesystem::path temp_sidecar = temp_dir.path / "capture.json";
    const std::filesystem::path binary_path = output_root / "capture.pccap";
    const std::filesystem::path sidecar_path = output_root / "capture.json";
    if (!WriteBinaryFile(temp_binary, binary_result.stdout_data, &error) ||
        !WriteBinaryFile(temp_sidecar, sidecar_result.stdout_data, &error)) {
      finish_with_cleanup(error);
      return result;
    }

    try {
      const CaptureDocument document = CaptureReader::read(temp_dir.path);
      if (api_to_string(document.api) != api_value) {
        error = std::string("invalid capture: expected api '") + api_value +
                "', got '" + api_to_string(document.api) + "'";
      } else if (!document.complete) {
        error = "invalid capture: capture document is not complete";
      } else if (!ReplaceFileAtomic(temp_binary, binary_path, &error) ||
                 !ReplaceFileAtomic(temp_sidecar, sidecar_path, &error)) {
        // error populated by ReplaceFileAtomic
      } else {
        result.complete = true;
        result.api = api_to_string(document.api);
        result.capture_dir = output_root.string();
        result.json_path = sidecar_path.string();
        result.event_count = document.events.size();
        result.resource_count = document.resources.size();
        result.warning_count = document.warnings.size();
        for (const EventRecord& event : document.events) {
          ++result.events_by_kind[event.kind];
        }
        const auto draw_it = result.events_by_kind.find("draw");
        result.draw_calls =
            draw_it == result.events_by_kind.end() ? 0 : draw_it->second;
        const auto dispatch_it = result.events_by_kind.find("dispatch");
        result.dispatches = dispatch_it == result.events_by_kind.end()
                                ? 0
                                : dispatch_it->second;
        for (const ResourceRecord& resource : document.resources) {
          ++result.resources_by_kind[resource.kind];
        }
        if (document.frame.end_ns >= document.frame.begin_ns) {
          result.frame_duration_ns =
              document.frame.end_ns - document.frame.begin_ns;
        }
        // Optional backbuffer thumbnail referenced by the sidecar (best
        // effort; a missing/failed thumbnail never fails the capture).
        if (document.thumbnail.has_value()) {
          const std::string& thumb_file = document.thumbnail->file;
          const bool supported_name =
              thumb_file == kCaptureThumbnailRgbaFilename ||
              thumb_file == kCaptureThumbnailPngFilename;
          if (supported_name) {
            const std::vector<std::string> pull_thumbnail =
                BuildExecOutCommand(
                    adb_, plan.serial,
                    "run-as " + plan.package + " cat " +
                        AndroidShellQuote(plan.remote_dir + "/" + thumb_file));
            const AndroidCommandResult thumb_result =
                Run(pull_thumbnail, std::max(options.command_timeout_ms, 30000));
            if (thumb_result.launched && !thumb_result.timed_out &&
                thumb_result.exit_code == 0 &&
                !thumb_result.stdout_data.empty()) {
              bool size_ok = true;
              if (document.thumbnail->format == "rgba8") {
                const uint64_t needed =
                    static_cast<uint64_t>(document.thumbnail->width) *
                    static_cast<uint64_t>(document.thumbnail->height) * 4u;
                size_ok = document.thumbnail->width > 0u &&
                          document.thumbnail->height > 0u &&
                          thumb_result.stdout_data.size() >= needed;
              }
              if (size_ok) {
                std::string thumb_error;
                const std::filesystem::path temp_thumb =
                    temp_dir.path / thumb_file;
                const std::filesystem::path final_thumb =
                    output_root / thumb_file;
                if (WriteBinaryFile(temp_thumb, thumb_result.stdout_data,
                                    &thumb_error)) {
                  (void)ReplaceFileAtomic(temp_thumb, final_thumb,
                                          &thumb_error);
                }
              }
            }
          }
        }
      }
    } catch (const std::exception& parse_error) {
      error = std::string("invalid capture: ") + parse_error.what();
    }
  } catch (const std::exception& exc) {
    error = std::string("Android GPU capture failed: ") + exc.what();
  } catch (...) {
    error = "Android GPU capture failed: unknown error";
  }
  finish_with_cleanup(error);
  return result;
}

}  // namespace perfcattle
