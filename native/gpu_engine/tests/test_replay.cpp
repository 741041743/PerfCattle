#include <gtest/gtest.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "capture_reader.h"
#include "capture_schema.h"
#include "capture_writer.h"
#include "d3d11_replay.h"
#include "result.h"

#include <nlohmann/json.hpp>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <system_error>
#include <vector>

namespace fs = std::filesystem;
using perfcattle::AdapterInfo;
using perfcattle::Api;
using perfcattle::CaptureDocument;
using perfcattle::CaptureWriter;
using perfcattle::EventRecord;
using perfcattle::FrameInfo;
using perfcattle::ReplayOptions;
using perfcattle::ReplaySummary;
using perfcattle::ResourceRecord;

namespace {

class TempDir {
 public:
  explicit TempDir(const std::string& name) {
    static std::atomic<uint64_t> counter{0};
    const uint64_t sequence = counter.fetch_add(1, std::memory_order_relaxed);
    const uint64_t stamp = static_cast<uint64_t>(
        std::chrono::steady_clock::now().time_since_epoch().count());
    std::error_code ec;
    path_ = fs::temp_directory_path(ec) /
            ("perfcattle_task6_" + name + "_" + std::to_string(stamp) + "_" +
             std::to_string(sequence));
    fs::remove_all(path_, ec);
    fs::create_directories(path_, ec);
    EXPECT_FALSE(ec) << "failed to create temp dir: " << ec.message();
  }

  ~TempDir() {
    std::error_code ec;
    fs::remove_all(path_, ec);
  }

  TempDir(const TempDir&) = delete;
  TempDir& operator=(const TempDir&) = delete;

  const fs::path& path() const { return path_; }

 private:
  fs::path path_;
};

std::string read_file(const fs::path& path) {
  std::ifstream in(path, std::ios::binary);
  if (!in.is_open()) {
    return std::string();
  }
  return std::string((std::istreambuf_iterator<char>(in)),
                     std::istreambuf_iterator<char>());
}

void write_text_file(const fs::path& path, const std::string& text) {
  std::ofstream out(path, std::ios::binary | std::ios::trunc);
  ASSERT_TRUE(out.good());
  out.write(text.data(), static_cast<std::streamsize>(text.size()));
  ASSERT_TRUE(out.good());
}

bool has_warning_containing(const std::vector<std::string>& warnings,
                            const std::string& needle) {
  for (const std::string& warning : warnings) {
    if (warning.find(needle) != std::string::npos) {
      return true;
    }
  }
  return false;
}

const char* kUnsupportedReplayWarning =
    "D3D11 GPU command replay is not supported for capture format v1; "
    "exporting captured events and resources only";
const char* kThumbnailWarning =
    "render-target thumbnail readback is unavailable because capture format v1 "
    "stores no pixel data";

ResourceRecord make_resource(uint32_t id, const std::string& kind,
                             const std::string& name) {
  ResourceRecord resource;
  resource.id = id;
  resource.kind = kind;
  resource.name = name;
  return resource;
}

/* Synthetic capture used for deterministic replay/export tests and for the
 * committed tests/fixtures/gpu_d3d11_expected.json fixture:
 *   7 resources (texture2d 1, rtv 1, buffer 2, shader 2, swapchain 1)
 *   4 events (clear 1, draw 1, dispatch 1, present 1)
 *   frame 7, 1000ns..13345ns -> duration 12345ns
 */
void write_synthetic_capture(const fs::path& dir, bool with_warning = false) {
  CaptureWriter writer;
  ASSERT_TRUE(writer.open(dir, Api::D3D11)) << writer.last_error();
  writer.set_adapter(AdapterInfo{0x10DE, 0x2484, "Synthetic GPU"});
  writer.set_frame(FrameInfo{7, 1000, 13345});

  ResourceRecord texture = make_resource(1, "texture2d", "albedo");
  texture.width = 1920;
  texture.height = 1080;
  texture.depth = 1;
  texture.format = "DXGI_FORMAT_R8G8B8A8_UNORM";
  ASSERT_TRUE(writer.write_resource(texture)) << writer.last_error();

  ResourceRecord rtv = make_resource(2, "rtv", "backbuffer_rtv");
  rtv.width = 1920;
  rtv.height = 1080;
  rtv.format = "DXGI_FORMAT_R8G8B8A8_UNORM";
  ASSERT_TRUE(writer.write_resource(rtv)) << writer.last_error();

  ResourceRecord vertex_buffer = make_resource(3, "buffer", "vertex_buffer");
  vertex_buffer.length = 4096;
  vertex_buffer.stride = 32;
  ASSERT_TRUE(writer.write_resource(vertex_buffer)) << writer.last_error();

  ResourceRecord index_buffer = make_resource(4, "buffer", "index_buffer");
  index_buffer.length = 1024;
  index_buffer.stride = 4;
  ASSERT_TRUE(writer.write_resource(index_buffer)) << writer.last_error();

  ResourceRecord vs = make_resource(5, "shader", "vs_triangle");
  vs.details = {{"stage", "vs"}};
  ASSERT_TRUE(writer.write_resource(vs)) << writer.last_error();

  ResourceRecord ps = make_resource(6, "shader", "ps_triangle");
  ps.details = {{"stage", "ps"}};
  ASSERT_TRUE(writer.write_resource(ps)) << writer.last_error();

  ResourceRecord swapchain = make_resource(7, "swapchain", "backbuffer");
  swapchain.width = 1920;
  swapchain.height = 1080;
  ASSERT_TRUE(writer.write_resource(swapchain)) << writer.last_error();

  EventRecord clear_event;
  clear_event.index = 0;
  clear_event.kind = "clear";
  clear_event.name = "clear rtv";
  clear_event.timestamp_ns = 1500;
  clear_event.details = {{"rtv", 2}, {"color", {0.1, 0.2, 0.3, 1.0}}};
  ASSERT_TRUE(writer.write_event(clear_event)) << writer.last_error();

  EventRecord draw_event;
  draw_event.index = 1;
  draw_event.kind = "draw";
  draw_event.name = "draw indexed";
  draw_event.timestamp_ns = 2000;
  draw_event.details = {{"vertices", 0}, {"indices", 36}, {"instances", 1},
                        {"topology", "triangle_list"}};
  ASSERT_TRUE(writer.write_event(draw_event)) << writer.last_error();

  EventRecord dispatch_event;
  dispatch_event.index = 2;
  dispatch_event.kind = "dispatch";
  dispatch_event.name = "dispatch";
  dispatch_event.timestamp_ns = 2500;
  dispatch_event.details = {{"groups_x", 1}, {"groups_y", 1}, {"groups_z", 1}};
  ASSERT_TRUE(writer.write_event(dispatch_event)) << writer.last_error();

  EventRecord present_event;
  present_event.index = 3;
  present_event.kind = "present";
  present_event.name = "present";
  present_event.timestamp_ns = 3000;
  present_event.details = {{"sync_interval", 1}};
  ASSERT_TRUE(writer.write_event(present_event)) << writer.last_error();

  if (with_warning) {
    ASSERT_TRUE(writer.write_warning("synthetic capture warning"))
        << writer.last_error();
  }
  ASSERT_TRUE(writer.finish(true)) << writer.last_error();
}

std::filesystem::path executable_dir() {
  std::vector<wchar_t> buffer(32768);
  const DWORD length =
      GetModuleFileNameW(nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
  EXPECT_GT(length, 0u);
  EXPECT_LT(length, buffer.size());
  return std::filesystem::path(std::wstring(buffer.data(), length)).parent_path();
}

std::wstring quote_arg(const std::filesystem::path& path) {
  return L"\"" + path.wstring() + L"\"";
}

struct CliResult {
  DWORD exit_code = 0xFFFFFFFFul;
  bool launched = false;
  std::string out;
  std::string err;
};

CliResult run_cli(const fs::path& out_path, const fs::path& err_path,
                  const std::wstring& command_line) {
  CliResult result;
  const fs::path exe = executable_dir() / L"gpu_replay.exe";
  if (!fs::exists(exe)) {
    result.err = "gpu_replay.exe not found: " + exe.string();
    return result;
  }

  SECURITY_ATTRIBUTES security{};
  security.nLength = sizeof(security);
  security.bInheritHandle = TRUE;
  HANDLE out_handle =
      CreateFileW(out_path.c_str(), GENERIC_WRITE,
                  FILE_SHARE_READ | FILE_SHARE_WRITE, &security, CREATE_ALWAYS,
                  FILE_ATTRIBUTE_NORMAL, nullptr);
  HANDLE err_handle =
      CreateFileW(err_path.c_str(), GENERIC_WRITE,
                  FILE_SHARE_READ | FILE_SHARE_WRITE, &security, CREATE_ALWAYS,
                  FILE_ATTRIBUTE_NORMAL, nullptr);
  if (out_handle == INVALID_HANDLE_VALUE ||
      err_handle == INVALID_HANDLE_VALUE) {
    if (out_handle != INVALID_HANDLE_VALUE) CloseHandle(out_handle);
    if (err_handle != INVALID_HANDLE_VALUE) CloseHandle(err_handle);
    result.err = "failed to create CLI log files";
    return result;
  }

  STARTUPINFOW startup{};
  startup.cb = sizeof(startup);
  startup.dwFlags = STARTF_USESTDHANDLES;
  startup.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
  startup.hStdOutput = out_handle;
  startup.hStdError = err_handle;

  PROCESS_INFORMATION process_info{};
  std::vector<wchar_t> mutable_command(command_line.begin(),
                                       command_line.end());
  mutable_command.push_back(L'\0');
  const BOOL created = CreateProcessW(
      exe.c_str(), mutable_command.data(), nullptr, nullptr, TRUE, 0, nullptr,
      nullptr, &startup, &process_info);
  CloseHandle(out_handle);
  CloseHandle(err_handle);
  if (!created) {
    result.err = "CreateProcessW failed: " +
                 std::to_string(static_cast<unsigned long>(GetLastError()));
    return result;
  }
  result.launched = true;
  WaitForSingleObject(process_info.hProcess, 30000);
  DWORD exit_code = 0xFFFFFFFFul;
  GetExitCodeProcess(process_info.hProcess, &exit_code);
  result.exit_code = exit_code;
  CloseHandle(process_info.hThread);
  CloseHandle(process_info.hProcess);
  result.out = read_file(out_path);
  result.err = read_file(err_path);
  return result;
}

}  // namespace

TEST(Replay, SummarizesSyntheticCaptureWithoutClaimingGpuReplay) {
  TempDir dir("replay_summary");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path()));

  ReplaySummary summary;
  const int result =
      perfcattle::replay_capture(dir.path(), ReplayOptions{}, &summary);
  ASSERT_EQ(result, PC_OK) << perfcattle::last_error();

  EXPECT_EQ(summary.api, "d3d11");
  EXPECT_TRUE(summary.complete);
  EXPECT_FALSE(summary.replay_supported);
  EXPECT_EQ(summary.event_count, 4u);
  EXPECT_EQ(summary.events_by_kind.at("clear"), 1u);
  EXPECT_EQ(summary.events_by_kind.at("draw"), 1u);
  EXPECT_EQ(summary.events_by_kind.at("dispatch"), 1u);
  EXPECT_EQ(summary.events_by_kind.at("present"), 1u);
  EXPECT_EQ(summary.events_by_kind.size(), 4u);
  EXPECT_EQ(summary.resource_count, 7u);
  EXPECT_EQ(summary.resources_by_kind.at("texture2d"), 1u);
  EXPECT_EQ(summary.resources_by_kind.at("rtv"), 1u);
  EXPECT_EQ(summary.resources_by_kind.at("buffer"), 2u);
  EXPECT_EQ(summary.resources_by_kind.at("shader"), 2u);
  EXPECT_EQ(summary.resources_by_kind.at("swapchain"), 1u);
  EXPECT_EQ(summary.resources_by_kind.size(), 5u);
  EXPECT_EQ(summary.draw_calls, 1u);
  EXPECT_EQ(summary.dispatches, 1u);
  EXPECT_EQ(summary.frame_duration_ns, 12345u);
  EXPECT_EQ(summary.warning_count, 0u);

  ASSERT_EQ(summary.warnings.size(), 1u);
  EXPECT_EQ(summary.warnings[0], kUnsupportedReplayWarning);
  ASSERT_FALSE(summary.unsupported.empty());
  EXPECT_TRUE(has_warning_containing(summary.unsupported, "gpu_command_replay"));
  EXPECT_TRUE(has_warning_containing(summary.unsupported, "thumbnail"));
}

TEST(Replay, CountsOriginalCaptureWarnings) {
  TempDir dir("capture_warnings");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path(), true));

  ReplaySummary summary;
  ASSERT_EQ(perfcattle::replay_capture(dir.path(), ReplayOptions{}, &summary),
            PC_OK);
  EXPECT_EQ(summary.warning_count, 1u);
  EXPECT_EQ(summary.events_by_kind.at("draw"), 1u);
}

TEST(Replay, ThumbnailRequestWarnsInsteadOfFabricatingPixels) {
  TempDir dir("thumbnail_warning");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path()));

  ReplayOptions options;
  options.include_thumbnail = true;
  ReplaySummary summary;
  ASSERT_EQ(perfcattle::replay_capture(dir.path(), options, &summary), PC_OK);
  ASSERT_EQ(summary.warnings.size(), 2u);
  EXPECT_EQ(summary.warnings[0], kUnsupportedReplayWarning);
  EXPECT_EQ(summary.warnings[1], kThumbnailWarning);
}

TEST(Replay, RejectsInvalidCapturesAndNullOutput) {
  TempDir dir("invalid");
  ReplaySummary summary;
  EXPECT_EQ(perfcattle::replay_capture(dir.path() / "missing", ReplayOptions{},
                                       &summary),
            PC_ERR_NOT_FOUND);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
  EXPECT_EQ(perfcattle::replay_capture(dir.path(), ReplayOptions{}, nullptr),
            PC_ERR_INVALID_ARGUMENT);

  const fs::path bad = dir.path() / "bad_capture";
  fs::create_directories(bad);
  write_text_file(bad / "capture.pccap", "BADMAGIC-not-a-capture");
  EXPECT_EQ(perfcattle::replay_capture(bad, ReplayOptions{}, &summary),
            PC_ERR_INVALID_ARGUMENT);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
}

TEST(ReplayExport, PreservesCaptureDocumentAndAddsReplaySection) {
  TempDir dir("export_roundtrip");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path()));
  const fs::path out_path = dir.path() / "exported" / "capture_replay.json";

  ASSERT_EQ(
      perfcattle::export_capture_json(dir.path(), out_path), PC_OK)
      << perfcattle::last_error();
  ASSERT_TRUE(fs::exists(out_path));

  nlohmann::json exported;
  ASSERT_NO_THROW(exported = nlohmann::json::parse(read_file(out_path)));
  ASSERT_TRUE(exported.is_object());

  const nlohmann::json sidecar =
      nlohmann::json::parse(read_file(dir.path() / "capture.json"));
  for (const char* field :
       {"format", "format_version", "api", "adapter", "frame", "resources",
        "events", "warnings", "complete"}) {
    ASSERT_TRUE(exported.contains(field)) << "missing " << field;
    EXPECT_EQ(exported.at(field), sidecar.at(field)) << field;
  }

  ASSERT_TRUE(exported.contains("replay"));
  const nlohmann::json& replay = exported.at("replay");
  EXPECT_EQ(replay.at("supported"), false);
  EXPECT_TRUE(replay.at("thumbnail").is_null());
  ASSERT_TRUE(replay.at("warnings").is_array());
  ASSERT_EQ(replay.at("warnings").size(), 1u);
  EXPECT_EQ(replay.at("warnings")[0], kUnsupportedReplayWarning);
  ASSERT_TRUE(replay.at("unsupported").is_array());
  EXPECT_FALSE(replay.at("unsupported").empty());

  const nlohmann::json& summary = replay.at("summary");
  EXPECT_EQ(summary.at("api"), "d3d11");
  EXPECT_EQ(summary.at("complete"), true);
  EXPECT_EQ(summary.at("event_count"), 4);
  EXPECT_EQ(summary.at("events_by_kind"),
            nlohmann::json({{"clear", 1}, {"draw", 1}, {"dispatch", 1},
                            {"present", 1}}));
  EXPECT_EQ(summary.at("resource_count"), 7);
  EXPECT_EQ(summary.at("resources_by_kind"),
            nlohmann::json({{"texture2d", 1}, {"rtv", 1}, {"buffer", 2},
                            {"shader", 2}, {"swapchain", 1}}));
  EXPECT_EQ(summary.at("draw_calls"), 1);
  EXPECT_EQ(summary.at("dispatches"), 1);
  EXPECT_EQ(summary.at("frame_duration_ns"), 12345);
  EXPECT_EQ(summary.at("warning_count"), 0);

  // The exported document remains a valid capture document on its own: the
  // extra top-level "replay" object is ignored by the capture schema.
  const CaptureDocument reparsed = perfcattle::document_from_json(exported);
  EXPECT_TRUE(reparsed.complete);
  EXPECT_EQ(reparsed.resources.size(), 7u);
  EXPECT_EQ(reparsed.events.size(), 4u);
}

TEST(ReplayExport, OverwritesExistingOutputAndCreatesParentDirectories) {
  TempDir dir("export_overwrite");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path()));
  const fs::path out_path = dir.path() / "a" / "b" / "out.json";
  fs::create_directories(out_path.parent_path());
  write_text_file(out_path, "stale content");

  ASSERT_EQ(perfcattle::export_capture_json(dir.path(), out_path), PC_OK)
      << perfcattle::last_error();
  nlohmann::json exported;
  ASSERT_NO_THROW(exported = nlohmann::json::parse(read_file(out_path)));
  EXPECT_EQ(exported.at("api"), "d3d11");
  EXPECT_TRUE(exported.contains("replay"));
}

TEST(ReplayExport, FailsDuringReplacePreservesExistingOutputAndCleansTemp) {
  TempDir dir("export_replace_failure");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path() / "capture"));
  // A directory at the output path cannot be replaced by a regular file, so
  // MoveFileExW fails after the temp file has been written.
  const fs::path blocking_output = dir.path() / "blocked.json";
  ASSERT_TRUE(fs::create_directories(blocking_output));

  EXPECT_EQ(
      perfcattle::export_capture_json(dir.path() / "capture", blocking_output),
      PC_ERR_IO);
  EXPECT_FALSE(std::string(perfcattle::last_error()).empty());
  EXPECT_TRUE(fs::is_directory(blocking_output));
  fs::path temp_path = blocking_output;
  temp_path += ".tmp";
  EXPECT_FALSE(fs::exists(temp_path));
}

TEST(ReplayExport, ReportsClearErrorWhenParentPathIsFile) {
  TempDir dir("export_parent_file");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path() / "capture"));
  const fs::path parent_file = dir.path() / "not_a_directory";
  ASSERT_NO_FATAL_FAILURE(write_text_file(parent_file, "file content"));
  const fs::path out_path = parent_file / "out.json";

  EXPECT_EQ(perfcattle::export_capture_json(dir.path() / "capture", out_path),
            PC_ERR_IO);
  const std::string error = perfcattle::last_error();
  EXPECT_FALSE(error.empty());
  EXPECT_NE(error.find("not_a_directory"), std::string::npos) << error;
  EXPECT_EQ(read_file(parent_file), "file content");
}

TEST(ReplayExport, WarningCountStaysInSyncWithTopLevelWarnings) {
  TempDir dir("export_warnings");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path(), true));
  const fs::path out_path = dir.path() / "out.json";

  ASSERT_EQ(perfcattle::export_capture_json(dir.path(), out_path), PC_OK)
      << perfcattle::last_error();
  nlohmann::json exported;
  ASSERT_NO_THROW(exported = nlohmann::json::parse(read_file(out_path)));

  ASSERT_TRUE(exported.at("warnings").is_array());
  ASSERT_EQ(exported.at("warnings").size(), 1u);
  EXPECT_EQ(exported.at("warnings")[0], "synthetic capture warning");

  const nlohmann::json& replay = exported.at("replay");
  EXPECT_EQ(replay.at("summary").at("warning_count"), 1);
  ASSERT_EQ(replay.at("warnings").size(), 1u);
  EXPECT_EQ(replay.at("warnings")[0], kUnsupportedReplayWarning);

  ReplaySummary summary;
  ASSERT_EQ(perfcattle::replay_capture(dir.path(), ReplayOptions{}, &summary),
            PC_OK);
  EXPECT_EQ(summary.warning_count, exported.at("warnings").size());
}

TEST(ReplayExport, FailsCleanlyWithoutPartialOutput) {
  TempDir dir("export_failure");
  const fs::path out_path = dir.path() / "out.json";

  EXPECT_EQ(perfcattle::export_capture_json(dir.path() / "missing", out_path),
            PC_ERR_NOT_FOUND);
  EXPECT_FALSE(fs::exists(out_path));

  const fs::path bad = dir.path() / "bad_capture";
  fs::create_directories(bad);
  write_text_file(bad / "capture.pccap", "BADMAGIC-not-a-capture");
  write_text_file(bad / "capture.json", "{not valid json");
  EXPECT_EQ(perfcattle::export_capture_json(bad, out_path),
            PC_ERR_INVALID_ARGUMENT);
  EXPECT_FALSE(fs::exists(out_path));

  // A pre-existing output file is left untouched when export fails.
  write_text_file(out_path, "previous export");
  EXPECT_EQ(perfcattle::export_capture_json(bad, out_path),
            PC_ERR_INVALID_ARGUMENT);
  EXPECT_EQ(read_file(out_path), "previous export");

  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path() / "valid"));
  EXPECT_EQ(perfcattle::export_capture_json(dir.path() / "valid", fs::path()),
            PC_ERR_INVALID_ARGUMENT);
}

TEST(ReplayExport, CliExportsCaptureAndPrintsSummary) {
  TempDir dir("cli");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path() / "capture"));
  const fs::path out_json = dir.path() / "out" / "export.json";

  const std::wstring command =
      quote_arg(executable_dir() / L"gpu_replay.exe") + L" --input " +
      quote_arg(dir.path() / "capture") + L" --json " + quote_arg(out_json);
  const CliResult result =
      run_cli(dir.path() / "stdout.txt", dir.path() / "stderr.txt", command);
  ASSERT_TRUE(result.launched) << result.err;
  EXPECT_EQ(result.exit_code, 0u) << "stderr: " << result.err;
  EXPECT_EQ(result.err, "");

  nlohmann::json stdout_json;
  ASSERT_NO_THROW(stdout_json = nlohmann::json::parse(result.out))
      << result.out;
  EXPECT_EQ(stdout_json.at("json"), out_json.string());
  EXPECT_EQ(stdout_json.at("complete"), true);
  EXPECT_EQ(stdout_json.at("events"), 4);
  EXPECT_EQ(stdout_json.at("replay_supported"), false);

  ASSERT_TRUE(fs::exists(out_json));
  nlohmann::json exported;
  ASSERT_NO_THROW(exported = nlohmann::json::parse(read_file(out_json)));
  EXPECT_EQ(perfcattle::document_from_json(exported).events.size(), 4u);
  EXPECT_EQ(exported.at("replay").at("supported"), false);
  EXPECT_TRUE(exported.at("replay").at("thumbnail").is_null());
}

TEST(ReplayExport, CliInputOnlyPrintsSummary) {
  TempDir dir("cli_input_only");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path() / "capture"));

  const std::wstring command =
      quote_arg(executable_dir() / L"gpu_replay.exe") + L" --input " +
      quote_arg(dir.path() / "capture");
  const CliResult result =
      run_cli(dir.path() / "stdout.txt", dir.path() / "stderr.txt", command);
  ASSERT_TRUE(result.launched) << result.err;
  EXPECT_EQ(result.exit_code, 0u) << "stderr: " << result.err;
  nlohmann::json stdout_json;
  ASSERT_NO_THROW(stdout_json = nlohmann::json::parse(result.out))
      << result.out;
  EXPECT_EQ(stdout_json.at("complete"), true);
  EXPECT_EQ(stdout_json.at("events"), 4);
  EXPECT_EQ(stdout_json.at("replay_supported"), false);
  EXPECT_FALSE(stdout_json.contains("json"));
}

TEST(ReplayExport, CliRejectsMissingValuesAndInvalidCapture) {
  TempDir dir("cli_errors");

  CliResult missing_value = run_cli(
      dir.path() / "o1.txt", dir.path() / "e1.txt",
      quote_arg(executable_dir() / L"gpu_replay.exe") + L" --input");
  ASSERT_TRUE(missing_value.launched) << missing_value.err;
  EXPECT_NE(missing_value.exit_code, 0u);
  EXPECT_NE(missing_value.err.find("usage:"), std::string::npos) << missing_value.err;
  EXPECT_EQ(missing_value.out, "");

  CliResult bad_input = run_cli(
      dir.path() / "o2.txt", dir.path() / "e2.txt",
      quote_arg(executable_dir() / L"gpu_replay.exe") + L" --input " +
          quote_arg(dir.path() / "missing") + L" --json " +
          quote_arg(dir.path() / "should_not_exist.json"));
  ASSERT_TRUE(bad_input.launched) << bad_input.err;
  EXPECT_NE(bad_input.exit_code, 0u);
  EXPECT_FALSE(bad_input.err.empty());
  EXPECT_FALSE(fs::exists(dir.path() / "should_not_exist.json"));

  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path() / "capture"));
  CliResult empty_json = run_cli(
      dir.path() / "o3.txt", dir.path() / "e3.txt",
      quote_arg(executable_dir() / L"gpu_replay.exe") + L" --input " +
          quote_arg(dir.path() / "capture") + L" --json \"\"");
  ASSERT_TRUE(empty_json.launched) << empty_json.err;
  EXPECT_NE(empty_json.exit_code, 0u);
  EXPECT_NE(empty_json.err.find("empty value for --json"), std::string::npos)
      << empty_json.err;
  EXPECT_NE(empty_json.err.find("usage:"), std::string::npos)
      << empty_json.err;
  EXPECT_EQ(empty_json.out, "");
}

TEST(ReplayExport, GeneratesExpectedFixtureWhenRequested) {
  TempDir dir("fixture_generation");
  ASSERT_NO_FATAL_FAILURE(write_synthetic_capture(dir.path() / "capture"));
  const fs::path out_json = dir.path() / "gpu_d3d11_expected.json";
  ASSERT_EQ(perfcattle::export_capture_json(dir.path() / "capture", out_json),
            PC_OK)
      << perfcattle::last_error();

  const char* fixture_dir = std::getenv("PERFCATTLE_FIXTURE_DIR");
  if (fixture_dir == nullptr || *fixture_dir == '\0') {
    return;
  }
  std::error_code ec;
  fs::create_directories(fixture_dir, ec);
  ASSERT_FALSE(ec) << ec.message();
  fs::copy_file(out_json, fs::path(fixture_dir) / "gpu_d3d11_expected.json",
                fs::copy_options::overwrite_existing, ec);
  ASSERT_FALSE(ec) << ec.message();
}

TEST(Replay, VulkanCaptureExportsWithVulkanSpecificWarning) {
  TempDir dir("vulkan_replay");
  const fs::path capture_dir = dir.path() / "capture";
  {
    CaptureWriter writer;
    ASSERT_TRUE(writer.open(capture_dir, Api::Vulkan)) << writer.last_error();
    writer.set_adapter(AdapterInfo{20803, 1124406273, "Adreno (TM) 750"});
    writer.set_frame(FrameInfo{0, 1000, 9000});
    ASSERT_TRUE(writer.write_resource(make_resource(1, "swapchain", "swapchain")));
    ASSERT_TRUE(writer.write_resource(make_resource(2, "image", "swapchain_image_0")));
    EventRecord draw;
    draw.index = 0;
    draw.kind = "draw";
    draw.name = "Draw";
    draw.timestamp_ns = 2000;
    draw.details = {{"vertex_count", 3}};
    ASSERT_TRUE(writer.write_event(draw));
    EventRecord present;
    present.index = 1;
    present.kind = "present";
    present.name = "QueuePresentKHR";
    present.timestamp_ns = 3000;
    ASSERT_TRUE(writer.write_event(present));
    ASSERT_TRUE(writer.finish(true)) << writer.last_error();
  }

  ReplaySummary summary;
  ASSERT_EQ(perfcattle::replay_capture(capture_dir, ReplayOptions{}, &summary),
            PC_OK)
      << perfcattle::last_error();
  EXPECT_EQ(summary.api, "vulkan");
  EXPECT_TRUE(summary.complete);
  EXPECT_EQ(summary.draw_calls, 1u);
  EXPECT_EQ(summary.event_count, 2u);
  EXPECT_EQ(summary.resource_count, 2u);
  EXPECT_EQ(summary.frame_duration_ns, 8000u);
  ASSERT_EQ(summary.warnings.size(), 1u);
  EXPECT_EQ(
      summary.warnings[0],
      "Vulkan GPU command replay is not supported for capture format v1; "
      "exporting captured events and resources only");

  const fs::path out_json = dir.path() / "vulkan_replay.json";
  ASSERT_EQ(perfcattle::export_capture_json(capture_dir, out_json), PC_OK)
      << perfcattle::last_error();
  nlohmann::json exported;
  ASSERT_NO_THROW(exported = nlohmann::json::parse(read_file(out_json)));
  EXPECT_EQ(exported.at("api"), "vulkan");
  EXPECT_EQ(exported.at("replay").at("summary").at("api"), "vulkan");
  ASSERT_EQ(exported.at("replay").at("warnings").size(), 1u);
  EXPECT_NE(exported.at("replay").at("warnings")[0]
                .get<std::string>()
                .find("Vulkan GPU command replay"),
            std::string::npos);
}

TEST(Replay, GlesCaptureExportsWithGlesSpecificWarning) {
  TempDir dir("gles_replay");
  const fs::path capture_dir = dir.path() / "capture";
  {
    CaptureWriter writer;
    ASSERT_TRUE(writer.open(capture_dir, Api::GLES)) << writer.last_error();
    writer.set_adapter(AdapterInfo{0, 0, "Qualcomm | Adreno | OpenGL ES 3.2"});
    writer.set_frame(FrameInfo{0, 1000, 9000});
    ASSERT_TRUE(writer.write_resource(make_resource(1, "egl_surface", "egl_surface")));
    ASSERT_TRUE(writer.write_resource(make_resource(2, "buffer", "buffer_1")));
    EventRecord clear;
    clear.index = 0;
    clear.kind = "clear";
    clear.name = "glClear";
    clear.timestamp_ns = 2000;
    clear.details = {{"mask", 16384}};
    ASSERT_TRUE(writer.write_event(clear));
    EventRecord draw;
    draw.index = 1;
    draw.kind = "draw";
    draw.name = "glDrawArrays";
    draw.timestamp_ns = 3000;
    draw.details = {{"count", 3}};
    ASSERT_TRUE(writer.write_event(draw));
    EventRecord present;
    present.index = 2;
    present.kind = "present";
    present.name = "eglSwapBuffers";
    present.timestamp_ns = 4000;
    ASSERT_TRUE(writer.write_event(present));
    ASSERT_TRUE(writer.finish(true)) << writer.last_error();
  }

  ReplaySummary summary;
  ASSERT_EQ(perfcattle::replay_capture(capture_dir, ReplayOptions{}, &summary),
            PC_OK)
      << perfcattle::last_error();
  EXPECT_EQ(summary.api, "gles");
  EXPECT_TRUE(summary.complete);
  EXPECT_EQ(summary.draw_calls, 1u);
  EXPECT_EQ(summary.event_count, 3u);
  EXPECT_EQ(summary.resource_count, 2u);
  EXPECT_EQ(summary.frame_duration_ns, 8000u);
  ASSERT_EQ(summary.warnings.size(), 1u);
  EXPECT_EQ(
      summary.warnings[0],
      "GLES GPU command replay is not supported for capture format v1; "
      "exporting captured events and resources only");

  const fs::path out_json = dir.path() / "gles_replay.json";
  ASSERT_EQ(perfcattle::export_capture_json(capture_dir, out_json), PC_OK)
      << perfcattle::last_error();
  nlohmann::json exported;
  ASSERT_NO_THROW(exported = nlohmann::json::parse(read_file(out_json)));
  EXPECT_EQ(exported.at("api"), "gles");
  EXPECT_EQ(exported.at("replay").at("summary").at("api"), "gles");
  ASSERT_EQ(exported.at("replay").at("warnings").size(), 1u);
  EXPECT_NE(exported.at("replay").at("warnings")[0]
                .get<std::string>()
                .find("GLES GPU command replay"),
            std::string::npos);
}
