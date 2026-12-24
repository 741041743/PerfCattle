#include <gtest/gtest.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "capture_reader.h"
#include "result.h"
#include "target_process.h"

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

namespace {

using perfcattle::CaptureDocument;
using perfcattle::CaptureReader;
using perfcattle::EventRecord;
using perfcattle::ResourceRecord;

class ScopedEnvVar {
 public:
  ScopedEnvVar(const wchar_t* name, const std::wstring& value) : name_(name) {
    const DWORD needed = GetEnvironmentVariableW(name, nullptr, 0);
    if (needed > 0) {
      std::wstring previous(needed, L'\0');
      const DWORD written =
          GetEnvironmentVariableW(name, previous.data(), needed);
      if (written > 0 && written < needed) {
        previous.resize(written);
        had_previous_ = true;
        previous_ = previous;
      }
    }
    SetEnvironmentVariableW(name, value.c_str());
  }
  ~ScopedEnvVar() {
    SetEnvironmentVariableW(name_.c_str(),
                            had_previous_ ? previous_.c_str() : nullptr);
  }
  ScopedEnvVar(const ScopedEnvVar&) = delete;
  ScopedEnvVar& operator=(const ScopedEnvVar&) = delete;

 private:
  std::wstring name_;
  std::wstring previous_;
  bool had_previous_ = false;
};

std::filesystem::path executable_dir() {
  std::vector<wchar_t> buffer(32768);
  const DWORD length =
      GetModuleFileNameW(nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
  EXPECT_GT(length, 0u);
  EXPECT_LT(length, buffer.size());
  return std::filesystem::path(std::wstring(buffer.data(), length)).parent_path();
}

std::filesystem::path unique_temp_path(const wchar_t* prefix) {
  static std::atomic<uint32_t> counter{0};
  const uint32_t index = counter.fetch_add(1);
  return std::filesystem::temp_directory_path() /
         (std::wstring(prefix) + L"_" +
          std::to_wstring(static_cast<unsigned long>(GetCurrentProcessId())) +
          L"_" + std::to_wstring(index));
}

std::string read_text_file(const std::filesystem::path& path) {
  std::ifstream in(path, std::ios::binary);
  if (!in.is_open()) {
    return std::string();
  }
  return std::string((std::istreambuf_iterator<char>(in)),
                     std::istreambuf_iterator<char>());
}

std::wstring quote_arg(const std::filesystem::path& path) {
  return L"\"" + path.wstring() + L"\"";
}

struct ProcessResult {
  DWORD exit_code = 0xFFFFFFFFul;
  bool timed_out = false;
  bool launched = false;
  std::string output;
};

ProcessResult run_and_wait(const std::wstring& application,
                           const std::wstring& command_line,
                           const std::filesystem::path& log_path,
                           DWORD timeout_ms) {
  ProcessResult result;
  SECURITY_ATTRIBUTES security{};
  security.nLength = sizeof(security);
  security.bInheritHandle = TRUE;
  HANDLE log_handle =
      CreateFileW(log_path.c_str(), GENERIC_WRITE,
                  FILE_SHARE_READ | FILE_SHARE_WRITE, &security, CREATE_ALWAYS,
                  FILE_ATTRIBUTE_NORMAL, nullptr);
  if (log_handle == INVALID_HANDLE_VALUE) {
    return result;
  }

  STARTUPINFOW startup{};
  startup.cb = sizeof(startup);
  startup.dwFlags = STARTF_USESTDHANDLES;
  startup.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
  startup.hStdOutput = log_handle;
  startup.hStdError = log_handle;

  PROCESS_INFORMATION process_info{};
  std::vector<wchar_t> mutable_command(command_line.begin(),
                                       command_line.end());
  mutable_command.push_back(L'\0');
  const BOOL created = CreateProcessW(
      application.c_str(), mutable_command.data(), nullptr, nullptr, TRUE, 0,
      nullptr, nullptr, &startup, &process_info);
  CloseHandle(log_handle);
  if (!created) {
    result.output = "CreateProcessW failed: " +
                    std::to_string(static_cast<unsigned long>(GetLastError()));
    return result;
  }
  result.launched = true;

  const DWORD wait = WaitForSingleObject(process_info.hProcess, timeout_ms);
  if (wait == WAIT_TIMEOUT) {
    result.timed_out = true;
    TerminateProcess(process_info.hProcess, 1);
    WaitForSingleObject(process_info.hProcess, 2000);
  } else {
    DWORD exit_code = 0xFFFFFFFFul;
    GetExitCodeProcess(process_info.hProcess, &exit_code);
    result.exit_code = exit_code;
  }
  CloseHandle(process_info.hThread);
  CloseHandle(process_info.hProcess);
  result.output = read_text_file(log_path);
  return result;
}

const ResourceRecord* find_by_id(const CaptureDocument& doc, uint32_t id) {
  for (const ResourceRecord& resource : doc.resources) {
    if (resource.id == id) {
      return &resource;
    }
  }
  return nullptr;
}

const ResourceRecord* find_kind(const CaptureDocument& doc,
                                const std::string& kind) {
  for (const ResourceRecord& resource : doc.resources) {
    if (resource.kind == kind) {
      return &resource;
    }
  }
  return nullptr;
}

std::vector<uint32_t> id_array(const nlohmann::json& details, const char* key) {
  std::vector<uint32_t> ids;
  if (!details.contains(key) || !details.at(key).is_array()) {
    return ids;
  }
  for (const auto& item : details.at(key)) {
    ids.push_back(item.get<uint32_t>());
  }
  return ids;
}

bool contains_id(const std::vector<uint32_t>& ids, uint32_t id) {
  for (uint32_t value : ids) {
    if (value == id) {
      return true;
    }
  }
  return false;
}

std::string dump_resources(const CaptureDocument& doc) {
  nlohmann::json array = nlohmann::json::array();
  for (const ResourceRecord& resource : doc.resources) {
    array.push_back(perfcattle::to_json(resource));
  }
  return array.dump();
}

std::string dump_events(const CaptureDocument& doc) {
  nlohmann::json array = nlohmann::json::array();
  for (const EventRecord& event : doc.events) {
    array.push_back(perfcattle::to_json(event));
  }
  return array.dump();
}

int index_of_kind(const CaptureDocument& doc, const std::string& kind) {
  for (size_t i = 0; i < doc.events.size(); ++i) {
    if (doc.events[i].kind == kind) {
      return static_cast<int>(i);
    }
  }
  return -1;
}

class D3D12E2ECapture : public ::testing::Test {
 protected:
  std::filesystem::path capture_dir =
      unique_temp_path(L"perfcattle_d3d12_e2e_capture");
  std::filesystem::path log_path =
      unique_temp_path(L"perfcattle_d3d12_e2e_log");

  void SetUp() override {
    std::error_code ec;
    std::filesystem::remove_all(capture_dir, ec);
    std::filesystem::remove(log_path, ec);
  }
  void TearDown() override {
    std::error_code ec;
    std::filesystem::remove_all(capture_dir, ec);
    std::filesystem::remove(log_path, ec);
  }
};

}  // namespace

TEST_F(D3D12E2ECapture, CapturesAndReplayExportsFromSyntheticTriangle) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path gpu_replay = dir / L"gpu_replay.exe";
  const std::filesystem::path triangle = dir / L"d3d12_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(gpu_replay)) << gpu_replay.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::wstring command =
      quote_arg(gpu_capture) + L" --exe " + quote_arg(triangle) +
      L" --output " + quote_arg(capture_dir) +
      L" --api d3d12 --frames 1 --timeout-ms 15000";
  const ProcessResult run =
      run_and_wait(gpu_capture.wstring(), command, log_path, 60000);
  ASSERT_TRUE(run.launched) << run.output;
  ASSERT_FALSE(run.timed_out) << "gpu_capture timed out; output:\n" << run.output;
  ASSERT_EQ(run.exit_code, 0ul) << "gpu_capture output:\n" << run.output;

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir))
      << "gpu_capture output:\n"
      << run.output;

  EXPECT_TRUE(doc.complete) << "warnings: "
                            << nlohmann::json(doc.warnings).dump();
  EXPECT_EQ(doc.api, perfcattle::Api::D3D12);
  EXPECT_FALSE(doc.adapter.description.empty());
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);

  // Events: at least one clear, draw and present in that order.
  const int clear_index = index_of_kind(doc, "clear");
  const int draw_index = index_of_kind(doc, "draw");
  const int present_index = index_of_kind(doc, "present");
  ASSERT_GE(clear_index, 0) << dump_events(doc);
  ASSERT_GE(draw_index, 0) << dump_events(doc);
  ASSERT_GE(present_index, 0) << dump_events(doc);
  EXPECT_LT(clear_index, draw_index);
  EXPECT_LT(draw_index, present_index);
  for (size_t i = 1; i < doc.events.size(); ++i) {
    EXPECT_GE(doc.events[i].timestamp_ns, doc.events[i - 1].timestamp_ns);
  }

  // Resources: swapchain, backbuffers, RTVs, command objects, root signature
  // and pipeline state.
  const ResourceRecord* swapchain = find_kind(doc, "swapchain");
  ASSERT_NE(swapchain, nullptr) << dump_resources(doc);
  EXPECT_EQ(swapchain->width, 256u);
  EXPECT_EQ(swapchain->height, 256u);
  EXPECT_EQ(swapchain->format, "R8G8B8A8_UNORM");
  const ResourceRecord* backbuffer = find_kind(doc, "texture2d");
  ASSERT_NE(backbuffer, nullptr) << dump_resources(doc);
  EXPECT_EQ(backbuffer->width, 256u);
  EXPECT_EQ(backbuffer->height, 256u);
  EXPECT_EQ(backbuffer->format, "R8G8B8A8_UNORM");
  const ResourceRecord* rtv = find_kind(doc, "rtv");
  ASSERT_NE(rtv, nullptr) << dump_resources(doc);
  EXPECT_EQ(rtv->details.at("texture_id").get<uint32_t>(), backbuffer->id);
  const ResourceRecord* root_signature = find_kind(doc, "root_signature");
  ASSERT_NE(root_signature, nullptr) << dump_resources(doc);
  const ResourceRecord* pipeline_state = find_kind(doc, "pipeline_state");
  ASSERT_NE(pipeline_state, nullptr) << dump_resources(doc);
  EXPECT_EQ(pipeline_state->details.at("type").get<std::string>(), "graphics");
  EXPECT_EQ(pipeline_state->details.at("root_signature").get<uint32_t>(),
            root_signature->id);
  const ResourceRecord* command_queue = find_kind(doc, "command_queue");
  ASSERT_NE(command_queue, nullptr) << dump_resources(doc);
  const ResourceRecord* command_allocator = find_kind(doc, "command_allocator");
  ASSERT_NE(command_allocator, nullptr) << dump_resources(doc);
  const ResourceRecord* command_list = find_kind(doc, "command_list");
  ASSERT_NE(command_list, nullptr) << dump_resources(doc);
  const ResourceRecord* descriptor_heap = find_kind(doc, "descriptor_heap");
  ASSERT_NE(descriptor_heap, nullptr) << dump_resources(doc);

  // The draw event references the bound RTV, root signature, PSO and list.
  const EventRecord& draw = doc.events[static_cast<size_t>(draw_index)];
  EXPECT_EQ(draw.name, "DrawInstanced");
  EXPECT_EQ(draw.details.at("vertex_count").get<uint32_t>(), 3u);
  EXPECT_EQ(draw.details.at("instance_count").get<uint32_t>(), 1u);
  EXPECT_EQ(draw.details.at("pipeline_state").get<uint32_t>(),
            pipeline_state->id);
  EXPECT_EQ(draw.details.at("root_signature").get<uint32_t>(),
            root_signature->id);
  EXPECT_TRUE(contains_id(id_array(draw.details, "render_targets"), rtv->id))
      << draw.details.dump();
  EXPECT_EQ(draw.details.at("command_list").get<uint32_t>(), command_list->id);
  EXPECT_EQ(draw.details.at("topology").get<std::string>(), "trianglelist");
  const uint32_t bound_command_list =
      draw.details.at("command_list").get<uint32_t>();
  ASSERT_NE(find_by_id(doc, bound_command_list), nullptr);

  // Clear references the RTV and clear color; present references swapchain.
  const EventRecord& clear = doc.events[static_cast<size_t>(clear_index)];
  EXPECT_EQ(clear.name, "ClearRenderTargetView");
  EXPECT_EQ(clear.details.at("rtv").get<uint32_t>(), rtv->id);
  const auto& color = clear.details.at("color");
  ASSERT_TRUE(color.is_array());
  ASSERT_EQ(color.size(), 4u);
  EXPECT_NEAR(color[0].get<float>(), 0.1f, 1e-5f);
  EXPECT_EQ(clear.details.value("num_rects", 0u), 1u);
  const EventRecord& present =
      doc.events[static_cast<size_t>(present_index)];
  EXPECT_EQ(present.name, "Present");
  EXPECT_EQ(present.details.at("swapchain").get<uint32_t>(), swapchain->id);

  // gpu_replay export works for D3D12 captures with the same contract.
  const std::filesystem::path replay_json = capture_dir / L"replay.json";
  const std::wstring replay_command =
      quote_arg(gpu_replay) + L" --input " + quote_arg(capture_dir) +
      L" --json " + quote_arg(replay_json);
  const ProcessResult replay_run =
      run_and_wait(gpu_replay.wstring(), replay_command, log_path, 30000);
  ASSERT_TRUE(replay_run.launched) << replay_run.output;
  ASSERT_FALSE(replay_run.timed_out) << replay_run.output;
  ASSERT_EQ(replay_run.exit_code, 0ul) << "gpu_replay output:\n"
                                       << replay_run.output;
  const std::string replay_text = read_text_file(replay_json);
  ASSERT_FALSE(replay_text.empty());
  nlohmann::json replay_doc;
  ASSERT_NO_THROW(replay_doc = nlohmann::json::parse(replay_text));
  EXPECT_EQ(replay_doc.at("api").get<std::string>(), "d3d12");
  EXPECT_TRUE(replay_doc.at("complete").get<bool>());
  const auto& replay = replay_doc.at("replay");
  EXPECT_FALSE(replay.at("supported").get<bool>());
  EXPECT_EQ(replay.at("summary").at("api").get<std::string>(), "d3d12");
  EXPECT_EQ(replay.at("summary").at("draw_calls").get<uint32_t>(), 1u);
  EXPECT_GE(replay.at("summary").at("events_by_kind").at("present").get<uint32_t>(),
            1u);
  EXPECT_TRUE(replay.at("thumbnail").is_null());
}

TEST_F(D3D12E2ECapture, UnsupportedApiReturnsExplicitError) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path triangle = dir / L"d3d12_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  for (const wchar_t* api : {L"gles", L"vulkan", L"metal"}) {
    const std::filesystem::path out =
        unique_temp_path(L"perfcattle_d3d12_unsupported");
    const std::wstring command =
        quote_arg(gpu_capture) + L" --exe " + quote_arg(triangle) +
        L" --output " + quote_arg(out) + L" --api " + api;
    const ProcessResult run =
        run_and_wait(gpu_capture.wstring(), command, log_path, 15000);
    ASSERT_TRUE(run.launched) << run.output;
    ASSERT_FALSE(run.timed_out) << run.output;
    EXPECT_NE(run.exit_code, 0ul) << run.output;
    EXPECT_NE(run.output.find("unsupported GPU API"), std::string::npos)
        << run.output;
    std::error_code ec;
    std::filesystem::remove_all(out, ec);
  }
}

TEST_F(D3D12E2ECapture, StopTearsDownHooksAndTargetKeepsRendering) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path hook_dll = dir / L"perfcattle_gpu_hook.dll";
  const std::filesystem::path triangle = dir / L"d3d12_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(hook_dll)) << hook_dll.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::filesystem::path report_path =
      unique_temp_path(L"perfcattle_d3d12_teardown_report");
  {
    std::error_code ec;
    std::filesystem::remove(report_path, ec);
  }

  ScopedEnvVar stay_alive(L"PERFCATTLE_TEST_STAY_ALIVE_MS", L"8000");
  ScopedEnvVar verify_teardown(L"PERFCATTLE_TEST_VERIFY_TEARDOWN", L"1");
  ScopedEnvVar report_env(L"PERFCATTLE_TEST_TEARDOWN_REPORT",
                          report_path.wstring());

  perfcattle::TargetLaunchOptions options;
  options.hook_dll = hook_dll;
  options.handshake_timeout_ms = 5000u;
  options.api = "d3d12";
  perfcattle::TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                triangle.wstring(), L"", capture_dir, &session, options),
            PC_OK)
      << perfcattle::last_error();
  ASSERT_EQ(perfcattle::trigger_target(session, 100u, 5000u), PC_OK)
      << perfcattle::last_error();

  Sleep(700);
  ASSERT_EQ(perfcattle::stop_target(session), PC_OK);

  const std::string report = read_text_file(report_path);
  std::error_code ec;
  std::filesystem::remove(report_path, ec);
  ASSERT_FALSE(report.empty())
      << "target did not write teardown verification report";
  EXPECT_EQ(report.rfind("ok", 0), 0u) << "teardown report: " << report;

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir));
  EXPECT_EQ(doc.api, perfcattle::Api::D3D12);
  EXPECT_FALSE(doc.complete);
}

TEST_F(D3D12E2ECapture, PipeDisconnectTearsDownHooksAndTargetExits) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path hook_dll = dir / L"perfcattle_gpu_hook.dll";
  const std::filesystem::path triangle = dir / L"d3d12_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(hook_dll)) << hook_dll.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::filesystem::path report_path =
      unique_temp_path(L"perfcattle_d3d12_disconnect_report");
  {
    std::error_code ec;
    std::filesystem::remove(report_path, ec);
  }

  ScopedEnvVar stay_alive(L"PERFCATTLE_TEST_STAY_ALIVE_MS", L"8000");
  ScopedEnvVar verify_teardown(L"PERFCATTLE_TEST_VERIFY_TEARDOWN", L"1");
  ScopedEnvVar report_env(L"PERFCATTLE_TEST_TEARDOWN_REPORT",
                          report_path.wstring());

  perfcattle::TargetLaunchOptions options;
  options.hook_dll = hook_dll;
  options.handshake_timeout_ms = 5000u;
  options.api = "d3d12";
  perfcattle::TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                triangle.wstring(), L"", capture_dir, &session, options),
            PC_OK)
      << perfcattle::last_error();
  ASSERT_EQ(perfcattle::trigger_target(session, 100u, 5000u), PC_OK)
      << perfcattle::last_error();
  Sleep(700);

  ASSERT_NE(session.control_pipe, nullptr);
  CloseHandle(session.control_pipe);
  session.control_pipe = nullptr;

  const DWORD wait = WaitForSingleObject(session.process, 6000);
  DWORD exit_code = 0xFFFFFFFFul;
  if (wait == WAIT_OBJECT_0) {
    GetExitCodeProcess(session.process, &exit_code);
  }
  perfcattle::close_target_session(session);
  ASSERT_EQ(wait, WAIT_OBJECT_0) << "target did not exit after pipe loss";
  EXPECT_EQ(exit_code, 0ul);

  const std::string report = read_text_file(report_path);
  std::error_code ec;
  std::filesystem::remove(report_path, ec);
  ASSERT_FALSE(report.empty())
      << "target did not write teardown verification report";
  EXPECT_EQ(report.rfind("ok", 0), 0u) << "teardown report: " << report;

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir));
  EXPECT_EQ(doc.api, perfcattle::Api::D3D12);
  EXPECT_FALSE(doc.complete);
}

TEST_F(D3D12E2ECapture, MultiFrameCaptureRecordsIndexedDrawAndDispatch) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path triangle = dir / L"d3d12_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::wstring command =
      quote_arg(gpu_capture) + L" --exe " + quote_arg(triangle) +
      L" --output " + quote_arg(capture_dir) +
      L" --api d3d12 --frames 2 --timeout-ms 15000";
  const ProcessResult run =
      run_and_wait(gpu_capture.wstring(), command, log_path, 60000);
  ASSERT_TRUE(run.launched) << run.output;
  ASSERT_FALSE(run.timed_out) << run.output;
  ASSERT_EQ(run.exit_code, 0ul) << "gpu_capture output:\n" << run.output;

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir))
      << "gpu_capture output:\n"
      << run.output;
  EXPECT_TRUE(doc.complete) << nlohmann::json(doc.warnings).dump();

  bool saw_draw_instanced = false;
  bool saw_draw_indexed = false;
  bool saw_dispatch = false;
  for (const EventRecord& event : doc.events) {
    if (event.kind == "draw" && event.name == "DrawInstanced") {
      saw_draw_instanced = true;
      EXPECT_GT(event.details.at("pipeline_state").get<uint32_t>(), 0u)
          << event.details.dump();
    }
    if (event.kind == "draw" && event.name == "DrawIndexedInstanced") {
      saw_draw_indexed = true;
      EXPECT_EQ(event.details.at("index_count").get<uint32_t>(), 3u);
      EXPECT_EQ(event.details.at("instance_count").get<uint32_t>(), 1u);
      EXPECT_GT(event.details.at("pipeline_state").get<uint32_t>(), 0u)
          << event.details.dump();
    }
    if (event.kind == "dispatch") {
      saw_dispatch = true;
      EXPECT_EQ(event.details.at("thread_group_count_x").get<uint32_t>(), 1u);
      EXPECT_EQ(event.details.at("thread_group_count_y").get<uint32_t>(), 1u);
      EXPECT_EQ(event.details.at("thread_group_count_z").get<uint32_t>(), 1u);
      EXPECT_GT(event.details.at("pipeline_state").get<uint32_t>(), 0u)
          << event.details.dump();
    }
  }
  EXPECT_TRUE(saw_draw_instanced) << dump_events(doc);
  EXPECT_TRUE(saw_draw_indexed) << dump_events(doc);
  EXPECT_TRUE(saw_dispatch) << dump_events(doc);
}

TEST_F(D3D12E2ECapture, ForcedWarpStopTearsDownHooksAndFactoryCleanly) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path hook_dll = dir / L"perfcattle_gpu_hook.dll";
  const std::filesystem::path triangle = dir / L"d3d12_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(hook_dll)) << hook_dll.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::filesystem::path report_path =
      unique_temp_path(L"perfcattle_d3d12_warp_report");
  {
    std::error_code ec;
    std::filesystem::remove(report_path, ec);
  }

  ScopedEnvVar force_warp(L"PERFCATTLE_TEST_FORCE_WARP", L"1");
  ScopedEnvVar stay_alive(L"PERFCATTLE_TEST_STAY_ALIVE_MS", L"8000");
  ScopedEnvVar verify_teardown(L"PERFCATTLE_TEST_VERIFY_TEARDOWN", L"1");
  ScopedEnvVar report_env(L"PERFCATTLE_TEST_TEARDOWN_REPORT",
                          report_path.wstring());

  perfcattle::TargetLaunchOptions options;
  options.hook_dll = hook_dll;
  options.handshake_timeout_ms = 5000u;
  options.api = "d3d12";
  perfcattle::TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                triangle.wstring(), L"", capture_dir, &session, options),
            PC_OK)
      << perfcattle::last_error();
  ASSERT_EQ(perfcattle::trigger_target(session, 100u, 5000u), PC_OK)
      << perfcattle::last_error();

  Sleep(1200);
  ASSERT_EQ(perfcattle::stop_target(session), PC_OK);

  const std::string report = read_text_file(report_path);
  std::error_code ec;
  std::filesystem::remove(report_path, ec);
  ASSERT_FALSE(report.empty())
      << "WARP target did not write teardown verification report";
  EXPECT_EQ(report.rfind("ok", 0), 0u) << "teardown report: " << report;

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir));
  EXPECT_EQ(doc.api, perfcattle::Api::D3D12);
  EXPECT_FALSE(doc.complete);
}

TEST_F(D3D12E2ECapture, D3D12HooksAreNotInstalledForD3d11Target) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path triangle = dir / L"d3d11_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  // Reverse API-isolation: the D3D11 target renders normally under --api
  // d3d12, but only D3D12 hooks are installed, so no capture may be produced.
  const std::wstring command =
      quote_arg(gpu_capture) + L" --exe " + quote_arg(triangle) +
      L" --output " + quote_arg(capture_dir) +
      L" --api d3d12 --frames 1 --timeout-ms 2000";
  const ProcessResult run =
      run_and_wait(gpu_capture.wstring(), command, log_path, 30000);
  ASSERT_TRUE(run.launched) << run.output;
  ASSERT_FALSE(run.timed_out) << run.output;
  EXPECT_NE(run.exit_code, 0ul) << run.output;
  EXPECT_FALSE(std::filesystem::exists(capture_dir / L"capture.json"))
      << "D3D12 hooks were unexpectedly active for a D3D11-only target";
}

TEST_F(D3D12E2ECapture, D3D12HooksAreNotInstalledWhenApiIsD3d11) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path triangle = dir / L"d3d12_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  // The D3D12 target renders and exits normally, but under --api d3d11 only
  // the D3D11 hooks are installed, so no D3D12 capture may be produced.
  const std::wstring command =
      quote_arg(gpu_capture) + L" --exe " + quote_arg(triangle) +
      L" --output " + quote_arg(capture_dir) +
      L" --api d3d11 --frames 1 --timeout-ms 2000";
  const ProcessResult run =
      run_and_wait(gpu_capture.wstring(), command, log_path, 30000);
  ASSERT_TRUE(run.launched) << run.output;
  ASSERT_FALSE(run.timed_out) << run.output;
  EXPECT_NE(run.exit_code, 0ul) << run.output;
  EXPECT_FALSE(std::filesystem::exists(capture_dir / L"capture.json"))
      << "D3D12 hooks were unexpectedly active for --api d3d11";
}
