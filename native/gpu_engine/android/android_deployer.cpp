#include "android_deployer.h"

#include "capture_reader.h"
#include "capture_schema.h"

#include <nlohmann/json.hpp>

#include <algorithm>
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
                                      std::string* error) {
  std::error_code ec;
  if (apk_path.empty() || !std::filesystem::is_regular_file(apk_path, ec)) {
    if (error != nullptr) {
      *error = "APK not found: " + apk_path;
    }
    return false;
  }
  const AndroidCommandResult result =
      Run(BuildInstallCommand(adb_, serial, apk_path), 60000);
  if (!result.launched || result.timed_out || result.exit_code != 0 ||
      result.stdout_data.find("Success") == std::string::npos) {
    if (error != nullptr) {
      *error = "APK install failed for " + apk_path + ": " +
               CommandFailureDetail(result);
    }
    return false;
  }
  return true;
}

AndroidCleanupResult AndroidAdbController::Cleanup(
    const std::string& serial, const std::string& package) {
  AndroidCleanupResult cleanup;
  cleanup.serial = serial;
  cleanup.package = package;
  const AndroidDeviceSelection selection = SelectDevice(serial);
  if (!selection.ok) {
    cleanup.errors.push_back("cannot resolve device for cleanup: " +
                             selection.error);
    return cleanup;
  }
  cleanup.serial = selection.serial;
  cleanup.executed = true;

  AndroidCapturePlanOptions options;
  options.adb = adb_;
  options.serial = cleanup.serial;
  options.package = package;
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(options);

  for (const std::vector<std::string>& command : plan.cleanup_commands) {
    const AndroidCommandResult result = Run(command, 30000);
    if (!result.launched || result.timed_out || result.exit_code != 0) {
      cleanup.errors.push_back("cleanup command failed (" + JoinCommand(command) +
                               "): " + CommandFailureDetail(result));
    }
  }

  size_t verify_index = 0;
  for (const std::string& key : plan.cleanup_settings) {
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
    if (!value.empty() && value != "null") {
      cleanup.errors.push_back("setting " + key + " is still set: " + value);
    }
  }
  for (const std::string& prop : plan.cleanup_properties) {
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
    if (!value.empty() && value != "null") {
      cleanup.errors.push_back("property " + prop + " is still set: " + value);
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

  if (!IsValidAndroidPackage(options.package)) {
    result.error = "invalid Android package name: " + options.package;
    return result;
  }
  if (options.frames == 0) {
    result.error = "frames must be greater than zero";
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

  auto finish_with_cleanup = [&](std::string error) {
    const AndroidCleanupResult cleanup = Cleanup(serial, package);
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
    if (!InstallApk(serial, options.layer_apk, &error)) {
      finish_with_cleanup(error);
      return result;
    }
    if (!options.app_apk.empty() &&
        !InstallApk(serial, options.app_apk, &error)) {
      finish_with_cleanup(error);
      return result;
    }

    AndroidCapturePlanOptions plan_options;
    plan_options.adb = adb_;
    plan_options.serial = serial;
    plan_options.package = package;
    plan_options.layer_apk = options.layer_apk;
    plan_options.app_apk = options.app_apk;
    plan_options.remote_dir = options.remote_dir;
    plan_options.activity = options.activity;
    plan_options.frames = options.frames;
    const AndroidCapturePlan plan = BuildAndroidCapturePlan(plan_options);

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
              const auto complete_it = document.find("complete");
              if (complete_it != document.end() && complete_it->is_boolean() &&
                  complete_it->get<bool>()) {
                have_sidecar = true;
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
      std::ostringstream message;
      message << "timed out after " << options.timeout_seconds
              << "s waiting for capture from " << package << ": " << last_status;
      error = message.str();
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

    const std::filesystem::path output_root(options.output_dir);
    std::filesystem::create_directories(output_root, ec);
    if (ec) {
      error = "failed to create output directory '" + output_root.string() +
              "': " + ec.message();
      finish_with_cleanup(error);
      return result;
    }
    const std::filesystem::path binary_path = output_root / "capture.pccap";
    const std::filesystem::path sidecar_path = output_root / "capture.json";
    if (!WriteBinaryFile(binary_path, binary_result.stdout_data, &error) ||
        !WriteBinaryFile(sidecar_path, sidecar_result.stdout_data, &error)) {
      finish_with_cleanup(error);
      return result;
    }

    try {
      const CaptureDocument document = CaptureReader::read(output_root);
      if (document.api != Api::Vulkan) {
        error = std::string("invalid capture: expected api 'vulkan', got '") +
                api_to_string(document.api) + "'";
      } else if (!document.complete) {
        error = "invalid capture: capture document is not complete";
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
