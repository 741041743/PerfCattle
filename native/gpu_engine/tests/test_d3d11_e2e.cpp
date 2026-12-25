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

#include <atomic>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <system_error>
#include <vector>
#include <chrono>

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

std::vector<uint8_t> read_binary_file(const std::filesystem::path& path) {
  std::ifstream in(path, std::ios::binary);
  if (!in.is_open()) {
    return {};
  }
  return std::vector<uint8_t>((std::istreambuf_iterator<char>(in)),
                              std::istreambuf_iterator<char>());
}

bool near_u8(uint8_t actual, int expected, int tolerance = 3) {
  return std::abs(static_cast<int>(actual) - expected) <= tolerance;
}

std::string pixel_text(const std::vector<uint8_t>& pixels, uint32_t width,
                       uint32_t x, uint32_t y) {
  const size_t offset = (static_cast<size_t>(y) * width + x) * 4u;
  if (offset + 4u > pixels.size()) {
    return "<out of range>";
  }
  return "(" + std::to_string(pixels[offset]) + "," +
         std::to_string(pixels[offset + 1]) + "," +
         std::to_string(pixels[offset + 2]) + "," +
         std::to_string(pixels[offset + 3]) + ")";
}

void expect_thumbnail_pixels(const std::vector<uint8_t>& pixels, uint32_t width,
                             uint32_t height, const char* context) {
  ASSERT_EQ(pixels.size(), static_cast<size_t>(width) * height * 4u)
      << context;
  // d3d11_triangle clears to (0.1, 0.2, 0.3, 1.0) and draws an orange
  // (1.0, 0.25, 0.1, 1.0) triangle over the center.
  const size_t corner_offset = 0;
  EXPECT_TRUE(near_u8(pixels[corner_offset + 0], 26) &&
              near_u8(pixels[corner_offset + 1], 51) &&
              near_u8(pixels[corner_offset + 2], 77) &&
              pixels[corner_offset + 3] == 255)
      << context << " corner=" << pixel_text(pixels, width, 0, 0);
  const uint32_t center_x = width / 2u;
  const uint32_t center_y = height / 2u;
  const size_t center_offset =
      (static_cast<size_t>(center_y) * width + center_x) * 4u;
  EXPECT_TRUE(near_u8(pixels[center_offset + 0], 255) &&
              near_u8(pixels[center_offset + 1], 64) &&
              near_u8(pixels[center_offset + 2], 26) &&
              pixels[center_offset + 3] == 255)
      << context
      << " center=" << pixel_text(pixels, width, center_x, center_y);
}

std::wstring quote_arg(const std::filesystem::path& path) {
  return L"\"" + path.wstring() + L"\"";
}

int64_t elapsed_ms(std::chrono::steady_clock::time_point start) {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::steady_clock::now() - start)
      .count();
}

uint32_t read_pid_file(const std::filesystem::path& path) {
  const std::string text = read_text_file(path);
  if (text.empty()) {
    return 0;
  }
  return static_cast<uint32_t>(std::strtoul(text.c_str(), nullptr, 10));
}

bool process_terminated(uint32_t pid, DWORD timeout_ms) {
  if (pid == 0) {
    return true;
  }
  HANDLE process = OpenProcess(SYNCHRONIZE, FALSE, pid);
  if (process == nullptr) {
    return true;
  }
  const DWORD wait = WaitForSingleObject(process, timeout_ms);
  CloseHandle(process);
  return wait == WAIT_OBJECT_0;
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
                                const std::string& kind,
                                const char* stage = nullptr) {
  for (const ResourceRecord& resource : doc.resources) {
    if (resource.kind != kind) {
      continue;
    }
    if (stage != nullptr) {
      if (!resource.details.contains("stage") ||
          resource.details.at("stage").get<std::string>() != stage) {
        continue;
      }
    }
    return &resource;
  }
  return nullptr;
}

const ResourceRecord* find_buffer_with_flag(const CaptureDocument& doc,
                                            uint32_t flag) {
  for (const ResourceRecord& resource : doc.resources) {
    if (resource.kind != "buffer") {
      continue;
    }
    if (!resource.details.contains("bind_flags")) {
      continue;
    }
    const uint32_t bind_flags =
        resource.details.at("bind_flags").get<uint32_t>();
    if ((bind_flags & flag) != 0u) {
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

size_t count_resources_of_kind(const CaptureDocument& doc,
                               const std::string& kind) {
  size_t count = 0;
  for (const ResourceRecord& resource : doc.resources) {
    if (resource.kind == kind) {
      ++count;
    }
  }
  return count;
}

class D3D11E2ECapture : public ::testing::Test {
 protected:
  std::filesystem::path capture_dir =
      unique_temp_path(L"perfcattle_d3d11_e2e_capture");
  std::filesystem::path log_path =
      unique_temp_path(L"perfcattle_d3d11_e2e_log");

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

TEST_F(D3D11E2ECapture, CapturesClearDrawPresentFromSyntheticTriangle) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path triangle = dir / L"d3d11_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::wstring command = quote_arg(gpu_capture) + L" --exe " +
                               quote_arg(triangle) + L" --output " +
                               quote_arg(capture_dir) + L" --frames 1";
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
  EXPECT_EQ(doc.api, perfcattle::Api::D3D11);
  EXPECT_FALSE(doc.adapter.description.empty());
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);

  // Events: at least one clear, draw, present in that order.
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

  // Resources: RTV, vertex buffer, index buffer, VS, PS and swapchain.
  const ResourceRecord* rtv = find_kind(doc, "rtv");
  ASSERT_NE(rtv, nullptr) << dump_resources(doc);
  // The internal thumbnail staging texture (and any other internal GPU call)
  // must stay suppressed: only the application's backbuffer texture is
  // recorded and the event stream is exactly clear/draw/present.
  EXPECT_EQ(count_resources_of_kind(doc, "texture2d"), 1u)
      << dump_resources(doc);
  EXPECT_EQ(doc.events.size(), 3u) << dump_events(doc);
  const ResourceRecord* vertex_buffer =
      find_buffer_with_flag(doc, 0x1u /* D3D11_BIND_VERTEX_BUFFER */);
  ASSERT_NE(vertex_buffer, nullptr) << dump_resources(doc);
  const ResourceRecord* index_buffer =
      find_buffer_with_flag(doc, 0x2u /* D3D11_BIND_INDEX_BUFFER */);
  ASSERT_NE(index_buffer, nullptr) << dump_resources(doc);
  const ResourceRecord* vertex_shader = find_kind(doc, "shader", "vertex");
  ASSERT_NE(vertex_shader, nullptr) << dump_resources(doc);
  const ResourceRecord* pixel_shader = find_kind(doc, "shader", "pixel");
  ASSERT_NE(pixel_shader, nullptr) << dump_resources(doc);
  const ResourceRecord* swapchain = find_kind(doc, "swapchain");
  ASSERT_NE(swapchain, nullptr) << dump_resources(doc);
  EXPECT_EQ(swapchain->width, 256u);
  EXPECT_EQ(swapchain->height, 256u);
  EXPECT_EQ(rtv->format, "R8G8B8A8_UNORM");

  // The draw event references the bound resource IDs.
  const EventRecord& draw = doc.events[static_cast<size_t>(draw_index)];
  EXPECT_EQ(draw.name, "DrawIndexed");
  EXPECT_EQ(draw.details.at("index_count").get<uint32_t>(), 3u);
  EXPECT_EQ(draw.details.at("instance_count").get<uint32_t>(), 1u);
  EXPECT_EQ(draw.details.at("vertex_count").get<uint32_t>(), 0u);
  EXPECT_EQ(draw.details.at("vertex_shader").get<uint32_t>(),
            vertex_shader->id);
  EXPECT_EQ(draw.details.at("pixel_shader").get<uint32_t>(), pixel_shader->id);
  EXPECT_EQ(draw.details.at("index_buffer").get<uint32_t>(), index_buffer->id);
  EXPECT_TRUE(contains_id(id_array(draw.details, "vertex_buffers"),
                          vertex_buffer->id))
      << draw.details.dump();
  EXPECT_EQ(id_array(draw.details, "vertex_buffer_strides"),
            (std::vector<uint32_t>{8u}));
  EXPECT_EQ(id_array(draw.details, "vertex_buffer_offsets"),
            (std::vector<uint32_t>{0u}));
  EXPECT_TRUE(
      contains_id(id_array(draw.details, "render_targets"), rtv->id))
      << draw.details.dump();
  const uint32_t layout_id = draw.details.at("input_layout").get<uint32_t>();
  ASSERT_NE(find_by_id(doc, layout_id), nullptr);
  EXPECT_EQ(find_by_id(doc, layout_id)->kind, "input_layout");
  EXPECT_EQ(draw.details.at("depth_stencil").get<uint32_t>(), 0u);
  EXPECT_EQ(draw.details.at("topology").get<std::string>(), "trianglelist");
  EXPECT_TRUE(id_array(draw.details, "shader_resources").empty());
  EXPECT_EQ(draw.details.at("index_format").get<std::string>(), "R16_UINT");

  // Clear event details carry the RTV id and clear color; present references
  // the swapchain id.
  const EventRecord& clear = doc.events[static_cast<size_t>(clear_index)];
  EXPECT_EQ(clear.name, "ClearRenderTargetView");
  EXPECT_EQ(clear.details.at("rtv").get<uint32_t>(), rtv->id);
  ASSERT_TRUE(clear.details.at("color").is_array());
  EXPECT_NEAR(clear.details.at("color")[0].get<float>(), 0.1f, 1e-5f);
  const EventRecord& present =
      doc.events[static_cast<size_t>(present_index)];
  EXPECT_EQ(present.name, "Present");
  EXPECT_EQ(present.details.at("swapchain").get<uint32_t>(), swapchain->id);

  // Resource records include texture metadata and linking information.
  const ResourceRecord* backbuffer = find_kind(doc, "texture2d");
  ASSERT_NE(backbuffer, nullptr) << dump_resources(doc);
  EXPECT_EQ(backbuffer->width, 256u);
  EXPECT_EQ(backbuffer->height, 256u);
  EXPECT_EQ(rtv->details.at("texture_id").get<uint32_t>(), backbuffer->id);

  // Backbuffer thumbnail: metadata in capture.json plus raw RGBA8 pixels from
  // the frame that the completing Present displayed.
  ASSERT_TRUE(doc.thumbnail.has_value())
      << "warnings: " << nlohmann::json(doc.warnings).dump();
  EXPECT_EQ(doc.thumbnail->file, "thumbnail.rgba");
  EXPECT_EQ(doc.thumbnail->format, "rgba8");
  EXPECT_EQ(doc.thumbnail->width, 256u);
  EXPECT_EQ(doc.thumbnail->height, 256u);
  const std::filesystem::path thumbnail_path =
      capture_dir / doc.thumbnail->file;
  ASSERT_TRUE(std::filesystem::is_regular_file(thumbnail_path));
  const std::vector<uint8_t> thumb_pixels = read_binary_file(thumbnail_path);
  expect_thumbnail_pixels(thumb_pixels, doc.thumbnail->width,
                          doc.thumbnail->height, "initial capture");
}

TEST_F(D3D11E2ECapture, CapturesSwapChainCreatedViaDxgiFactoryForD3D11Device) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path triangle = dir / L"d3d11_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  for (const wchar_t* mode : {L"factory", L"getparent"}) {
    SCOPED_TRACE(mode);
    ScopedEnvVar swapchain_mode(L"PERFCATTLE_TEST_SWAPCHAIN_MODE",
                                std::wstring(mode));
    const std::filesystem::path mode_dir = capture_dir / mode;
    const std::filesystem::path mode_log =
        unique_temp_path(L"perfcattle_d3d11_factory_log");
    const std::filesystem::path report_path =
        unique_temp_path(L"perfcattle_d3d11_factory_teardown_report");
    {
      std::error_code ec;
      std::filesystem::remove(report_path, ec);
    }
    // Driver-side teardown verification for the factory path too: keep the
    // target alive long enough to observe hook teardown and verify that the
    // factory/device/swapchain patches were restored.
    ScopedEnvVar stay_alive(L"PERFCATTLE_TEST_STAY_ALIVE_MS", L"8000");
    ScopedEnvVar verify_teardown(L"PERFCATTLE_TEST_VERIFY_TEARDOWN", L"1");
    ScopedEnvVar report_env(L"PERFCATTLE_TEST_TEARDOWN_REPORT",
                            report_path.wstring());
    const std::wstring command = quote_arg(gpu_capture) + L" --exe " +
                                 quote_arg(triangle) + L" --output " +
                                 quote_arg(mode_dir) +
                                 L" --frames 1 --timeout-ms 6000";
    const ProcessResult run =
        run_and_wait(gpu_capture.wstring(), command, mode_log, 60000);
    ASSERT_TRUE(run.launched) << run.output;
    ASSERT_FALSE(run.timed_out)
        << "gpu_capture timed out; output:\n" << run.output;
    ASSERT_EQ(run.exit_code, 0ul) << "gpu_capture output:\n" << run.output;

    const std::string teardown_report = read_text_file(report_path);
    std::error_code remove_report_ec;
    std::filesystem::remove(report_path, remove_report_ec);
    ASSERT_FALSE(teardown_report.empty())
        << "target did not write teardown verification report";
    EXPECT_EQ(teardown_report.rfind("ok", 0), 0u)
        << "teardown report: " << teardown_report;

    CaptureDocument doc;
    ASSERT_NO_THROW(doc = CaptureReader::read(mode_dir))
        << "gpu_capture output:\n"
        << run.output;
    EXPECT_TRUE(doc.complete) << "warnings: "
                              << nlohmann::json(doc.warnings).dump();
    EXPECT_EQ(doc.api, perfcattle::Api::D3D11);
    EXPECT_GE(index_of_kind(doc, "clear"), 0);
    EXPECT_GE(index_of_kind(doc, "draw"), 0);
    EXPECT_GE(index_of_kind(doc, "present"), 0);
    EXPECT_NE(find_kind(doc, "swapchain"), nullptr) << dump_resources(doc);
    EXPECT_EQ(count_resources_of_kind(doc, "texture2d"), 1u)
        << dump_resources(doc);
    EXPECT_EQ(doc.events.size(), 3u) << dump_events(doc);
    ASSERT_TRUE(doc.thumbnail.has_value())
        << mode << " warnings: " << nlohmann::json(doc.warnings).dump();
    EXPECT_EQ(doc.thumbnail->file, "thumbnail.rgba");
    EXPECT_EQ(doc.thumbnail->format, "rgba8");
    EXPECT_EQ(doc.thumbnail->width, 256u);
    EXPECT_EQ(doc.thumbnail->height, 256u);
    const std::vector<uint8_t> thumb_pixels =
        read_binary_file(mode_dir / doc.thumbnail->file);
    expect_thumbnail_pixels(thumb_pixels, doc.thumbnail->width,
                            doc.thumbnail->height,
                            std::wstring(mode) == L"factory"
                                ? "factory mode"
                                : "getparent mode");
    std::error_code ec;
    std::filesystem::remove(mode_log, ec);
  }
}

TEST_F(D3D11E2ECapture, PersistentTargetCliSucceedsOnceCaptureCompletes) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path gpu_capture = dir / L"gpu_capture.exe";
  const std::filesystem::path triangle = dir / L"d3d11_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(gpu_capture)) << gpu_capture.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::filesystem::path pid_path =
      unique_temp_path(L"perfcattle_d3d11_pid");
  {
    std::error_code ec;
    std::filesystem::remove(pid_path, ec);
  }
  // Keep the target alive far longer than the capture takes (and longer than
  // the CLI timeout). The old implementation waited for target exit and would
  // fail; the fixed CLI must return successfully once capture.json is complete
  // and then tear down/terminate the target.
  ScopedEnvVar stay_alive(L"PERFCATTLE_TEST_STAY_ALIVE_MS", L"8000");
  ScopedEnvVar pid_env(L"PERFCATTLE_TEST_PID_FILE", pid_path.wstring());

  const std::wstring command =
      quote_arg(gpu_capture) + L" --exe " + quote_arg(triangle) +
      L" --output " + quote_arg(capture_dir) + L" --frames 1 --timeout-ms 6000";
  const auto start = std::chrono::steady_clock::now();
  const ProcessResult run =
      run_and_wait(gpu_capture.wstring(), command, log_path, 30000);
  const int64_t elapsed = elapsed_ms(start);
  const uint32_t target_pid = read_pid_file(pid_path);
  std::error_code remove_ec;
  std::filesystem::remove(pid_path, remove_ec);

  ASSERT_TRUE(run.launched) << run.output;
  ASSERT_FALSE(run.timed_out) << "gpu_capture timed out; output:\n" << run.output;
  ASSERT_EQ(run.exit_code, 0ul) << "gpu_capture output:\n" << run.output;
  ASSERT_NE(target_pid, 0u) << "target did not record its PID";
  // Returned promptly after capture completion (before the 8 s stay-alive
  // timeout and before the 6 s CLI timeout), rather than waiting for exit.
  EXPECT_LT(elapsed, 6000) << "gpu_capture took " << elapsed << " ms";

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir));
  EXPECT_TRUE(doc.complete) << "warnings: "
                            << nlohmann::json(doc.warnings).dump();
  EXPECT_GE(doc.events.size(), 3u);

  // The CLI tore the session down; a persistent target is terminated.
  EXPECT_TRUE(process_terminated(target_pid, 3000))
      << "target process " << target_pid << " is still alive after CLI exit";
}

TEST_F(D3D11E2ECapture, SecondTriggerAfterCompletedCaptureIsRejected) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path hook_dll = dir / L"perfcattle_gpu_hook.dll";
  const std::filesystem::path triangle = dir / L"d3d11_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(hook_dll)) << hook_dll.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  ScopedEnvVar stay_alive(L"PERFCATTLE_TEST_STAY_ALIVE_MS", L"5000");

  perfcattle::TargetLaunchOptions options;
  options.hook_dll = hook_dll;
  options.handshake_timeout_ms = 5000u;
  perfcattle::TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                triangle.wstring(), L"", capture_dir, &session, options),
            PC_OK)
      << perfcattle::last_error();
  ASSERT_EQ(perfcattle::trigger_target(session, 1u, 5000u), PC_OK)
      << perfcattle::last_error();

  bool complete = false;
  for (int i = 0; i < 500 && !complete; ++i) {
    try {
      const CaptureDocument doc = CaptureReader::read(capture_dir);
      complete = doc.complete;
    } catch (const std::exception&) {
    }
    if (!complete) {
      Sleep(10);
    }
  }
  ASSERT_TRUE(complete) << "capture did not complete before second trigger";

  // Recorder state was cleared at capture end, so a second trigger must be
  // rejected explicitly rather than producing another (empty) capture.
  EXPECT_NE(perfcattle::trigger_target(session, 1u, 5000u), PC_OK);
  EXPECT_NE(std::string(perfcattle::last_error()).find("code 1"),
            std::string::npos)
      << perfcattle::last_error();

  EXPECT_EQ(perfcattle::stop_target(session), PC_OK);
  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir));
  EXPECT_TRUE(doc.complete);
  EXPECT_GE(doc.events.size(), 3u);
}

TEST_F(D3D11E2ECapture, StopTearsDownHooksAndTargetKeepsRendering) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path hook_dll = dir / L"perfcattle_gpu_hook.dll";
  const std::filesystem::path triangle = dir / L"d3d11_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(hook_dll)) << hook_dll.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::filesystem::path report_path =
      unique_temp_path(L"perfcattle_d3d11_teardown_report");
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
  perfcattle::TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                triangle.wstring(), L"", capture_dir, &session, options),
            PC_OK)
      << perfcattle::last_error();
  ASSERT_EQ(perfcattle::trigger_target(session, 100u, 5000u), PC_OK)
      << perfcattle::last_error();

  // Let the target render some frames and enter its stay-alive loop, then ask
  // the controller to Stop while the target is still alive.
  Sleep(700);
  ASSERT_EQ(perfcattle::stop_target(session), PC_OK);

  const std::string report = read_text_file(report_path);
  std::error_code ec;
  std::filesystem::remove(report_path, ec);
  ASSERT_FALSE(report.empty())
      << "target did not write teardown verification report";
  EXPECT_EQ(report.rfind("ok", 0), 0u) << "teardown report: " << report;

  // Stop arrived before all 100 requested frames: capture is finalized as
  // incomplete instead of being lost or left complete.
  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(capture_dir));
  EXPECT_FALSE(doc.complete);
}

TEST_F(D3D11E2ECapture, PipeDisconnectTearsDownHooksAndTargetKeepsRendering) {
  const std::filesystem::path dir = executable_dir();
  const std::filesystem::path hook_dll = dir / L"perfcattle_gpu_hook.dll";
  const std::filesystem::path triangle = dir / L"d3d11_triangle.exe";
  ASSERT_TRUE(std::filesystem::exists(hook_dll)) << hook_dll.string();
  ASSERT_TRUE(std::filesystem::exists(triangle)) << triangle.string();

  const std::filesystem::path report_path =
      unique_temp_path(L"perfcattle_d3d11_disconnect_report");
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
  perfcattle::TargetSession session;
  ASSERT_EQ(perfcattle::launch_d3d11_target(
                triangle.wstring(), L"", capture_dir, &session, options),
            PC_OK)
      << perfcattle::last_error();
  ASSERT_EQ(perfcattle::trigger_target(session, 100u, 5000u), PC_OK)
      << perfcattle::last_error();
  Sleep(700);

  // Simulate the controller disappearing without sending Stop.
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
  EXPECT_FALSE(doc.complete);
}
