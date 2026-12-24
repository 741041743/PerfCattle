#include <gtest/gtest.h>

#include "perfcattle_gpu.h"
#include "result.h"
#include "target_process.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <string>
#include <system_error>
#include <vector>

namespace {

using perfcattle::TargetLaunchOptions;
using perfcattle::TargetSession;

TargetLaunchOptions fast_options(uint32_t handshake_timeout_ms) {
  TargetLaunchOptions options;
  options.handshake_timeout_ms = handshake_timeout_ms;
  return options;
}

std::filesystem::path test_executable_dir() {
  std::vector<wchar_t> buffer(32768);
  const DWORD length =
      GetModuleFileNameW(nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
  EXPECT_GT(length, 0u);
  EXPECT_LT(length, buffer.size());
  return std::filesystem::path(std::wstring(buffer.data(), length)).parent_path();
}

std::filesystem::path helper_exe_path() {
  return test_executable_dir() / L"pipe_client_helper.exe";
}

std::filesystem::path unique_temp_path(const wchar_t* prefix) {
  static std::atomic<uint32_t> counter{0};
  const uint32_t index = counter.fetch_add(1);
  std::wstring name = std::wstring(prefix) + L"_" +
                      std::to_wstring(static_cast<unsigned long>(GetCurrentProcessId())) +
                      L"_" + std::to_wstring(index);
  return std::filesystem::temp_directory_path() / name;
}

std::wstring record_args(const std::filesystem::path& record_path) {
  return L"--record \"" + record_path.wstring() + L"\"";
}

struct TempArtifacts {
  std::filesystem::path record = unique_temp_path(L"perfcattle_helper_record");
  std::filesystem::path capture_dir = unique_temp_path(L"perfcattle_capture_dir");

  TempArtifacts() {
    std::error_code ec;
    std::filesystem::remove(record, ec);
    std::filesystem::remove_all(capture_dir, ec);
  }
  ~TempArtifacts() {
    std::error_code ec;
    std::filesystem::remove(record, ec);
    std::filesystem::remove_all(capture_dir, ec);
  }
  TempArtifacts(const TempArtifacts&) = delete;
  TempArtifacts& operator=(const TempArtifacts&) = delete;
};

struct HelperRecord {
  bool exists = false;
  uint32_t pid = 0;
  std::string pipe;
  std::string capture;
};

HelperRecord read_record(const std::filesystem::path& path) {
  HelperRecord record;
  std::ifstream in(path, std::ios::binary);
  if (!in.good()) {
    return record;
  }
  record.exists = true;
  std::string line;
  while (std::getline(in, line)) {
    if (!line.empty() && line.back() == '\r') {
      line.pop_back();
    }
    const size_t pos = line.find('=');
    if (pos == std::string::npos) {
      continue;
    }
    const std::string key = line.substr(0, pos);
    const std::string value = line.substr(pos + 1);
    if (key == "pid") {
      record.pid = static_cast<uint32_t>(std::strtoul(value.c_str(), nullptr, 10));
    } else if (key == "pipe") {
      record.pipe = value;
    } else if (key == "capture") {
      record.capture = value;
    }
  }
  return record;
}

bool process_terminated(uint32_t pid) {
  if (pid == 0) {
    return true;
  }
  HANDLE process = OpenProcess(SYNCHRONIZE, FALSE, pid);
  if (process == nullptr) {
    return true;
  }
  const DWORD wait = WaitForSingleObject(process, 1500);
  CloseHandle(process);
  return wait == WAIT_OBJECT_0;
}

DWORD handle_count() {
  DWORD count = 0;
  EXPECT_TRUE(GetProcessHandleCount(GetCurrentProcess(), &count) != FALSE);
  return count;
}

int64_t elapsed_ms(std::chrono::steady_clock::time_point start) {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::steady_clock::now() - start)
      .count();
}

}  // namespace

TEST(TargetProcess, LaunchTriggerStopCleansUpSession) {
  TempArtifacts artifacts;
  TargetSession session;

  const int launch = perfcattle::launch_d3d11_target(
      helper_exe_path().wstring(), record_args(artifacts.record),
      artifacts.capture_dir, &session, fast_options(3000));
  ASSERT_EQ(launch, PC_OK) << perfcattle::last_error();
  ASSERT_NE(session.process, nullptr);
  ASSERT_NE(session.control_pipe, nullptr);
  EXPECT_NE(session.id, 0u);
  EXPECT_NE(session.pid, 0u);
  EXPECT_TRUE(perfcattle::target_session_active(session));
  EXPECT_STREQ(perfcattle::last_error(), "");

  const HelperRecord record = read_record(artifacts.record);
  ASSERT_TRUE(record.exists);
  EXPECT_EQ(record.pid, session.pid);
  EXPECT_EQ(record.pipe.rfind("\\\\.\\pipe\\perfcattle_gpu_", 0), 0u) << record.pipe;
  EXPECT_EQ(record.capture, artifacts.capture_dir.string());

  EXPECT_EQ(perfcattle::trigger_target(session, 1u), PC_OK)
      << perfcattle::last_error();
  EXPECT_EQ(perfcattle::trigger_target(session, 4u), PC_OK)
      << perfcattle::last_error();

  EXPECT_EQ(perfcattle::stop_target(session), PC_OK);
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);
  EXPECT_FALSE(perfcattle::target_session_active(session));

  // Trigger on a stopped session must fail cleanly.
  EXPECT_NE(perfcattle::trigger_target(session, 1u), PC_OK);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());

  // Double stop is safe and idempotent.
  EXPECT_EQ(perfcattle::stop_target(session), PC_OK);
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);

  EXPECT_TRUE(process_terminated(session.pid));
}

TEST(TargetProcess, LaunchRejectsInvalidArguments) {
  TargetSession session;
  EXPECT_EQ(perfcattle::launch_d3d11_target(L"", L"", L"capture", &session,
                                            fast_options(500)),
            PC_ERR_INVALID_ARGUMENT);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);

  EXPECT_EQ(perfcattle::launch_d3d11_target(helper_exe_path().wstring(), L"", L"",
                                            &session, fast_options(500)),
            PC_ERR_INVALID_ARGUMENT);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());

  EXPECT_EQ(perfcattle::launch_d3d11_target(helper_exe_path().wstring(), L"",
                                            L"capture", nullptr,
                                            fast_options(500)),
            PC_ERR_INVALID_ARGUMENT);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
}

TEST(TargetProcess, LaunchRejectsMissingExecutableWithoutLeakingHandles) {
  TempArtifacts artifacts;
  std::filesystem::path missing = unique_temp_path(L"perfcattle_missing_exe");
  missing += L".exe";
  std::error_code ec;
  std::filesystem::remove(missing, ec);

  // Warm up lazy process/pipe runtime state before sampling the handle count.
  {
    TargetSession warmup;
    EXPECT_NE(perfcattle::launch_d3d11_target(missing.wstring(), L"",
                                              artifacts.capture_dir, &warmup,
                                              fast_options(500)),
              PC_OK);
    EXPECT_EQ(warmup.process, nullptr);
    EXPECT_EQ(warmup.control_pipe, nullptr);
    EXPECT_EQ(warmup.id, 0u);
    EXPECT_EQ(warmup.pid, 0u);
    EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
  }

  const DWORD before = handle_count();
  for (int i = 0; i < 10; ++i) {
    TargetSession session;
    const int result = perfcattle::launch_d3d11_target(
        missing.wstring(), L"", artifacts.capture_dir, &session,
        fast_options(500));
    EXPECT_EQ(result, PC_ERR_NOT_FOUND) << perfcattle::last_error();
    EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
    EXPECT_EQ(session.process, nullptr);
    EXPECT_EQ(session.control_pipe, nullptr);
    EXPECT_EQ(session.id, 0u);
    EXPECT_EQ(session.pid, 0u);
  }
  const DWORD after = handle_count();
  EXPECT_LE(after, before + 2u) << "before=" << before << " after=" << after;
}

TEST(TargetProcess, LaunchFailsWhenTargetExitsBeforeHandshake) {
  TempArtifacts artifacts;
  TargetSession session;

  const std::wstring args = L"--exit-immediately " + record_args(artifacts.record);
  const auto start = std::chrono::steady_clock::now();
  const int result = perfcattle::launch_d3d11_target(
      helper_exe_path().wstring(), args, artifacts.capture_dir, &session,
      fast_options(2000));
  const int64_t elapsed = elapsed_ms(start);

  EXPECT_NE(result, PC_OK);
  const std::string error = perfcattle::last_error();
  EXPECT_NE(error.find("exited"), std::string::npos) << error;
  EXPECT_LT(elapsed, 1500);
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);
  EXPECT_EQ(session.id, 0u);
  EXPECT_EQ(session.pid, 0u);

  const HelperRecord record = read_record(artifacts.record);
  ASSERT_TRUE(record.exists);
  EXPECT_NE(record.pid, 0u);
  EXPECT_TRUE(process_terminated(record.pid));
}

TEST(TargetProcess, LaunchTimesOutWhenTargetNeverConnectsAndCleansUp) {
  TempArtifacts artifacts;
  TargetSession session;

  const std::wstring args = L"--no-connect " + record_args(artifacts.record);
  const auto start = std::chrono::steady_clock::now();
  const int result = perfcattle::launch_d3d11_target(
      helper_exe_path().wstring(), args, artifacts.capture_dir, &session,
      fast_options(500));
  const int64_t elapsed = elapsed_ms(start);

  EXPECT_NE(result, PC_OK);
  const std::string error = perfcattle::last_error();
  EXPECT_NE(error.find("timed out"), std::string::npos) << error;
  EXPECT_GE(elapsed, 300);
  EXPECT_LT(elapsed, 4000);
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);
  EXPECT_EQ(session.id, 0u);
  EXPECT_EQ(session.pid, 0u);

  const HelperRecord record = read_record(artifacts.record);
  ASSERT_TRUE(record.exists);
  EXPECT_NE(record.pid, 0u);
  EXPECT_TRUE(process_terminated(record.pid));
}

TEST(TargetProcess, RepeatedLifecycleAndFailurePathsDoNotLeakHandles) {
  TempArtifacts artifacts;
  std::filesystem::path missing = unique_temp_path(L"perfcattle_leak_missing");
  missing += L".exe";
  std::error_code ec;
  std::filesystem::remove(missing, ec);

  // Warm up one-time OS handles associated with the first successful process
  // creation so the sampled baseline is stable.
  {
    TargetSession warmup;
    ASSERT_EQ(perfcattle::launch_d3d11_target(
                  helper_exe_path().wstring(), L"", artifacts.capture_dir, &warmup,
                  fast_options(3000)),
              PC_OK)
        << perfcattle::last_error();
    ASSERT_EQ(perfcattle::stop_target(warmup), PC_OK);
    EXPECT_TRUE(process_terminated(warmup.pid));
  }

  const DWORD before = handle_count();
  for (int i = 0; i < 3; ++i) {
    TargetSession session;
    ASSERT_EQ(perfcattle::launch_d3d11_target(
                  helper_exe_path().wstring(), L"", artifacts.capture_dir, &session,
                  fast_options(3000)),
              PC_OK)
        << perfcattle::last_error();
    ASSERT_EQ(perfcattle::stop_target(session), PC_OK);
    EXPECT_EQ(session.process, nullptr);
    EXPECT_EQ(session.control_pipe, nullptr);
  }
  for (int i = 0; i < 3; ++i) {
    TargetSession session;
    EXPECT_NE(perfcattle::launch_d3d11_target(missing.wstring(), L"",
                                              artifacts.capture_dir, &session,
                                              fast_options(200)),
              PC_OK);
    EXPECT_EQ(session.process, nullptr);
    EXPECT_EQ(session.control_pipe, nullptr);
  }
  for (int i = 0; i < 2; ++i) {
    TargetSession session;
    EXPECT_NE(perfcattle::launch_d3d11_target(
                  helper_exe_path().wstring(), L"--exit-immediately",
                  artifacts.capture_dir, &session, fast_options(1000)),
              PC_OK);
    EXPECT_EQ(session.process, nullptr);
    EXPECT_EQ(session.control_pipe, nullptr);
  }
  for (int i = 0; i < 2; ++i) {
    TargetSession session;
    EXPECT_NE(perfcattle::launch_d3d11_target(
                  helper_exe_path().wstring(), L"--no-connect",
                  artifacts.capture_dir, &session, fast_options(200)),
              PC_OK);
    EXPECT_EQ(session.process, nullptr);
    EXPECT_EQ(session.control_pipe, nullptr);
  }
  const DWORD after = handle_count();
  EXPECT_LE(after, before + 2u) << "before=" << before << " after=" << after;
}

TEST(TargetProcess, TriggerRejectsInactiveSessionAndZeroFrames) {
  TargetSession inactive;
  EXPECT_EQ(perfcattle::trigger_target(inactive, 1u), PC_ERR_INVALID_ARGUMENT);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
  EXPECT_EQ(perfcattle::stop_target(inactive), PC_OK);
  EXPECT_EQ(inactive.process, nullptr);
  EXPECT_EQ(inactive.control_pipe, nullptr);
}

TEST(TargetProcess, TriggerTimesOutWithoutAckAndStopStillCleansUp) {
  TempArtifacts artifacts;
  TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                helper_exe_path().wstring(),
                L"--no-ack " + record_args(artifacts.record),
                artifacts.capture_dir, &session, fast_options(3000)),
            PC_OK)
      << perfcattle::last_error();

  EXPECT_EQ(perfcattle::trigger_target(session, 0u), PC_ERR_INVALID_ARGUMENT);

  const auto start = std::chrono::steady_clock::now();
  EXPECT_NE(perfcattle::trigger_target(session, 2u, 300u), PC_OK);
  const int64_t elapsed = elapsed_ms(start);
  const std::string error = perfcattle::last_error();
  EXPECT_NE(error.find("timed out"), std::string::npos) << error;
  EXPECT_GE(elapsed, 200);
  EXPECT_LT(elapsed, 2500);

  EXPECT_EQ(perfcattle::stop_target(session), PC_OK);
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);
  EXPECT_TRUE(process_terminated(session.pid));
}

TEST(TargetProcess, SessionGuardStopsActiveSessionOnScopeExit) {
  TempArtifacts artifacts;
  TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                helper_exe_path().wstring(), L"", artifacts.capture_dir, &session,
                fast_options(3000)),
            PC_OK)
      << perfcattle::last_error();

  const uint32_t pid = session.pid;
  {
    perfcattle::TargetSessionGuard guard(session);
    EXPECT_TRUE(perfcattle::target_session_active(session));
  }
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);
  EXPECT_TRUE(process_terminated(pid));
}

TEST(TargetProcessAbi, StartTriggerStopRoundTrip) {
  TempArtifacts artifacts;
  const std::string exe = helper_exe_path().string();
  const std::string args = "--record \"" + artifacts.record.string() + "\"";
  const std::string output = artifacts.capture_dir.string();

  uint32_t session_id = 0;
  const int start = pc_gpu_start_capture(
      exe.c_str(), args.c_str(), output.c_str(),
      "{\"handshake_timeout_ms\": 3000}", &session_id);
  ASSERT_EQ(start, PC_OK) << pc_gpu_last_error();
  EXPECT_NE(session_id, 0u);
  EXPECT_STREQ(pc_gpu_last_error(), "");

  const HelperRecord record = read_record(artifacts.record);
  ASSERT_TRUE(record.exists);
  EXPECT_EQ(record.capture, output);

  EXPECT_EQ(pc_gpu_trigger_capture(session_id, 1u), PC_OK) << pc_gpu_last_error();
  EXPECT_EQ(pc_gpu_trigger_capture(session_id, 0u), PC_ERR_INVALID_ARGUMENT);
  EXPECT_NE(std::string(pc_gpu_last_error()).find("frame_count"),
            std::string::npos);

  EXPECT_EQ(pc_gpu_stop_capture(session_id), PC_OK) << pc_gpu_last_error();
  EXPECT_EQ(pc_gpu_stop_capture(session_id), PC_ERR_NOT_FOUND);
  EXPECT_EQ(pc_gpu_trigger_capture(session_id, 1u), PC_ERR_NOT_FOUND);
  EXPECT_TRUE(process_terminated(record.pid));
}

TEST(TargetProcessAbi, ProbeD3d12ReportsAvailableOnWindows) {
  EXPECT_EQ(pc_gpu_probe_d3d12(), PC_OK) << pc_gpu_last_error();
  EXPECT_STREQ(pc_gpu_last_error(), "");
}

TEST(TargetProcessAbi, StartCaptureRejectsInvalidOptionsJson) {
  const std::string exe = helper_exe_path().string();
  const char* invalid_options[] = {
      "{bad",
      "[]",
      "{\"handshake_timeout_ms\": \"fast\"}",
      "{\"handshake_timeout_ms\": -5}",
      "{\"handshake_timeout_ms\": 1.5}",
      "{\"api\": 5}",
      "{\"api\": \"\"}",
      "{\"api\": \"gles\"}",
      "{\"api\": \"vulkan\"}",
      "{\"api\": \"metal\"}",
  };

  for (const char* options : invalid_options) {
    uint32_t session_id = 777;
    EXPECT_EQ(pc_gpu_start_capture(exe.c_str(), "", "out_dir", options,
                                   &session_id),
              PC_ERR_INVALID_ARGUMENT)
        << options;
    EXPECT_NE(std::string(pc_gpu_last_error()).find("options"), std::string::npos)
        << pc_gpu_last_error();
    EXPECT_EQ(session_id, 0u) << options;
  }

  std::filesystem::path missing = unique_temp_path(L"perfcattle_abi_missing_exe");
  missing += L".exe";
  std::error_code ec;
  std::filesystem::remove(missing, ec);

  uint32_t session_id = 777;
  const std::string missing_str = missing.string();
  EXPECT_EQ(pc_gpu_start_capture(missing_str.c_str(), "", "out_dir", nullptr,
                                 &session_id),
            PC_ERR_NOT_FOUND);
  EXPECT_FALSE(std::string(pc_gpu_last_error()).empty());
  EXPECT_EQ(session_id, 0u);
}

TEST(TargetProcessAbi, StartCaptureHandshakeTimeoutCleansUp) {
  TempArtifacts artifacts;
  const std::string exe = helper_exe_path().string();
  const std::string args =
      "--no-connect " + std::string("--record \"") + artifacts.record.string() + "\"";

  uint32_t session_id = 777;
  const auto start = std::chrono::steady_clock::now();
  const int result = pc_gpu_start_capture(
      exe.c_str(), args.c_str(), artifacts.capture_dir.string().c_str(),
      "{\"handshake_timeout_ms\": 300}", &session_id);
  const int64_t elapsed = elapsed_ms(start);

  EXPECT_NE(result, PC_OK);
  EXPECT_NE(std::string(pc_gpu_last_error()).find("timed out"), std::string::npos)
      << pc_gpu_last_error();
  EXPECT_EQ(session_id, 0u);
  EXPECT_GE(elapsed, 200);
  EXPECT_LT(elapsed, 3000);
  EXPECT_EQ(pc_gpu_stop_capture(session_id), PC_ERR_NOT_FOUND);

  const HelperRecord record = read_record(artifacts.record);
  ASSERT_TRUE(record.exists);
  EXPECT_TRUE(process_terminated(record.pid));
}

TEST(TargetProcessAbi, ShutdownStopsActiveSessions) {
  TempArtifacts artifacts;
  const std::string exe = helper_exe_path().string();
  const std::string args = "--record \"" + artifacts.record.string() + "\"";
  const std::string output = artifacts.capture_dir.string();

  uint32_t session_id = 0;
  ASSERT_EQ(pc_gpu_start_capture(exe.c_str(), args.c_str(), output.c_str(),
                                 "{\"handshake_timeout_ms\": 3000}", &session_id),
            PC_OK)
      << pc_gpu_last_error();
  const HelperRecord record = read_record(artifacts.record);
  ASSERT_TRUE(record.exists);

  EXPECT_EQ(pc_gpu_shutdown(), PC_OK);
  EXPECT_STREQ(pc_gpu_last_error(), "");
  EXPECT_EQ(pc_gpu_stop_capture(session_id), PC_ERR_NOT_FOUND);
  EXPECT_TRUE(process_terminated(record.pid));
}

TEST(TargetProcess, LaunchRejectsMissingHookDllBeforeSpawning) {
  TempArtifacts artifacts;
  std::filesystem::path missing = unique_temp_path(L"perfcattle_missing_hook");
  missing += L".dll";
  std::error_code ec;
  std::filesystem::remove(missing, ec);

  TargetLaunchOptions options = fast_options(1000);
  options.hook_dll = missing;
  TargetSession session;
  const int result = perfcattle::launch_d3d11_target(
      helper_exe_path().wstring(), record_args(artifacts.record),
      artifacts.capture_dir, &session, options);
  EXPECT_EQ(result, PC_ERR_NOT_FOUND) << perfcattle::last_error();
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);
  EXPECT_EQ(session.id, 0u);
  EXPECT_EQ(session.pid, 0u);
  EXPECT_FALSE(std::filesystem::exists(artifacts.record));
}

TEST(TargetProcess, LaunchFailsCleanlyWhenHookDllIsInvalid) {
  TempArtifacts artifacts;
  std::filesystem::path bad_dll = unique_temp_path(L"perfcattle_bad_hook");
  bad_dll += L".dll";
  {
    std::ofstream out(bad_dll, std::ios::binary | std::ios::trunc);
    ASSERT_TRUE(out.good());
    out << "this is not a valid DLL";
  }

  TargetLaunchOptions options = fast_options(1000);
  options.hook_dll = bad_dll;
  TargetSession session;
  const int result = perfcattle::launch_d3d11_target(
      helper_exe_path().wstring(), record_args(artifacts.record),
      artifacts.capture_dir, &session, options);
  EXPECT_NE(result, PC_OK);
  const std::string error = perfcattle::last_error();
  EXPECT_NE(error.find("inject"), std::string::npos) << error;
  EXPECT_EQ(session.process, nullptr);
  EXPECT_EQ(session.control_pipe, nullptr);
  EXPECT_EQ(session.id, 0u);
  EXPECT_EQ(session.pid, 0u);

  const HelperRecord record = read_record(artifacts.record);
  if (record.exists) {
    EXPECT_TRUE(process_terminated(record.pid));
  }
  std::error_code ec;
  std::filesystem::remove(bad_dll, ec);
}

TEST(TargetProcessAbi, StartCaptureRejectsInvalidHookDllOption) {
  const std::string exe = helper_exe_path().string();
  const char* invalid_options[] = {
      "{\"hook_dll\": 5}",
      "{\"hook_dll\": []}",
      "{\"hook_dll\": null}",
  };
  for (const char* options : invalid_options) {
    uint32_t session_id = 777;
    EXPECT_EQ(pc_gpu_start_capture(exe.c_str(), "", "out_dir", options,
                                   &session_id),
              PC_ERR_INVALID_ARGUMENT)
        << options;
    EXPECT_NE(std::string(pc_gpu_last_error()).find("options"),
              std::string::npos)
        << pc_gpu_last_error();
    EXPECT_EQ(session_id, 0u) << options;
  }

  std::filesystem::path missing = unique_temp_path(L"perfcattle_abi_hook");
  missing += L".dll";
  std::error_code ec;
  std::filesystem::remove(missing, ec);
  const std::string options =
      "{\"hook_dll\": \"" + missing.generic_string() + "\"}";
  uint32_t session_id = 777;
  EXPECT_EQ(pc_gpu_start_capture(exe.c_str(), "", "out_dir", options.c_str(),
                                 &session_id),
            PC_ERR_NOT_FOUND);
  EXPECT_FALSE(std::string(pc_gpu_last_error()).empty());
  EXPECT_EQ(session_id, 0u);
}
