#include <gtest/gtest.h>

#include "android_control.h"
#include "android_deployer.h"
#include "capture_schema.h"
#include "capture_writer.h"

#include <nlohmann/json.hpp>

#include <atomic>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <sstream>
#include <string>
#include <system_error>
#include <vector>

namespace {

using namespace perfcattle;

namespace fs = std::filesystem;

fs::path unique_temp_dir(const char* prefix) {
  static std::atomic<uint32_t> counter{0};
  const uint32_t index = counter.fetch_add(1);
  const uint64_t stamp = static_cast<uint64_t>(
      std::chrono::steady_clock::now().time_since_epoch().count());
  return fs::temp_directory_path() /
         (std::string(prefix) + "_" + std::to_string(stamp) + "_" +
          std::to_string(index));
}

struct TempDir {
  fs::path path = unique_temp_dir("perfcattle_android_cpp");
  TempDir() { fs::create_directories(path); }
  ~TempDir() {
    std::error_code ec;
    fs::remove_all(path, ec);
  }
};

std::string read_file(const fs::path& path) {
  std::ifstream in(path, std::ios::binary);
  return std::string((std::istreambuf_iterator<char>(in)),
                     std::istreambuf_iterator<char>());
}

std::vector<std::string> tokens(const std::string& text) {
  std::istringstream in(text);
  std::vector<std::string> out;
  std::string item;
  while (in >> item) {
    out.push_back(item);
  }
  return out;
}

std::string join(const std::vector<std::string>& args) {
  std::string out;
  for (const std::string& arg : args) {
    if (!out.empty()) out += " ";
    out += arg;
  }
  return out;
}

bool has_command(const std::vector<std::vector<std::string>>& calls,
                 const std::string& needle) {
  for (const auto& call : calls) {
    if (join(call).find(needle) != std::string::npos) {
      return true;
    }
  }
  return false;
}

struct CaptureBytes {
  std::string pccap;
  std::string json;
};

CaptureBytes build_valid_capture() {
  TempDir dir;
  CaptureWriter writer;
  EXPECT_TRUE(writer.open(dir.path, Api::Vulkan)) << writer.last_error();
  writer.set_adapter(AdapterInfo{20803u, 1124406273u, "Adreno (TM) 750"});
  writer.set_frame(FrameInfo{0u, 1000u, 250000u});
  ResourceRecord swapchain;
  swapchain.kind = "swapchain";
  swapchain.name = "swapchain";
  swapchain.width = 2340;
  swapchain.height = 1080;
  swapchain.format = "VK_FORMAT_R8G8B8A8_UNORM";
  EXPECT_TRUE(writer.write_resource(swapchain));
  ResourceRecord image;
  image.kind = "image";
  image.name = "swapchain_image_0";
  EXPECT_TRUE(writer.write_resource(image));
  ResourceRecord buffer;
  buffer.kind = "buffer";
  buffer.name = "buffer";
  buffer.length = 24;
  EXPECT_TRUE(writer.write_resource(buffer));
  ResourceRecord pipeline;
  pipeline.kind = "pipeline";
  pipeline.name = "graphics_pipeline";
  EXPECT_TRUE(writer.write_resource(pipeline));
  EventRecord acquire;
  acquire.index = 0;
  acquire.kind = "acquire";
  acquire.name = "AcquireNextImageKHR";
  acquire.timestamp_ns = 1000;
  EXPECT_TRUE(writer.write_event(acquire));
  EventRecord draw;
  draw.index = 1;
  draw.kind = "draw";
  draw.name = "Draw";
  draw.timestamp_ns = 2000;
  draw.details = {{"vertex_count", 3}};
  EXPECT_TRUE(writer.write_event(draw));
  EventRecord dispatch;
  dispatch.index = 2;
  dispatch.kind = "dispatch";
  dispatch.name = "Dispatch";
  dispatch.timestamp_ns = 2500;
  EXPECT_TRUE(writer.write_event(dispatch));
  EventRecord present;
  present.index = 3;
  present.kind = "present";
  present.name = "QueuePresentKHR";
  present.timestamp_ns = 3000;
  EXPECT_TRUE(writer.write_event(present));
  EXPECT_TRUE(writer.finish(true)) << writer.last_error();
  CaptureBytes bytes;
  bytes.pccap = read_file(dir.path / "capture.pccap");
  bytes.json = read_file(dir.path / "capture.json");
  return bytes;
}

CaptureBytes build_valid_gles_capture() {
  TempDir dir;
  CaptureWriter writer;
  EXPECT_TRUE(writer.open(dir.path, Api::GLES)) << writer.last_error();
  writer.set_adapter(AdapterInfo{0u, 0u, "Qualcomm | Adreno (TM) 750 | OpenGL ES 3.2"});
  writer.set_frame(FrameInfo{0u, 1000u, 250000u});
  ResourceRecord display;
  display.kind = "egl_display";
  display.name = "egl_display";
  EXPECT_TRUE(writer.write_resource(display));
  ResourceRecord surface;
  surface.kind = "egl_surface";
  surface.name = "egl_surface";
  surface.width = 2340;
  surface.height = 1080;
  EXPECT_TRUE(writer.write_resource(surface));
  ResourceRecord context;
  context.kind = "egl_context";
  context.name = "egl_context";
  EXPECT_TRUE(writer.write_resource(context));
  ResourceRecord buffer;
  buffer.kind = "buffer";
  buffer.name = "buffer_1";
  EXPECT_TRUE(writer.write_resource(buffer));
  ResourceRecord program;
  program.kind = "program";
  program.name = "program_3";
  EXPECT_TRUE(writer.write_resource(program));
  EventRecord clear;
  clear.index = 0;
  clear.kind = "clear";
  clear.name = "glClear";
  clear.timestamp_ns = 1000;
  clear.details = {{"mask", 16384u}};
  EXPECT_TRUE(writer.write_event(clear));
  EventRecord draw;
  draw.index = 1;
  draw.kind = "draw";
  draw.name = "glDrawArrays";
  draw.timestamp_ns = 2000;
  draw.details = {{"vertex_count", 3}};
  EXPECT_TRUE(writer.write_event(draw));
  EventRecord present;
  present.index = 2;
  present.kind = "present";
  present.name = "eglSwapBuffers";
  present.timestamp_ns = 3000;
  EXPECT_TRUE(writer.write_event(present));
  EXPECT_TRUE(writer.finish(true)) << writer.last_error();
  CaptureBytes bytes;
  bytes.pccap = read_file(dir.path / "capture.pccap");
  bytes.json = read_file(dir.path / "capture.json");
  return bytes;
}

struct FakeAdb {
  std::string serial = "R5CX21L23NE";
  std::vector<std::pair<std::string, std::string>> devices = {{serial, "device"}};
  std::map<std::string, std::string> props = {
      {"ro.build.version.sdk", "36"},
      {"ro.build.version.release", "16"},
      {"ro.product.cpu.abi", "arm64-v8a"},
      {"ro.product.model", "SM-S9260"},
  };
  std::map<std::string, std::string> settings;
  std::map<std::string, std::string> dynamic_props;
  std::string vkjson =
      R"({"devices":[{"properties":{"deviceName":"Adreno (TM) 750","vendorID":20803.0,"deviceID":1124406273.0}}]})";
  std::string json_text;
  std::string pccap;
  int json_ready_after = 1;
  int json_polls = 0;
  bool install_fail = false;
  bool start_fail = false;
  bool start_error_text = false;
  std::set<std::string> sticky_settings;
  std::set<std::string> sticky_props;
  std::function<std::optional<AndroidCommandResult>(
      const std::vector<std::string>& args, const std::string& joined)>
      override_result;
  std::vector<std::vector<std::string>> calls;

  AndroidCommandResult run(const std::vector<std::string>& args,
                           int timeout_ms) {
    (void)timeout_ms;
    calls.push_back(args);
    const std::string text = join(args);
    if (override_result) {
      const auto custom = override_result(args, text);
      if (custom.has_value()) {
        return *custom;
      }
    }
    AndroidCommandResult result;
    result.launched = true;
    result.exit_code = 0;
    if (args.size() < 2 || args[0] != "adb") {
      result.exit_code = 1;
      result.stderr_data = "not adb";
      return result;
    }
    size_t index = 1;
    if (args[index] == "-s") {
      index += 2;
    }
    if (index >= args.size()) {
      result.exit_code = 1;
      result.stderr_data = "missing verb";
      return result;
    }
    const std::string verb = args[index];
    if (verb == "devices") {
      std::string output = "List of devices attached\n";
      for (const auto& entry : devices) {
        output += entry.first + "\t" + entry.second + "\n";
      }
      result.stdout_data = output;
      return result;
    }
    if (verb == "install") {
      if (install_fail) {
        result.exit_code = 1;
        result.stderr_data = "Failure [INSTALL_FAILED_INVALID_APK]";
      } else {
        result.stdout_data = "Success\n";
      }
      return result;
    }
    if (verb == "exec-out") {
      const std::string command = index + 1 < args.size() ? args[index + 1] : "";
      if (command.find("capture.pccap") != std::string::npos) {
        result.stdout_data = pccap;
      } else if (command.find("capture.json") != std::string::npos) {
        result.stdout_data = json_text;
      } else {
        result.exit_code = 1;
        result.stderr_data = "unsupported exec-out";
      }
      return result;
    }
    if (verb != "shell") {
      result.exit_code = 1;
      result.stderr_data = "unsupported verb " + verb;
      return result;
    }
    const std::string command = index + 1 < args.size() ? args[index + 1] : "";
    const std::vector<std::string> parts = tokens(command);
    if (parts.empty()) {
      result.exit_code = 1;
      result.stderr_data = "empty shell command";
      return result;
    }
    if (parts[0] == "getprop") {
      const std::string name = parts.size() > 1 ? parts[1] : "";
      auto it = dynamic_props.find(name);
      if (it != dynamic_props.end()) {
        result.stdout_data = it->second + "\n";
      } else {
        auto prop_it = props.find(name);
        result.stdout_data =
            (prop_it == props.end() ? std::string() : prop_it->second) + "\n";
      }
      return result;
    }
    if (parts[0] == "setprop") {
      const std::string name = parts.size() > 1 ? parts[1] : "";
      std::string value = parts.size() > 2 ? parts[2] : "";
      if (value == "''" || value == "\"\"") {
        value.clear();
      }
      if (value.empty() && sticky_props.count(name) != 0) {
        dynamic_props[name] = "stale";
        return result;
      }
      dynamic_props[name] = value;
      return result;
    }
    if (parts[0] == "settings" && parts.size() >= 4) {
      if (parts[1] == "put" && parts[2] == "global") {
        settings[parts[3]] = parts.size() > 4 ? parts[4] : "";
        return result;
      }
      if (parts[1] == "delete" && parts[2] == "global") {
        if (sticky_settings.count(parts[3]) == 0) {
          settings.erase(parts[3]);
        }
        return result;
      }
      if (parts[1] == "get" && parts[2] == "global") {
        auto it = settings.find(parts[3]);
        result.stdout_data =
            (it == settings.end() ? std::string("null") : it->second) + "\n";
        return result;
      }
    }
    if (parts[0] == "cmd" && parts.size() >= 3 && parts[1] == "gpu" &&
        parts[2] == "vkjson") {
      if (vkjson.empty()) {
        result.exit_code = 1;
        result.stderr_data = "gpu service unavailable";
      } else {
        result.stdout_data = vkjson;
      }
      return result;
    }
    if (parts[0] == "run-as") {
      if (parts.size() >= 4 && parts[2] == "cat" && parts[3].find("capture.json") != std::string::npos) {
        ++json_polls;
        if (json_polls < json_ready_after) {
          result.exit_code = 1;
          result.stderr_data = "cat: capture.json: No such file or directory";
        } else {
          result.stdout_data = json_text;
        }
      }
      return result;
    }
    if (parts[0] == "am") {
      if (parts.size() >= 2 && parts[1] == "force-stop") {
        return result;
      }
      if (parts.size() >= 2 && parts[1] == "start") {
        if (start_fail) {
          result.exit_code = 1;
          result.stderr_data = "Error: Activity class does not exist";
        } else if (start_error_text) {
          result.stderr_data = "Error: Activity not started";
        } else {
          result.stdout_data =
              "Starting: Intent { cmp=com.perfcattle.vulkantest/android.app.NativeActivity }\n";
        }
        return result;
      }
    }
    result.exit_code = 1;
    result.stderr_data = "unsupported shell command: " + command;
    return result;
  }
};

AndroidAdbController make_controller(std::shared_ptr<FakeAdb> fake) {
  return AndroidAdbController(
      "adb", [fake](const std::vector<std::string>& args, int timeout_ms) {
        return fake->run(args, timeout_ms);
      });
}

bool cleanup_state_cleared(const FakeAdb& fake) {
  for (const char* key : kAndroidGpuDebugSettings) {
    auto it = fake.settings.find(key);
    if (it != fake.settings.end()) return false;
  }
  for (const char* prop : kAndroidCaptureProperties) {
    auto it = fake.dynamic_props.find(prop);
    if (it != fake.dynamic_props.end() && !it->second.empty()) return false;
  }
  return true;
}

}  // namespace

TEST(AndroidControl, CaptureDirectoryAndValidation) {
  EXPECT_EQ(AndroidCaptureDirectory("com.perfcattle.vulkantest"),
            "/data/user/0/com.perfcattle.vulkantest/files/perfcattle");
  EXPECT_TRUE(IsValidAndroidPackage("com.perfcattle.vulkantest"));
  EXPECT_TRUE(IsValidAndroidPackage("com.a_b.c1"));
  EXPECT_FALSE(IsValidAndroidPackage(""));
  EXPECT_FALSE(IsValidAndroidPackage("nodot"));
  EXPECT_FALSE(IsValidAndroidPackage(".leading"));
  EXPECT_FALSE(IsValidAndroidPackage("trailing."));
  EXPECT_FALSE(IsValidAndroidPackage("bad pkg"));
  EXPECT_FALSE(IsValidAndroidPackage("bad;pkg"));
  EXPECT_FALSE(IsValidAndroidPackage("a..b"));
}

TEST(AndroidControl, ParamsAndPlanBuilder) {
  AndroidCapturePlanOptions options;
  options.adb = "adb.exe";
  options.serial = "SERIAL1";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = "C:/apks/layer.apk";
  options.app_apk = "C:/apks/app.apk";
  options.frames = 2;
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(options);

  EXPECT_EQ(plan.remote_dir,
            "/data/user/0/com.perfcattle.vulkantest/files/perfcattle");
  EXPECT_EQ(join(plan.install_layer),
            "adb.exe -s SERIAL1 install -r -t C:/apks/layer.apk");
  EXPECT_EQ(join(plan.install_app),
            "adb.exe -s SERIAL1 install -r -t C:/apks/app.apk");
  EXPECT_EQ(join(plan.mkdir_capture_dir),
            "adb.exe -s SERIAL1 shell run-as com.perfcattle.vulkantest mkdir -p files/perfcattle");
  EXPECT_EQ(join(plan.clear_capture_files),
            "adb.exe -s SERIAL1 shell run-as com.perfcattle.vulkantest rm -f "
            "files/perfcattle/capture.pccap files/perfcattle/capture.json");
  ASSERT_EQ(plan.set_settings.size(), 4u);
  EXPECT_EQ(join(plan.set_settings[0]),
            "adb.exe -s SERIAL1 shell settings put global enable_gpu_debug_layers 1");
  EXPECT_EQ(join(plan.set_settings[1]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_app com.perfcattle.vulkantest");
  EXPECT_EQ(join(plan.set_settings[2]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layers VK_LAYER_perfcattle_capture");
  EXPECT_EQ(join(plan.set_settings[3]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layer_app com.perfcattle.gpulayer");
  ASSERT_EQ(plan.set_properties.size(), 5u);
  EXPECT_EQ(join(plan.set_properties[0]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.capture_dir "
            "/data/user/0/com.perfcattle.vulkantest/files/perfcattle");
  EXPECT_EQ(join(plan.set_properties[1]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.frames 2");
  EXPECT_EQ(join(plan.set_properties[2]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.wait_trigger 0");
  EXPECT_EQ(join(plan.set_properties[3]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger ''");
  EXPECT_EQ(join(plan.set_properties[4]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel ''");
  EXPECT_EQ(join(plan.trigger_capture),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger 1");
  EXPECT_EQ(join(plan.cancel_capture),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel 1");
  EXPECT_EQ(join(plan.force_stop),
            "adb.exe -s SERIAL1 shell am force-stop com.perfcattle.vulkantest");
  EXPECT_EQ(join(plan.start_activity),
            "adb.exe -s SERIAL1 shell am start -n com.perfcattle.vulkantest/android.app.NativeActivity");
  EXPECT_EQ(join(plan.poll_sidecar),
            "adb.exe -s SERIAL1 shell run-as com.perfcattle.vulkantest cat "
            "/data/user/0/com.perfcattle.vulkantest/files/perfcattle/capture.json");
  EXPECT_EQ(join(plan.pull_binary),
            "adb.exe -s SERIAL1 exec-out run-as com.perfcattle.vulkantest cat "
            "/data/user/0/com.perfcattle.vulkantest/files/perfcattle/capture.pccap");
  EXPECT_EQ(join(plan.pull_sidecar),
            "adb.exe -s SERIAL1 exec-out run-as com.perfcattle.vulkantest cat "
            "/data/user/0/com.perfcattle.vulkantest/files/perfcattle/capture.json");

  ASSERT_EQ(plan.snapshot_commands.size(), 9u);
  EXPECT_EQ(join(plan.snapshot_commands[0]),
            "adb.exe -s SERIAL1 shell settings get global enable_gpu_debug_layers");
  EXPECT_EQ(join(plan.snapshot_commands[1]),
            "adb.exe -s SERIAL1 shell settings get global gpu_debug_app");
  EXPECT_EQ(join(plan.snapshot_commands[2]),
            "adb.exe -s SERIAL1 shell settings get global gpu_debug_layers");
  EXPECT_EQ(join(plan.snapshot_commands[3]),
            "adb.exe -s SERIAL1 shell settings get global gpu_debug_layer_app");
  EXPECT_EQ(join(plan.snapshot_commands[4]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.capture_dir");
  EXPECT_EQ(join(plan.snapshot_commands[5]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.frames");
  EXPECT_EQ(join(plan.snapshot_commands[6]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.wait_trigger");
  EXPECT_EQ(join(plan.snapshot_commands[7]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.trigger");
  EXPECT_EQ(join(plan.snapshot_commands[8]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.cancel");
  ASSERT_EQ(plan.snapshot_settings.size(), 4u);
  ASSERT_EQ(plan.snapshot_properties.size(), 5u);

  AndroidDeviceSnapshot snapshot;
  snapshot.captured = true;
  snapshot.settings = {
      {"enable_gpu_debug_layers", "0"},
      {"gpu_debug_app", "com.old.app"},
      {"gpu_debug_layers", "VK_LAYER_OLD"},
      {"gpu_debug_layer_app", "com.old.layer"},
  };
  snapshot.properties = {
      {"debug.perfcattle.capture_dir", "/data/local/tmp/old"},
      {"debug.perfcattle.frames", "9"},
      {"debug.perfcattle.wait_trigger", "0"},
      {"debug.perfcattle.trigger", "0"},
      {"debug.perfcattle.cancel", "0"},
  };
  const auto restore = BuildAndroidRestoreCommands("adb.exe", "SERIAL1",
                                                   "com.perfcattle.vulkantest",
                                                   snapshot);
  ASSERT_EQ(restore.size(), 10u);
  EXPECT_EQ(join(restore[0]),
            "adb.exe -s SERIAL1 shell settings put global enable_gpu_debug_layers 0");
  EXPECT_EQ(join(restore[1]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_app com.old.app");
  EXPECT_EQ(join(restore[2]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layers VK_LAYER_OLD");
  EXPECT_EQ(join(restore[3]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layer_app com.old.layer");
  EXPECT_EQ(join(restore[4]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.capture_dir /data/local/tmp/old");
  EXPECT_EQ(join(restore[5]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.frames 9");
  EXPECT_EQ(join(restore[6]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.wait_trigger 0");
  EXPECT_EQ(join(restore[7]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger 0");
  EXPECT_EQ(join(restore[8]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel 0");
  EXPECT_EQ(join(restore[9]),
            "adb.exe -s SERIAL1 shell am force-stop com.perfcattle.vulkantest");

  AndroidDeviceSnapshot unset_snapshot;
  unset_snapshot.captured = true;
  const auto clear = BuildAndroidRestoreCommands(
      "adb.exe", "SERIAL1", "com.perfcattle.vulkantest", unset_snapshot);
  ASSERT_EQ(clear.size(), 10u);
  EXPECT_EQ(join(clear[0]),
            "adb.exe -s SERIAL1 shell settings delete global enable_gpu_debug_layers");
  EXPECT_EQ(join(clear[2]),
            "adb.exe -s SERIAL1 shell settings delete global gpu_debug_layers");
  EXPECT_EQ(join(clear[4]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.capture_dir ''");
  EXPECT_EQ(join(clear[5]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.frames ''");
  EXPECT_EQ(join(clear[6]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.wait_trigger ''");
  EXPECT_EQ(join(clear[7]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger ''");
  EXPECT_EQ(join(clear[8]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel ''");
  ASSERT_EQ(plan.verify_commands.size(), 9u);
  EXPECT_EQ(join(plan.verify_commands[0]),
            "adb.exe -s SERIAL1 shell settings get global enable_gpu_debug_layers");
  EXPECT_EQ(join(plan.verify_commands[4]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.capture_dir");
  EXPECT_EQ(join(plan.verify_commands[5]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.frames");
  EXPECT_EQ(join(plan.verify_commands[8]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.cancel");
}

TEST(AndroidControl, ParamsCustomOverrides) {
  AndroidCapturePlanOptions options;
  options.adb = "adb";
  options.serial = "S";
  options.package = "com.example.app";
  options.remote_dir = "/data/local/tmp/perfcap";
  options.layer_name = "VK_LAYER_custom";
  options.layer_package = "com.example.layer";
  options.activity = "com.example.Main";
  options.frames = 3;
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(options);
  EXPECT_EQ(join(plan.mkdir_capture_dir),
            "adb -s S shell run-as com.example.app mkdir -p /data/local/tmp/perfcap");
  EXPECT_EQ(join(plan.clear_capture_files),
            "adb -s S shell run-as com.example.app rm -f "
            "/data/local/tmp/perfcap/capture.pccap /data/local/tmp/perfcap/capture.json");
  EXPECT_EQ(join(plan.set_settings[2]),
            "adb -s S shell settings put global gpu_debug_layers VK_LAYER_custom");
  EXPECT_EQ(join(plan.set_settings[3]),
            "adb -s S shell settings put global gpu_debug_layer_app com.example.layer");
  EXPECT_EQ(join(plan.set_properties[0]),
            "adb -s S shell setprop debug.perfcattle.capture_dir /data/local/tmp/perfcap");
  EXPECT_EQ(join(plan.set_properties[1]),
            "adb -s S shell setprop debug.perfcattle.frames 3");
  EXPECT_EQ(join(plan.set_properties[2]),
            "adb -s S shell setprop debug.perfcattle.wait_trigger 0");
  EXPECT_EQ(join(plan.start_activity),
            "adb -s S shell am start -n com.example.app/com.example.Main");
  EXPECT_EQ(join(plan.poll_sidecar),
            "adb -s S shell run-as com.example.app cat /data/local/tmp/perfcap/capture.json");
}

TEST(AndroidControl, QuotesCustomRemoteDirInPlanCommands) {
  AndroidCapturePlanOptions options;
  options.adb = "adb";
  options.serial = "S";
  options.package = "com.example.app";
  options.remote_dir = "/data/local/tmp/perf cap";
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(options);
  EXPECT_EQ(join(plan.mkdir_capture_dir),
            "adb -s S shell run-as com.example.app mkdir -p '/data/local/tmp/perf cap'");
  EXPECT_EQ(join(plan.clear_capture_files),
            "adb -s S shell run-as com.example.app rm -f "
            "'/data/local/tmp/perf cap/capture.pccap' "
            "'/data/local/tmp/perf cap/capture.json'");
  EXPECT_EQ(join(plan.poll_sidecar),
            "adb -s S shell run-as com.example.app cat "
            "'/data/local/tmp/perf cap/capture.json'");
  EXPECT_EQ(join(plan.pull_binary),
            "adb -s S exec-out run-as com.example.app cat "
            "'/data/local/tmp/perf cap/capture.pccap'");
  EXPECT_EQ(join(plan.pull_sidecar),
            "adb -s S exec-out run-as com.example.app cat "
            "'/data/local/tmp/perf cap/capture.json'");
}

TEST(AndroidControl, ParseAdbDevicesAndSelection) {
  const std::string output =
      "List of devices attached\n"
      "R5CX21L23NE\tdevice product:e2qzcx model:SM_S9260 device:e2q\n"
      "OFFLINE123\toffline\n"
      "UNAUTH456\tunauthorized\n"
      "\n";
  const std::vector<AndroidDevice> devices = ParseAdbDevices(output);
  ASSERT_EQ(devices.size(), 3u);
  EXPECT_EQ(devices[0].serial, "R5CX21L23NE");
  EXPECT_EQ(devices[0].state, "device");
  EXPECT_EQ(devices[1].state, "offline");
  EXPECT_EQ(devices[2].state, "unauthorized");

  AndroidDeviceSelection selected = SelectAndroidDevice(devices, "");
  EXPECT_TRUE(selected.ok);
  EXPECT_EQ(selected.serial, "R5CX21L23NE");

  selected = SelectAndroidDevice(devices, "R5CX21L23NE");
  EXPECT_TRUE(selected.ok);

  selected = SelectAndroidDevice(devices, "OFFLINE123");
  EXPECT_FALSE(selected.ok);
  EXPECT_NE(selected.error.find("not online"), std::string::npos);

  selected = SelectAndroidDevice(devices, "MISSING");
  EXPECT_FALSE(selected.ok);
  EXPECT_NE(selected.error.find("not connected"), std::string::npos);

  selected = SelectAndroidDevice({}, "");
  EXPECT_FALSE(selected.ok);
  EXPECT_NE(selected.error.find("no Android device connected"), std::string::npos);

  selected = SelectAndroidDevice({{"A", "device"}, {"B", "device"}}, "");
  EXPECT_FALSE(selected.ok);
  EXPECT_NE(selected.error.find("multiple Android devices"), std::string::npos);

  selected = SelectAndroidDevice({{"A", "offline"}}, "");
  EXPECT_FALSE(selected.ok);
  EXPECT_NE(selected.error.find("no Android device is online"), std::string::npos);
}

TEST(AndroidControl, ParseVulkanProbe) {
  VulkanProbeInfo info = ParseVulkanProbe(
      R"({"devices":[{"properties":{"deviceName":"Adreno (TM) 750","vendorID":20803.0,"deviceID":1124406273.0}}]})");
  EXPECT_TRUE(info.supported);
  EXPECT_EQ(info.device_name, "Adreno (TM) 750");
  EXPECT_EQ(info.vendor_id, 20803u);
  EXPECT_EQ(info.device_id, 1124406273u);

  info = ParseVulkanProbe(R"({"devices":[{"properties":{}}]})");
  EXPECT_TRUE(info.supported);
  EXPECT_EQ(info.device_name, "Vulkan device");

  EXPECT_FALSE(ParseVulkanProbe("").supported);
  EXPECT_FALSE(ParseVulkanProbe("not json").supported);
  EXPECT_FALSE(ParseVulkanProbe(R"({"devices":[]})").supported);
  EXPECT_FALSE(ParseVulkanProbe(R"({"unrelated":true})").supported);
}

TEST(AndroidDeployer, ProbeUsesDevicesPropsAndVkjson) {
  auto fake = std::make_shared<FakeAdb>();
  AndroidAdbController controller = make_controller(fake);
  const AndroidProbeResult probe = controller.Probe();
  EXPECT_TRUE(probe.ok) << probe.error;
  EXPECT_EQ(probe.serial, "R5CX21L23NE");
  EXPECT_EQ(probe.sdk_version, 36);
  EXPECT_EQ(probe.android_version, "16");
  EXPECT_EQ(probe.abi, "arm64-v8a");
  EXPECT_EQ(probe.model, "SM-S9260");
  EXPECT_TRUE(probe.vulkan_supported);
  EXPECT_EQ(probe.vulkan_device, "Adreno (TM) 750");
  EXPECT_EQ(probe.vendor_id, 20803u);
  EXPECT_EQ(probe.device_id, 1124406273u);
  EXPECT_TRUE(has_command(fake->calls, "adb devices"));
  EXPECT_TRUE(has_command(fake->calls, "getprop ro.build.version.sdk"));
  EXPECT_TRUE(has_command(fake->calls, "cmd gpu vkjson"));
}

TEST(AndroidDeployer, ProbeReportsMissingDeviceAndVulkanUnavailable) {
  auto empty = std::make_shared<FakeAdb>();
  empty->devices.clear();
  AndroidProbeResult probe = make_controller(empty).Probe();
  EXPECT_FALSE(probe.ok);
  EXPECT_NE(probe.error.find("no Android device connected"), std::string::npos);

  auto offline = std::make_shared<FakeAdb>();
  offline->devices = {{"R5CX21L23NE", "offline"}};
  probe = make_controller(offline).Probe("R5CX21L23NE");
  EXPECT_FALSE(probe.ok);
  EXPECT_NE(probe.error.find("not online"), std::string::npos);

  auto no_vulkan = std::make_shared<FakeAdb>();
  no_vulkan->vkjson.clear();
  probe = make_controller(no_vulkan).Probe();
  EXPECT_TRUE(probe.ok) << probe.error;
  EXPECT_FALSE(probe.vulkan_supported);

  auto missing_adb = std::make_shared<FakeAdb>();
  missing_adb->override_result = [](const std::vector<std::string>&,
                                    const std::string&) -> std::optional<AndroidCommandResult> {
    AndroidCommandResult failed;
    failed.launched = false;
    failed.stderr_data = "failed to launch process 'adb'";
    return failed;
  };
  probe = make_controller(missing_adb).Probe();
  EXPECT_FALSE(probe.ok);
  EXPECT_NE(probe.error.find("adb devices failed"), std::string::npos);
}

TEST(AndroidDeployer, InstallApkChecksFileAndSuccess) {
  TempDir dir;
  auto fake = std::make_shared<FakeAdb>();
  AndroidAdbController controller = make_controller(fake);
  std::string error;
  EXPECT_FALSE(controller.InstallApk("R5CX21L23NE", (dir.path / "missing.apk").string(), &error));
  EXPECT_NE(error.find("APK not found"), std::string::npos);

  const fs::path apk = dir.path / "layer.apk";
  std::ofstream(apk, std::ios::binary) << "apk";
  EXPECT_TRUE(controller.InstallApk("R5CX21L23NE", apk.string(), &error)) << error;
  EXPECT_TRUE(has_command(fake->calls, "install -r -t " + apk.string()));

  fake->install_fail = true;
  EXPECT_FALSE(controller.InstallApk("R5CX21L23NE", apk.string(), &error));
  EXPECT_NE(error.find("APK install failed"), std::string::npos);
}

TEST(AndroidDeployer, CleanupDeletesSettingsPropsAndVerifies) {
  auto fake = std::make_shared<FakeAdb>();
  for (const char* key : kAndroidGpuDebugSettings) {
    fake->settings[key] = "old";
  }
  for (const char* prop : kAndroidCaptureProperties) {
    fake->dynamic_props[prop] = "old";
  }
  AndroidAdbController controller = make_controller(fake);
  const AndroidCleanupResult cleanup = controller.Cleanup("R5CX21L23NE", "com.perfcattle.vulkantest");
  EXPECT_TRUE(cleanup.ok) << std::string(cleanup.errors.empty() ? "" : cleanup.errors[0]);
  EXPECT_TRUE(cleanup.executed);
  EXPECT_EQ(cleanup.verified_settings.at("gpu_debug_app"), "null");
  EXPECT_EQ(cleanup.verified_properties.at("debug.perfcattle.capture_dir"), "");
  EXPECT_TRUE(cleanup_state_cleared(*fake));
  EXPECT_TRUE(has_command(fake->calls, "settings delete global gpu_debug_layers"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.capture_dir ''"));
  EXPECT_TRUE(has_command(fake->calls, "am force-stop com.perfcattle.vulkantest"));
  EXPECT_TRUE(has_command(fake->calls, "settings get global enable_gpu_debug_layers"));
  EXPECT_TRUE(has_command(fake->calls, "getprop debug.perfcattle.frames"));

  // Idempotent.
  EXPECT_TRUE(controller.Cleanup("R5CX21L23NE", "com.perfcattle.vulkantest").ok);

  // Sticky setting is reported as a verification error.
  auto sticky = std::make_shared<FakeAdb>();
  sticky->settings["gpu_debug_app"] = "com.perfcattle.vulkantest";
  sticky->sticky_settings.insert("gpu_debug_app");
  const AndroidCleanupResult sticky_result =
      make_controller(sticky).Cleanup("R5CX21L23NE", "com.perfcattle.vulkantest");
  EXPECT_FALSE(sticky_result.ok);
  EXPECT_TRUE(sticky_result.executed);
  bool found = false;
  for (const std::string& item : sticky_result.errors) {
    if (item.find("gpu_debug_app") != std::string::npos) found = true;
  }
  EXPECT_TRUE(found);

  // Runner failures are collected and cleanup continues.
  auto failing = std::make_shared<FakeAdb>();
  failing->override_result = [](const std::vector<std::string>& args,
                                const std::string&) -> std::optional<AndroidCommandResult> {
    if (args.size() > 1 && args[1] == "devices") {
      return std::nullopt;
    }
    AndroidCommandResult failed;
    failed.launched = true;
    failed.exit_code = 1;
    failed.stderr_data = "adb disconnected";
    return failed;
  };
  const AndroidCleanupResult broken =
      make_controller(failing).Cleanup("R5CX21L23NE", "com.perfcattle.vulkantest");
  EXPECT_FALSE(broken.ok);
  EXPECT_TRUE(broken.executed);
  EXPECT_FALSE(broken.errors.empty());
  // All delete/prop/force-stop/verify commands were still attempted.
  EXPECT_GT(failing->calls.size(), 10u);
}

TEST(AndroidDeployer, CleanupRestoresPriorValuesWithSnapshot) {
  auto fake = std::make_shared<FakeAdb>();
  fake->settings = {
      {"enable_gpu_debug_layers", "0"},
      {"gpu_debug_app", "com.old.app"},
      {"gpu_debug_layers", "VK_LAYER_OLD"},
      {"gpu_debug_layer_app", "com.old.layer"},
  };
  fake->dynamic_props = {
      {"debug.perfcattle.capture_dir", "/data/local/tmp/old"},
      {"debug.perfcattle.frames", "9"},
  };
  AndroidDeviceSnapshot snapshot;
  snapshot.captured = true;
  snapshot.settings = fake->settings;
  snapshot.properties = fake->dynamic_props;

  // Simulate capture having overwritten the state.
  fake->settings = {
      {"enable_gpu_debug_layers", "1"},
      {"gpu_debug_app", "com.perfcattle.vulkantest"},
      {"gpu_debug_layers", "VK_LAYER_perfcattle_capture"},
      {"gpu_debug_layer_app", "com.perfcattle.gpulayer"},
  };
  fake->dynamic_props = {
      {"debug.perfcattle.capture_dir",
       "/data/user/0/com.perfcattle.vulkantest/files/perfcattle"},
      {"debug.perfcattle.frames", "1"},
  };
  AndroidAdbController controller = make_controller(fake);
  const AndroidCleanupResult cleanup = controller.Cleanup(
      "R5CX21L23NE", "com.perfcattle.vulkantest", &snapshot);
  EXPECT_TRUE(cleanup.ok) << (cleanup.errors.empty() ? "" : cleanup.errors[0]);
  EXPECT_TRUE(cleanup.executed);
  EXPECT_EQ(fake->settings.at("gpu_debug_layers"), "VK_LAYER_OLD");
  EXPECT_EQ(fake->settings.at("gpu_debug_app"), "com.old.app");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.capture_dir"),
            "/data/local/tmp/old");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.frames"), "9");
  EXPECT_EQ(cleanup.verified_settings.at("gpu_debug_layers"), "VK_LAYER_OLD");
  EXPECT_EQ(cleanup.verified_properties.at("debug.perfcattle.frames"), "9");
  EXPECT_TRUE(has_command(fake->calls,
                          "settings put global gpu_debug_layers VK_LAYER_OLD"));
  EXPECT_TRUE(has_command(fake->calls,
                          "setprop debug.perfcattle.frames 9"));
}

TEST(AndroidDeployer, CleanupRejectsInvalidPackageAndReportsRestoreMismatch) {
  auto fake = std::make_shared<FakeAdb>();
  AndroidAdbController controller = make_controller(fake);
  const AndroidCleanupResult invalid =
      controller.Cleanup("R5CX21L23NE", "bad pkg; rm -rf /");
  EXPECT_FALSE(invalid.ok);
  EXPECT_FALSE(invalid.executed);
  EXPECT_FALSE(invalid.errors.empty());
  EXPECT_TRUE(fake->calls.empty());

  auto sticky = std::make_shared<FakeAdb>();
  sticky->settings = {{"gpu_debug_layers", "VK_LAYER_perfcattle_capture"}};
  sticky->override_result = [](const std::vector<std::string>& args,
                               const std::string& joined)
      -> std::optional<AndroidCommandResult> {
    if (joined.find("settings put global gpu_debug_layers") != std::string::npos) {
      AndroidCommandResult result;
      result.launched = true;
      result.exit_code = 0;
      return result;
    }
    return std::nullopt;
  };
  AndroidDeviceSnapshot snapshot;
  snapshot.captured = true;
  snapshot.settings = {{"gpu_debug_layers", "VK_LAYER_OLD"}};
  const AndroidCleanupResult mismatch = make_controller(sticky).Cleanup(
      "R5CX21L23NE", "com.perfcattle.vulkantest", &snapshot);
  EXPECT_FALSE(mismatch.ok);
  bool mentioned = false;
  for (const std::string& item : mismatch.errors) {
    if (item.find("gpu_debug_layers") != std::string::npos) mentioned = true;
  }
  EXPECT_TRUE(mentioned);
}

TEST(AndroidDeployer, CaptureSnapshotsAndRestoresPreexistingState) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  fs::path app = dir.path / "app.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  std::ofstream(app, std::ios::binary) << "app";
  const CaptureBytes bytes = build_valid_capture();

  auto fake = std::make_shared<FakeAdb>();
  fake->pccap = bytes.pccap;
  fake->json_text = bytes.json;
  fake->settings = {
      {"enable_gpu_debug_layers", "0"},
      {"gpu_debug_app", "com.old.app"},
      {"gpu_debug_layers", "VK_LAYER_OLD"},
      {"gpu_debug_layer_app", "com.old.layer"},
  };
  fake->dynamic_props = {
      {"debug.perfcattle.capture_dir", "/data/local/tmp/old"},
      {"debug.perfcattle.frames", "9"},
      {"debug.perfcattle.wait_trigger", "0"},
      {"debug.perfcattle.trigger", "0"},
      {"debug.perfcattle.cancel", "0"},
  };

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.app_apk = app.string();
  const fs::path out_dir = dir.path / "out";
  const fs::path snapshot_path = out_dir / "device-state-snapshot.json";
  options.output_dir = out_dir.string();
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;

  // Prove the snapshot backup exists (with exact prior values) before the
  // first device mutation is issued.
  bool snapshot_before_mutation = false;
  bool snapshot_values_before_mutation = false;
  fake->override_result = [&](const std::vector<std::string>&,
                              const std::string& joined)
      -> std::optional<AndroidCommandResult> {
    if (!snapshot_before_mutation &&
        joined.find("settings put global enable_gpu_debug_layers") !=
            std::string::npos) {
      snapshot_before_mutation = fs::exists(snapshot_path);
      if (snapshot_before_mutation) {
        try {
          const nlohmann::json saved =
              nlohmann::json::parse(read_file(snapshot_path));
          snapshot_values_before_mutation =
              saved["settings"]["enable_gpu_debug_layers"] == "0" &&
              saved["settings"]["gpu_debug_app"] == "com.old.app" &&
              saved["settings"]["gpu_debug_layers"] == "VK_LAYER_OLD" &&
              saved["settings"]["gpu_debug_layer_app"] == "com.old.layer" &&
              saved["properties"]["debug.perfcattle.capture_dir"] ==
                  "/data/local/tmp/old" &&
              saved["properties"]["debug.perfcattle.frames"] == "9";
        } catch (const std::exception&) {
          snapshot_values_before_mutation = false;
        }
      }
    }
    return std::nullopt;
  };

  AndroidCaptureResult result = make_controller(fake).Capture(options);
  EXPECT_TRUE(result.ok) << result.error;
  EXPECT_TRUE(result.complete);
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(result.snapshot.captured);
  EXPECT_EQ(result.snapshot.settings.at("gpu_debug_layers"), "VK_LAYER_OLD");
  EXPECT_EQ(result.snapshot.properties.at("debug.perfcattle.frames"), "9");
  EXPECT_TRUE(snapshot_before_mutation);
  EXPECT_TRUE(snapshot_values_before_mutation);
  EXPECT_EQ(result.snapshot_file, snapshot_path.string());
  EXPECT_TRUE(fs::exists(snapshot_path));
  const nlohmann::json saved_snapshot =
      nlohmann::json::parse(read_file(snapshot_path));
  EXPECT_EQ(saved_snapshot["format"], "perfcattle-device-state-snapshot");
  EXPECT_EQ(saved_snapshot["api"], "vulkan");
  EXPECT_EQ(saved_snapshot["serial"], "R5CX21L23NE");
  EXPECT_EQ(saved_snapshot["settings"]["gpu_debug_layers"], "VK_LAYER_OLD");
  EXPECT_EQ(saved_snapshot["properties"]["debug.perfcattle.frames"], "9");
  EXPECT_EQ(fake->settings.at("enable_gpu_debug_layers"), "0");
  EXPECT_EQ(fake->settings.at("gpu_debug_layers"), "VK_LAYER_OLD");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.capture_dir"),
            "/data/local/tmp/old");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.frames"), "9");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.wait_trigger"), "0");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.trigger"), "0");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.cancel"), "0");
  EXPECT_TRUE(has_command(fake->calls,
                          "settings get global gpu_debug_layers"));
  EXPECT_TRUE(has_command(fake->calls,
                          "settings put global gpu_debug_layers VK_LAYER_OLD"));

  // Timeout still restores pre-existing state and retains the snapshot file.
  auto timeout_fake = std::make_shared<FakeAdb>();
  timeout_fake->settings = fake->settings;
  timeout_fake->dynamic_props = fake->dynamic_props;
  timeout_fake->json_ready_after = 100000;
  timeout_fake->override_result = [](const std::vector<std::string>& args,
                                     const std::string& joined)
      -> std::optional<AndroidCommandResult> {
    if (joined.find("cat /data/user/0/com.perfcattle.vulkantest/files/perfcattle/capture.json") !=
            std::string::npos &&
        joined.find("exec-out") == std::string::npos) {
      AndroidCommandResult missing;
      missing.launched = true;
      missing.exit_code = 1;
      missing.stderr_data = "cat: capture.json: No such file or directory";
      return missing;
    }
    return std::nullopt;
  };
  const fs::path timeout_out = dir.path / "out-timeout";
  const fs::path timeout_snapshot = timeout_out / "device-state-snapshot.json";
  options.output_dir = timeout_out.string();
  options.timeout_seconds = 0.05;
  result = make_controller(timeout_fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("timed out"), std::string::npos) << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_EQ(timeout_fake->settings.at("gpu_debug_layers"), "VK_LAYER_OLD");
  EXPECT_EQ(timeout_fake->dynamic_props.at("debug.perfcattle.frames"), "9");
  EXPECT_EQ(result.snapshot_file, timeout_snapshot.string());
  EXPECT_TRUE(fs::exists(timeout_snapshot));
  const nlohmann::json timeout_saved =
      nlohmann::json::parse(read_file(timeout_snapshot));
  EXPECT_EQ(timeout_saved["settings"]["gpu_debug_layers"], "VK_LAYER_OLD");
  EXPECT_EQ(timeout_saved["properties"]["debug.perfcattle.frames"], "9");
}

TEST(AndroidDeployer, CaptureSnapshotFailureAbortsWithoutMutation) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  auto fake = std::make_shared<FakeAdb>();
  fake->settings = {{"gpu_debug_layers", "VK_LAYER_OLD"}};
  fake->override_result = [](const std::vector<std::string>&,
                             const std::string& joined)
      -> std::optional<AndroidCommandResult> {
    if (joined.find("settings get global gpu_debug_layer_app") !=
        std::string::npos) {
      AndroidCommandResult failed;
      failed.launched = true;
      failed.exit_code = 1;
      failed.stderr_data = "settings get failed";
      return failed;
    }
    return std::nullopt;
  };
  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out").string();
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;
  const AndroidCaptureResult result = make_controller(fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_TRUE(result.snapshot_file.empty());
  EXPECT_NE(result.error.find("snapshot"), std::string::npos) << result.error;
  EXPECT_FALSE(result.cleanup.executed);
  EXPECT_EQ(fake->settings.at("gpu_debug_layers"), "VK_LAYER_OLD");
  EXPECT_FALSE(has_command(fake->calls, "settings put global"));
  EXPECT_FALSE(has_command(fake->calls, "setprop debug.perfcattle"));
}

TEST(AndroidDeployer, CaptureRejectsFramesAboveMaximum) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  auto fake = std::make_shared<FakeAdb>();
  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out").string();
  options.frames = kAndroidMaxFrames + 1;
  const AndroidCaptureResult result = make_controller(fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("frames"), std::string::npos) << result.error;
  EXPECT_TRUE(fake->calls.empty());
}

TEST(AndroidDeployer, CaptureValidatesBeforeWritingArtifacts) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  const CaptureBytes bytes = build_valid_capture();

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;

  auto check_no_output = [&](const fs::path& output) {
    EXPECT_FALSE(fs::exists(output / "capture.pccap"));
    EXPECT_FALSE(fs::exists(output / "capture.json"));
    std::vector<fs::path> leftovers;
    if (fs::exists(output)) {
      for (const auto& entry : fs::directory_iterator(output)) {
        if (entry.is_directory() &&
            entry.path().filename().string().rfind(
                ".perfcattle_capture_tmp_", 0) == 0) {
          leftovers.push_back(entry.path());
        }
      }
    }
    EXPECT_TRUE(leftovers.empty());
  };

  // Truncated capture binary (valid header/magic but no end record).
  std::string truncated("PCGPUCAP", 8);
  const uint32_t version = 1;
  const uint32_t api_code = 2;
  truncated.append(reinterpret_cast<const char*>(&version), 4);
  truncated.append(reinterpret_cast<const char*>(&api_code), 4);
  auto truncated_fake = std::make_shared<FakeAdb>();
  truncated_fake->pccap = truncated;
  truncated_fake->json_text = bytes.json;
  options.output_dir = (dir.path / "out-truncated").string();
  AndroidCaptureResult result =
      make_controller(truncated_fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("invalid capture"), std::string::npos)
      << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  check_no_output(dir.path / "out-truncated");

  // Complete sidecar with invalid schema.
  nlohmann::json bad_doc = nlohmann::json::parse(bytes.json);
  bad_doc["events"] = "not-a-list";
  auto bad_schema_fake = std::make_shared<FakeAdb>();
  bad_schema_fake->pccap = bytes.pccap;
  bad_schema_fake->json_text = bad_doc.dump();
  options.output_dir = (dir.path / "out-bad-schema").string();
  result = make_controller(bad_schema_fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("invalid capture"), std::string::npos)
      << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  check_no_output(dir.path / "out-bad-schema");

  // Existing artifacts are preserved when validation fails.
  const fs::path existing = dir.path / "out-existing";
  fs::create_directories(existing);
  std::ofstream(existing / "capture.pccap", std::ios::binary) << "old-binary";
  std::ofstream(existing / "capture.json", std::ios::binary) << "old-json";
  options.output_dir = existing.string();
  result = make_controller(bad_schema_fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_EQ(read_file(existing / "capture.pccap"), "old-binary");
  EXPECT_EQ(read_file(existing / "capture.json"), "old-json");
}

TEST(AndroidDeployer, CaptureEndToEndPullsValidatesAndCleansUp) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  const fs::path app = dir.path / "app.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  std::ofstream(app, std::ios::binary) << "app";
  const CaptureBytes bytes = build_valid_capture();

  auto fake = std::make_shared<FakeAdb>();
  fake->pccap = bytes.pccap;
  fake->json_text = bytes.json;
  fake->json_ready_after = 2;
  const fs::path output = dir.path / "out";

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.app_apk = app.string();
  options.output_dir = output.string();
  options.frames = 1;
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;

  AndroidAdbController controller = make_controller(fake);
  const AndroidCaptureResult result = controller.Capture(options);
  EXPECT_TRUE(result.ok) << result.error;
  EXPECT_TRUE(result.complete);
  EXPECT_EQ(result.api, "vulkan");
  EXPECT_EQ(result.event_count, 4u);
  EXPECT_EQ(result.resource_count, 4u);
  EXPECT_EQ(result.draw_calls, 1u);
  EXPECT_EQ(result.dispatches, 1u);
  EXPECT_EQ(result.frame_duration_ns, 249000u);
  EXPECT_EQ(result.events_by_kind.at("present"), 1u);
  EXPECT_EQ(result.resources_by_kind.at("swapchain"), 1u);
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(result.warnings.empty());
  EXPECT_TRUE(fs::exists(output / "capture.pccap"));
  EXPECT_TRUE(fs::exists(output / "capture.json"));
  EXPECT_EQ(read_file(output / "capture.pccap"), bytes.pccap);
  EXPECT_EQ(result.error, "");
  EXPECT_TRUE(cleanup_state_cleared(*fake));

  EXPECT_TRUE(has_command(fake->calls, "install -r -t --force-queryable " + layer.string()));
  EXPECT_TRUE(has_command(fake->calls, "install -r -t " + app.string()));
  EXPECT_TRUE(has_command(fake->calls, "run-as com.perfcattle.vulkantest mkdir -p files/perfcattle"));
  EXPECT_TRUE(has_command(fake->calls, "settings put global enable_gpu_debug_layers 1"));
  EXPECT_TRUE(has_command(fake->calls, "settings put global gpu_debug_app com.perfcattle.vulkantest"));
  EXPECT_TRUE(has_command(fake->calls, "settings put global gpu_debug_layers VK_LAYER_perfcattle_capture"));
  EXPECT_TRUE(has_command(fake->calls, "settings put global gpu_debug_layer_app com.perfcattle.gpulayer"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.capture_dir /data/user/0/com.perfcattle.vulkantest/files/perfcattle"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.frames 1"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.wait_trigger 0"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.trigger ''"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.cancel ''"));
  EXPECT_TRUE(has_command(fake->calls, "am start -n com.perfcattle.vulkantest/android.app.NativeActivity"));
  EXPECT_TRUE(has_command(fake->calls, "exec-out run-as com.perfcattle.vulkantest cat"));
  EXPECT_TRUE(fake->json_polls >= 2);
}

TEST(AndroidDeployer, CaptureAutoDetectsSingleDeviceAndValidatesInputs) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  const CaptureBytes bytes = build_valid_capture();

  auto fake = std::make_shared<FakeAdb>();
  fake->pccap = bytes.pccap;
  fake->json_text = bytes.json;
  AndroidCaptureOptions options;
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out").string();
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;
  AndroidAdbController controller = make_controller(fake);
  EXPECT_TRUE(controller.Capture(options).ok);

  auto expect_invalid = [&](AndroidCaptureOptions bad) {
    const AndroidCaptureResult result = controller.Capture(bad);
    EXPECT_FALSE(result.ok);
    EXPECT_FALSE(result.error.empty());
  };
  AndroidCaptureOptions bad = options;
  bad.package = "bad pkg";
  expect_invalid(bad);
  bad = options;
  bad.frames = 0;
  expect_invalid(bad);
  bad = options;
  bad.timeout_seconds = 0.0;
  expect_invalid(bad);
  bad = options;
  bad.layer_apk = (dir.path / "missing.apk").string();
  expect_invalid(bad);
  bad = options;
  bad.app_apk = (dir.path / "missing-app.apk").string();
  expect_invalid(bad);
  bad = options;
  bad.output_dir = layer.string();
  expect_invalid(bad);

  auto multiple = std::make_shared<FakeAdb>();
  multiple->devices = {{"A", "device"}, {"B", "device"}};
  AndroidCaptureOptions multi = options;
  const AndroidCaptureResult multi_result = make_controller(multiple).Capture(multi);
  EXPECT_FALSE(multi_result.ok);
  EXPECT_NE(multi_result.error.find("multiple Android devices"), std::string::npos);
  EXPECT_FALSE(multi_result.cleanup.executed);
}

TEST(AndroidDeployer, CaptureTimeoutAndInvalidCaptureStillCleanUp) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  const CaptureBytes bytes = build_valid_capture();

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out-timeout").string();
  options.timeout_seconds = 0.05;
  options.poll_interval_ms = 5;

  auto timeout_fake = std::make_shared<FakeAdb>();
  timeout_fake->json_ready_after = 100000;
  timeout_fake->override_result = [](const std::vector<std::string>& args,
                                     const std::string& joined) -> std::optional<AndroidCommandResult> {
    if (joined.find("cat /data/user/0/com.perfcattle.vulkantest/files/perfcattle/capture.json") !=
            std::string::npos &&
        joined.find("exec-out") == std::string::npos) {
      AndroidCommandResult missing;
      missing.launched = true;
      missing.exit_code = 1;
      missing.stderr_data = "cat: capture.json: No such file or directory";
      return missing;
    }
    return std::nullopt;
  };
  AndroidCaptureResult result = make_controller(timeout_fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_FALSE(result.complete);
  EXPECT_NE(result.error.find("timed out"), std::string::npos) << result.error;
  EXPECT_TRUE(result.cleanup.executed);
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(cleanup_state_cleared(*timeout_fake));

  // Invalid pccap magic.
  auto bad_binary = std::make_shared<FakeAdb>();
  bad_binary->pccap = "NOT-A-CAPTURE";
  bad_binary->json_text = bytes.json;
  options.output_dir = (dir.path / "out-bad-binary").string();
  result = make_controller(bad_binary).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("invalid capture"), std::string::npos) << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(cleanup_state_cleared(*bad_binary));

  // Sidecar is complete but invalid schema/binary pair (bad JSON).
  auto bad_json = std::make_shared<FakeAdb>();
  bad_json->pccap = bytes.pccap;
  bad_json->json_text = "{not valid json";
  options.output_dir = (dir.path / "out-bad-json").string();
  options.timeout_seconds = 0.05;
  result = make_controller(bad_json).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("timed out"), std::string::npos) << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(cleanup_state_cleared(*bad_json));

  // Install failure still cleans up (serial was resolved).
  auto install_fail = std::make_shared<FakeAdb>();
  install_fail->install_fail = true;
  options.output_dir = (dir.path / "out-install").string();
  options.timeout_seconds = 5.0;
  result = make_controller(install_fail).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("APK install failed"), std::string::npos) << result.error;
  EXPECT_TRUE(result.cleanup.executed);
  EXPECT_TRUE(result.cleanup.ok);

  // Start failure cleans up.
  auto start_fail = std::make_shared<FakeAdb>();
  start_fail->start_fail = true;
  options.output_dir = (dir.path / "out-start").string();
  result = make_controller(start_fail).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("failed to start"), std::string::npos) << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(cleanup_state_cleared(*start_fail));
}

TEST(AndroidDeployer, CaptureCleanupFailureIsReportedWithoutHidingOriginalError) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  const CaptureBytes bytes = build_valid_capture();

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out").string();
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;

  auto sticky = std::make_shared<FakeAdb>();
  sticky->pccap = bytes.pccap;
  sticky->json_text = bytes.json;
  sticky->sticky_settings.insert("gpu_debug_app");
  AndroidCaptureResult result = make_controller(sticky).Capture(options);
  EXPECT_TRUE(result.ok) << result.error;
  EXPECT_TRUE(result.complete);
  EXPECT_FALSE(result.cleanup.ok);
  bool has_cleanup_error = false;
  for (const std::string& err : result.cleanup.errors) {
    if (err.find("gpu_debug_app") != std::string::npos) has_cleanup_error = true;
  }
  EXPECT_TRUE(has_cleanup_error);
  ASSERT_FALSE(result.warnings.empty());
  EXPECT_NE(result.warnings[0].find("cleanup"), std::string::npos);

  auto sticky_timeout = std::make_shared<FakeAdb>();
  sticky_timeout->sticky_settings.insert("gpu_debug_layers");
  sticky_timeout->json_ready_after = 100000;
  sticky_timeout->override_result = [](const std::vector<std::string>&,
                                       const std::string& joined) -> std::optional<AndroidCommandResult> {
    if (joined.find("cat /data/user/0/com.perfcattle.vulkantest/files/perfcattle/capture.json") !=
            std::string::npos &&
        joined.find("exec-out") == std::string::npos) {
      AndroidCommandResult missing;
      missing.launched = true;
      missing.exit_code = 1;
      missing.stderr_data = "No such file";
      return missing;
    }
    return std::nullopt;
  };
  options.output_dir = (dir.path / "out2").string();
  options.timeout_seconds = 0.05;
  result = make_controller(sticky_timeout).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("timed out"), std::string::npos) << result.error;
  EXPECT_NE(result.error.find("cleanup failed"), std::string::npos) << result.error;
  EXPECT_FALSE(result.cleanup.ok);
}

TEST(AndroidControl, GlesPlanBuilderAndRestore) {
  AndroidCapturePlanOptions options;
  options.adb = "adb.exe";
  options.serial = "SERIAL1";
  options.package = "com.perfcattle.gltest";
  options.layer_apk = "C:/apks/gles-layer.apk";
  options.app_apk = "C:/apks/gles-app.apk";
  options.api = kAndroidApiGles;
  options.frames = 2;
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(options);

  EXPECT_EQ(plan.api, "gles");
  EXPECT_EQ(plan.remote_dir,
            "/data/user/0/com.perfcattle.gltest/files/perfcattle");
  ASSERT_EQ(plan.set_settings.size(), 4u);
  EXPECT_EQ(join(plan.set_settings[0]),
            "adb.exe -s SERIAL1 shell settings put global enable_gpu_debug_layers 1");
  EXPECT_EQ(join(plan.set_settings[1]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_app com.perfcattle.gltest");
  EXPECT_EQ(join(plan.set_settings[2]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layer_app com.perfcattle.gleslayer");
  EXPECT_EQ(join(plan.set_settings[3]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layers_gles libGLESLayer_perfcattle_capture.so");
  ASSERT_EQ(plan.set_properties.size(), 6u);
  EXPECT_EQ(join(plan.set_properties[0]),
            "adb.exe -s SERIAL1 shell setprop debug.gles.layers libGLESLayer_perfcattle_capture.so");
  EXPECT_EQ(join(plan.set_properties[1]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.capture_dir "
            "/data/user/0/com.perfcattle.gltest/files/perfcattle");
  EXPECT_EQ(join(plan.set_properties[2]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.frames 2");
  EXPECT_EQ(join(plan.set_properties[3]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.wait_trigger 0");
  EXPECT_EQ(join(plan.set_properties[4]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger ''");
  EXPECT_EQ(join(plan.set_properties[5]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel ''");

  ASSERT_EQ(plan.snapshot_settings.size(), 4u);
  EXPECT_EQ(plan.snapshot_settings[0], "enable_gpu_debug_layers");
  EXPECT_EQ(plan.snapshot_settings[2], "gpu_debug_layer_app");
  EXPECT_EQ(plan.snapshot_settings[3], "gpu_debug_layers_gles");
  ASSERT_EQ(plan.snapshot_properties.size(), 6u);
  EXPECT_EQ(plan.snapshot_properties[0], "debug.gles.layers");
  EXPECT_EQ(plan.snapshot_properties[2], "debug.perfcattle.frames");
  EXPECT_EQ(plan.snapshot_properties[3], "debug.perfcattle.wait_trigger");
  EXPECT_EQ(plan.snapshot_properties[4], "debug.perfcattle.trigger");
  EXPECT_EQ(plan.snapshot_properties[5], "debug.perfcattle.cancel");
  ASSERT_EQ(plan.snapshot_commands.size(), 10u);
  EXPECT_EQ(join(plan.snapshot_commands[0]),
            "adb.exe -s SERIAL1 shell settings get global enable_gpu_debug_layers");
  EXPECT_EQ(join(plan.snapshot_commands[3]),
            "adb.exe -s SERIAL1 shell settings get global gpu_debug_layers_gles");
  EXPECT_EQ(join(plan.snapshot_commands[4]),
            "adb.exe -s SERIAL1 shell getprop debug.gles.layers");
  EXPECT_EQ(join(plan.snapshot_commands[6]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.frames");
  EXPECT_EQ(join(plan.snapshot_commands[9]),
            "adb.exe -s SERIAL1 shell getprop debug.perfcattle.cancel");
  ASSERT_EQ(plan.verify_commands.size(), 10u);
  for (const auto& command : plan.set_settings) {
    EXPECT_EQ(join(command).find("settings put global gpu_debug_layers "),
              std::string::npos)
        << join(command);
  }
  for (const auto& command : plan.snapshot_commands) {
    EXPECT_EQ(join(command).find("settings get global gpu_debug_layers "),
              std::string::npos)
        << join(command);
  }

  AndroidDeviceSnapshot snapshot;
  snapshot.captured = true;
  snapshot.settings = {
      {"enable_gpu_debug_layers", "0"},
      {"gpu_debug_app", "com.old.glesapp"},
      {"gpu_debug_layer_app", "com.old.gleslayer"},
      {"gpu_debug_layers_gles", "libGLESLayer_old.so"},
  };
  snapshot.properties = {
      {"debug.gles.layers", "libGLESLayer_old.so"},
      {"debug.perfcattle.capture_dir", "/data/local/tmp/old"},
      {"debug.perfcattle.frames", "9"},
      {"debug.perfcattle.wait_trigger", "0"},
      {"debug.perfcattle.trigger", "0"},
      {"debug.perfcattle.cancel", "0"},
  };
  const auto restore = BuildAndroidRestoreCommands(
      "adb.exe", "SERIAL1", "com.perfcattle.gltest", snapshot, kAndroidApiGles);
  ASSERT_EQ(restore.size(), 11u);
  EXPECT_EQ(join(restore[0]),
            "adb.exe -s SERIAL1 shell settings put global enable_gpu_debug_layers 0");
  EXPECT_EQ(join(restore[2]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layer_app com.old.gleslayer");
  EXPECT_EQ(join(restore[3]),
            "adb.exe -s SERIAL1 shell settings put global gpu_debug_layers_gles libGLESLayer_old.so");
  EXPECT_EQ(join(restore[4]),
            "adb.exe -s SERIAL1 shell setprop debug.gles.layers libGLESLayer_old.so");
  EXPECT_EQ(join(restore[6]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.frames 9");
  EXPECT_EQ(join(restore[7]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.wait_trigger 0");
  EXPECT_EQ(join(restore[8]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger 0");
  EXPECT_EQ(join(restore[9]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel 0");
  EXPECT_EQ(join(restore[10]),
            "adb.exe -s SERIAL1 shell am force-stop com.perfcattle.gltest");

  AndroidDeviceSnapshot unset_snapshot;
  unset_snapshot.captured = true;
  const auto clear = BuildAndroidRestoreCommands(
      "adb.exe", "SERIAL1", "com.perfcattle.gltest", unset_snapshot,
      kAndroidApiGles);
  ASSERT_EQ(clear.size(), 11u);
  EXPECT_EQ(join(clear[0]),
            "adb.exe -s SERIAL1 shell settings delete global enable_gpu_debug_layers");
  EXPECT_EQ(join(clear[3]),
            "adb.exe -s SERIAL1 shell settings delete global gpu_debug_layers_gles");
  EXPECT_EQ(join(clear[4]),
            "adb.exe -s SERIAL1 shell setprop debug.gles.layers ''");
  EXPECT_EQ(join(clear[7]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.wait_trigger ''");
  EXPECT_EQ(join(clear[8]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger ''");
  EXPECT_EQ(join(clear[9]),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel ''");
  for (const auto& command : clear) {
    EXPECT_EQ(join(command).find("settings delete global gpu_debug_layers "),
              std::string::npos)
        << join(command);
  }

  EXPECT_TRUE(IsSupportedAndroidGpuApi("vulkan"));
  EXPECT_TRUE(IsSupportedAndroidGpuApi("gles"));
  EXPECT_FALSE(IsSupportedAndroidGpuApi("metal"));
  EXPECT_EQ(InferAndroidApiFromSnapshot(unset_snapshot), "vulkan");
  EXPECT_EQ(InferAndroidApiFromSnapshot(snapshot), "gles");
}

TEST(AndroidControl, PlanBuilderRejectsUnknownApiInsteadOfCoercing) {
  AndroidCapturePlanOptions options;
  options.adb = "adb.exe";
  options.serial = "SERIAL1";
  options.package = "com.perfcattle.gltest";
  options.layer_apk = "C:/apks/layer.apk";
  options.app_apk = "C:/apks/app.apk";
  options.api = "metal";
  const AndroidCapturePlan plan = BuildAndroidCapturePlan(options);
  EXPECT_EQ(plan.api, "metal");
  EXPECT_TRUE(plan.install_layer.empty());
  EXPECT_TRUE(plan.install_app.empty());
  EXPECT_TRUE(plan.mkdir_capture_dir.empty());
  EXPECT_TRUE(plan.set_settings.empty());
  EXPECT_TRUE(plan.set_properties.empty());
  EXPECT_TRUE(plan.force_stop.empty());
  EXPECT_TRUE(plan.start_activity.empty());
  EXPECT_TRUE(plan.snapshot_settings.empty());
  EXPECT_TRUE(plan.snapshot_properties.empty());
  EXPECT_TRUE(plan.snapshot_commands.empty());
  EXPECT_TRUE(plan.verify_commands.empty());
}

TEST(AndroidControl, SnapshotJsonEmitsFullApiKeySetWithNulls) {
  AndroidDeviceSnapshot snapshot;
  snapshot.captured = true;
  snapshot.settings["gpu_debug_app"] = " com.perfcattle.gltest ";
  snapshot.properties["debug.perfcattle.frames"] = "3";

  const nlohmann::json gles =
      AndroidSnapshotToJson(snapshot, kAndroidApiGles);
  ASSERT_TRUE(gles.is_object());
  ASSERT_TRUE(gles["settings"].is_object());
  ASSERT_EQ(gles["settings"].size(), 4u);
  EXPECT_TRUE(gles["settings"]["enable_gpu_debug_layers"].is_null());
  EXPECT_EQ(gles["settings"]["gpu_debug_app"], "com.perfcattle.gltest");
  EXPECT_TRUE(gles["settings"]["gpu_debug_layer_app"].is_null());
  EXPECT_TRUE(gles["settings"]["gpu_debug_layers_gles"].is_null());
  EXPECT_FALSE(gles["settings"].contains("gpu_debug_layers"));
  ASSERT_TRUE(gles["properties"].is_object());
  ASSERT_EQ(gles["properties"].size(), 6u);
  EXPECT_TRUE(gles["properties"]["debug.gles.layers"].is_null());
  EXPECT_TRUE(gles["properties"]["debug.perfcattle.capture_dir"].is_null());
  EXPECT_EQ(gles["properties"]["debug.perfcattle.frames"], "3");
  EXPECT_TRUE(gles["properties"]["debug.perfcattle.wait_trigger"].is_null());
  EXPECT_TRUE(gles["properties"]["debug.perfcattle.trigger"].is_null());
  EXPECT_TRUE(gles["properties"]["debug.perfcattle.cancel"].is_null());

  const nlohmann::json vulkan =
      AndroidSnapshotToJson(snapshot, kAndroidApiVulkan);
  ASSERT_EQ(vulkan["settings"].size(), 4u);
  EXPECT_TRUE(vulkan["settings"]["gpu_debug_layers"].is_null());
  EXPECT_FALSE(vulkan["settings"].contains("gpu_debug_layers_gles"));
  ASSERT_EQ(vulkan["properties"].size(), 5u);
  EXPECT_FALSE(vulkan["properties"].contains("debug.gles.layers"));
  EXPECT_TRUE(vulkan["properties"]["debug.perfcattle.wait_trigger"].is_null());
  EXPECT_TRUE(vulkan["properties"]["debug.perfcattle.trigger"].is_null());
  EXPECT_TRUE(vulkan["properties"]["debug.perfcattle.cancel"].is_null());

  snapshot.settings["gpu_debug_layers_gles"] = "libGLESLayer_extra.so";
  const nlohmann::json extra =
      AndroidSnapshotToJson(snapshot, kAndroidApiGles);
  EXPECT_EQ(extra["settings"]["gpu_debug_layers_gles"],
            "libGLESLayer_extra.so");

  AndroidDeviceSnapshot empty;
  EXPECT_TRUE(AndroidSnapshotToJson(empty, kAndroidApiGles).is_null());
}

TEST(AndroidDeployer, GlesCaptureSnapshotsRestoresAndKeepsVulkanKey) {
  TempDir dir;
  const fs::path layer = dir.path / "perfcattle-gleslayer.apk";
  fs::path app = dir.path / "perfcattle-gltest.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  std::ofstream(app, std::ios::binary) << "app";
  const CaptureBytes bytes = build_valid_gles_capture();

  auto fake = std::make_shared<FakeAdb>();
  fake->pccap = bytes.pccap;
  fake->json_text = bytes.json;
  fake->settings = {
      {"enable_gpu_debug_layers", "0"},
      {"gpu_debug_app", "com.old.glesapp"},
      {"gpu_debug_layer_app", "com.old.gleslayer"},
      {"gpu_debug_layers_gles", "libGLESLayer_old.so"},
      {"gpu_debug_layers", "VK_LAYER_perfcattle_untouched"},
  };
  fake->dynamic_props = {
      {"debug.gles.layers", "libGLESLayer_old.so"},
      {"debug.perfcattle.capture_dir", "/data/local/tmp/gles_old"},
      {"debug.perfcattle.frames", "9"},
      {"debug.perfcattle.wait_trigger", "0"},
      {"debug.perfcattle.trigger", "0"},
      {"debug.perfcattle.cancel", "0"},
  };

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.gltest";
  options.layer_apk = layer.string();
  options.app_apk = app.string();
  options.output_dir = (dir.path / "out").string();
  options.api = kAndroidApiGles;
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;

  const AndroidCaptureResult result = make_controller(fake).Capture(options);
  EXPECT_TRUE(result.ok) << result.error;
  EXPECT_TRUE(result.complete);
  EXPECT_EQ(result.api, "gles");
  EXPECT_EQ(result.event_count, 3u);
  EXPECT_EQ(result.resource_count, 5u);
  EXPECT_EQ(result.draw_calls, 1u);
  EXPECT_EQ(result.frame_duration_ns, 249000u);
  EXPECT_EQ(result.events_by_kind.at("clear"), 1u);
  EXPECT_EQ(result.events_by_kind.at("draw"), 1u);
  EXPECT_EQ(result.events_by_kind.at("present"), 1u);
  EXPECT_EQ(result.resources_by_kind.at("egl_surface"), 1u);
  EXPECT_TRUE(result.cleanup.ok);

  EXPECT_EQ(result.snapshot.settings.at("gpu_debug_layers_gles"),
            "libGLESLayer_old.so");
  EXPECT_EQ(result.snapshot.properties.at("debug.gles.layers"),
            "libGLESLayer_old.so");
  EXPECT_EQ(fake->settings.at("enable_gpu_debug_layers"), "0");
  EXPECT_EQ(fake->settings.at("gpu_debug_app"), "com.old.glesapp");
  EXPECT_EQ(fake->settings.at("gpu_debug_layers_gles"),
            "libGLESLayer_old.so");
  EXPECT_EQ(fake->settings.at("gpu_debug_layers"),
            "VK_LAYER_perfcattle_untouched");
  EXPECT_EQ(fake->dynamic_props.at("debug.gles.layers"),
            "libGLESLayer_old.so");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.frames"), "9");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.wait_trigger"), "0");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.trigger"), "0");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.cancel"), "0");

  EXPECT_TRUE(has_command(fake->calls,
                          "settings put global gpu_debug_layers_gles libGLESLayer_perfcattle_capture.so"));
  EXPECT_TRUE(has_command(fake->calls,
                          "settings put global gpu_debug_layer_app com.perfcattle.gleslayer"));
  EXPECT_TRUE(has_command(fake->calls,
                          "setprop debug.gles.layers libGLESLayer_perfcattle_capture.so"));
  EXPECT_TRUE(has_command(fake->calls,
                          "settings put global gpu_debug_layers_gles libGLESLayer_old.so"));
  EXPECT_FALSE(has_command(fake->calls, "settings put global gpu_debug_layers "));
  EXPECT_FALSE(has_command(fake->calls, "settings get global gpu_debug_layers "));
  EXPECT_FALSE(has_command(fake->calls, "settings delete global gpu_debug_layers "));
  EXPECT_FALSE(has_command(fake->calls, "VK_LAYER_perfcattle_capture"));
  EXPECT_FALSE(has_command(fake->calls, "com.perfcattle.gpulayer"));
}

TEST(AndroidDeployer, GlesCaptureRejectsUnsupportedApiAndWrongSidecar) {
  TempDir dir;
  const fs::path layer = dir.path / "perfcattle-gleslayer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.gltest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out").string();
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;

  auto unsupported_fake = std::make_shared<FakeAdb>();
  AndroidCaptureOptions bad = options;
  bad.api = "metal";
  AndroidCaptureResult result =
      make_controller(unsupported_fake).Capture(bad);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("unsupported Android GPU API"), std::string::npos)
      << result.error;
  EXPECT_TRUE(unsupported_fake->calls.empty());

  auto cleanup_fake = std::make_shared<FakeAdb>();
  const AndroidCleanupResult bad_cleanup = make_controller(cleanup_fake).Cleanup(
      "R5CX21L23NE", "com.perfcattle.gltest", nullptr, "", "metal");
  EXPECT_FALSE(bad_cleanup.ok);
  EXPECT_FALSE(bad_cleanup.executed);
  EXPECT_TRUE(cleanup_fake->calls.empty());

  // A Vulkan capture under a GLES request is rejected and cleaned up.
  auto wrong_fake = std::make_shared<FakeAdb>();
  const CaptureBytes vulkan_bytes = build_valid_capture();
  wrong_fake->pccap = vulkan_bytes.pccap;
  wrong_fake->json_text = vulkan_bytes.json;
  wrong_fake->settings = {
      {"gpu_debug_layers_gles", "libGLESLayer_old.so"},
      {"gpu_debug_layers", "VK_LAYER_perfcattle_untouched"},
  };
  wrong_fake->dynamic_props = {
      {"debug.gles.layers", "libGLESLayer_old.so"},
  };
  options.api = kAndroidApiGles;
  options.output_dir = (dir.path / "out-wrong").string();
  result = make_controller(wrong_fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_NE(result.error.find("expected api 'gles'"), std::string::npos)
      << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_FALSE(fs::exists(dir.path / "out-wrong" / "capture.pccap"));
  EXPECT_EQ(wrong_fake->settings.at("gpu_debug_layers_gles"),
            "libGLESLayer_old.so");
  EXPECT_EQ(wrong_fake->settings.at("gpu_debug_layers"),
            "VK_LAYER_perfcattle_untouched");
  EXPECT_EQ(wrong_fake->dynamic_props.at("debug.gles.layers"),
            "libGLESLayer_old.so");
}

TEST(AndroidDeployer, GlesCleanupRestoresSnapshotAndClearsOnlyGlesKeys) {
  auto fake = std::make_shared<FakeAdb>();
  fake->settings = {
      {"enable_gpu_debug_layers", "0"},
      {"gpu_debug_app", "com.old.glesapp"},
      {"gpu_debug_layer_app", "com.old.gleslayer"},
      {"gpu_debug_layers_gles", "libGLESLayer_old.so"},
      {"gpu_debug_layers", "VK_LAYER_perfcattle_untouched"},
  };
  fake->dynamic_props = {
      {"debug.gles.layers", "libGLESLayer_old.so"},
      {"debug.perfcattle.capture_dir", "/data/local/tmp/gles_old"},
  };
  AndroidDeviceSnapshot snapshot;
  snapshot.captured = true;
  snapshot.settings = fake->settings;
  snapshot.settings.erase("gpu_debug_layers");
  snapshot.properties = fake->dynamic_props;

  fake->settings = {
      {"enable_gpu_debug_layers", "1"},
      {"gpu_debug_app", "com.perfcattle.gltest"},
      {"gpu_debug_layer_app", "com.perfcattle.gleslayer"},
      {"gpu_debug_layers_gles", "libGLESLayer_perfcattle_capture.so"},
      {"gpu_debug_layers", "VK_LAYER_perfcattle_untouched"},
  };
  fake->dynamic_props = {
      {"debug.gles.layers", "libGLESLayer_perfcattle_capture.so"},
      {"debug.perfcattle.capture_dir",
       "/data/user/0/com.perfcattle.gltest/files/perfcattle"},
      {"debug.perfcattle.frames", "1"},
  };

  AndroidAdbController controller = make_controller(fake);
  // api empty infers GLES from the snapshot.
  const AndroidCleanupResult cleanup = controller.Cleanup(
      "R5CX21L23NE", "com.perfcattle.gltest", &snapshot);
  EXPECT_TRUE(cleanup.ok) << (cleanup.errors.empty() ? "" : cleanup.errors[0]);
  EXPECT_EQ(fake->settings.at("gpu_debug_app"), "com.old.glesapp");
  EXPECT_EQ(fake->settings.at("gpu_debug_layers_gles"),
            "libGLESLayer_old.so");
  EXPECT_EQ(fake->settings.at("gpu_debug_layers"),
            "VK_LAYER_perfcattle_untouched");
  EXPECT_EQ(fake->dynamic_props.at("debug.gles.layers"),
            "libGLESLayer_old.so");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.frames"), "");
  EXPECT_FALSE(has_command(fake->calls, "settings delete global gpu_debug_layers "));

  // Explicit GLES cleanup without a snapshot is destructive for GLES keys
  // only; the Vulkan key is untouched.
  EXPECT_TRUE(controller.Cleanup("R5CX21L23NE", "com.perfcattle.gltest",
                                 nullptr, "", "gles")
                  .ok);
  EXPECT_EQ(fake->settings.count("enable_gpu_debug_layers"), 0u);
  EXPECT_EQ(fake->settings.count("gpu_debug_layers_gles"), 0u);
  EXPECT_EQ(fake->settings.at("gpu_debug_layers"),
            "VK_LAYER_perfcattle_untouched");
  EXPECT_EQ(fake->dynamic_props.at("debug.gles.layers"), "");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.capture_dir"), "");
}

TEST(AndroidControl, TriggerCancelCommandsAndPropertyLists) {
  EXPECT_EQ(join(BuildTriggerAndroidCaptureCommand("adb.exe", "SERIAL1")),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger 1");
  EXPECT_EQ(join(BuildCancelAndroidCaptureCommand("adb.exe", "SERIAL1")),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.cancel 1");
  EXPECT_EQ(join(BuildSetAndroidPropertyCommand(
                "adb.exe", "SERIAL1", "debug.perfcattle.wait_trigger", "1")),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.wait_trigger 1");
  EXPECT_EQ(join(BuildSetAndroidPropertyCommand(
                "adb.exe", "SERIAL1", "debug.perfcattle.trigger", "")),
            "adb.exe -s SERIAL1 shell setprop debug.perfcattle.trigger ''");

  const std::vector<std::string>& vulkan =
      AndroidApiProperties(kAndroidApiVulkan);
  ASSERT_EQ(vulkan.size(), 5u);
  EXPECT_EQ(vulkan[2], "debug.perfcattle.wait_trigger");
  EXPECT_EQ(vulkan[3], "debug.perfcattle.trigger");
  EXPECT_EQ(vulkan[4], "debug.perfcattle.cancel");
  const std::vector<std::string>& gles =
      AndroidApiProperties(kAndroidApiGles);
  ASSERT_EQ(gles.size(), 6u);
  EXPECT_EQ(gles[3], "debug.perfcattle.wait_trigger");
  EXPECT_EQ(gles[4], "debug.perfcattle.trigger");
  EXPECT_EQ(gles[5], "debug.perfcattle.cancel");
}

TEST(AndroidDeployer, TriggerAndCancelSetProperties) {
  auto fake = std::make_shared<FakeAdb>();
  AndroidAdbController controller = make_controller(fake);
  const AndroidPropertyActionResult trigger =
      controller.Trigger("R5CX21L23NE");
  EXPECT_TRUE(trigger.ok) << trigger.error;
  EXPECT_EQ(trigger.action, "trigger");
  EXPECT_EQ(trigger.property, "debug.perfcattle.trigger");
  EXPECT_EQ(trigger.value, "1");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.trigger"), "1");
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.trigger 1"));

  const AndroidPropertyActionResult cancel =
      controller.Cancel("R5CX21L23NE");
  EXPECT_TRUE(cancel.ok) << cancel.error;
  EXPECT_EQ(cancel.action, "cancel");
  EXPECT_EQ(cancel.property, "debug.perfcattle.cancel");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.cancel"), "1");
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.cancel 1"));

  auto missing = std::make_shared<FakeAdb>();
  missing->devices.clear();
  const AndroidPropertyActionResult bad =
      make_controller(missing).Trigger("R5CX21L23NE");
  EXPECT_FALSE(bad.ok);
  EXPECT_NE(bad.error.find("cannot resolve device"), std::string::npos);

  auto failing = std::make_shared<FakeAdb>();
  failing->override_result = [](const std::vector<std::string>&,
                                const std::string& joined)
      -> std::optional<AndroidCommandResult> {
    if (joined.find("setprop debug.perfcattle.cancel 1") !=
        std::string::npos) {
      AndroidCommandResult result;
      result.launched = true;
      result.exit_code = 1;
      result.stderr_data = "denied";
      return result;
    }
    return std::nullopt;
  };
  const AndroidPropertyActionResult failed =
      make_controller(failing).Cancel("R5CX21L23NE");
  EXPECT_FALSE(failed.ok);
  EXPECT_NE(failed.error.find("setprop"), std::string::npos);
}

TEST(AndroidDeployer, CaptureWaitTriggerSetsPropsAndTriggers) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  const CaptureBytes bytes = build_valid_capture();

  auto fake = std::make_shared<FakeAdb>();
  fake->pccap = bytes.pccap;
  fake->json_text = bytes.json;
  fake->settings = {{"gpu_debug_layers", "VK_LAYER_OLD"}};
  fake->dynamic_props = {
      {"debug.perfcattle.wait_trigger", "0"},
      {"debug.perfcattle.trigger", "0"},
      {"debug.perfcattle.cancel", "0"},
  };
  std::vector<std::string> order;
  fake->override_result = [&](const std::vector<std::string>&,
                              const std::string& joined)
      -> std::optional<AndroidCommandResult> {
    if (joined.find("am start") != std::string::npos ||
        joined.find("setprop debug.perfcattle.trigger 1") !=
            std::string::npos) {
      order.push_back(joined);
    }
    return std::nullopt;
  };

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out").string();
  options.wait_trigger = true;
  options.trigger_delay_ms = 10;
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;
  AndroidCaptureResult result = make_controller(fake).Capture(options);
  EXPECT_TRUE(result.ok) << result.error;
  EXPECT_TRUE(result.complete);
  EXPECT_TRUE(result.wait_trigger);
  EXPECT_TRUE(result.triggered);
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(has_command(fake->calls,
                          "setprop debug.perfcattle.wait_trigger 1"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.trigger 1"));
  EXPECT_TRUE(has_command(fake->calls, "setprop debug.perfcattle.cancel ''"));
  ASSERT_EQ(order.size(), 2u);
  EXPECT_NE(order[0].find("am start"), std::string::npos) << order[0];
  EXPECT_NE(order[1].find("setprop debug.perfcattle.trigger 1"),
            std::string::npos)
      << order[1];
  // Prior sentinel values are restored exactly.
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.wait_trigger"), "0");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.trigger"), "0");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.cancel"), "0");

  // Manual mode (negative delay): no trigger command is sent automatically.
  auto manual = std::make_shared<FakeAdb>();
  manual->pccap = bytes.pccap;
  manual->json_text = bytes.json;
  options.output_dir = (dir.path / "out-manual").string();
  options.trigger_delay_ms = -1;
  result = make_controller(manual).Capture(options);
  EXPECT_TRUE(result.ok) << result.error;
  EXPECT_TRUE(result.wait_trigger);
  EXPECT_FALSE(result.triggered);
  EXPECT_TRUE(has_command(manual->calls,
                          "setprop debug.perfcattle.wait_trigger 1"));
  EXPECT_FALSE(has_command(manual->calls,
                           "setprop debug.perfcattle.trigger 1"));
}

TEST(AndroidDeployer, CaptureCancelWarningFailsFastAndCleansUp) {
  TempDir dir;
  const fs::path layer = dir.path / "layer.apk";
  std::ofstream(layer, std::ios::binary) << "layer";
  auto fake = std::make_shared<FakeAdb>();
  fake->json_text =
      R"({"format":"perfcattle-gpu-capture","format_version":1,"api":"vulkan","complete":false,"warnings":["capture cancelled by user"]})";
  fake->settings = {{"gpu_debug_layers", "VK_LAYER_OLD"}};
  fake->dynamic_props = {{"debug.perfcattle.trigger", "0"}};

  AndroidCaptureOptions options;
  options.serial = "R5CX21L23NE";
  options.package = "com.perfcattle.vulkantest";
  options.layer_apk = layer.string();
  options.output_dir = (dir.path / "out").string();
  options.wait_trigger = true;
  options.trigger_delay_ms = -1;
  options.timeout_seconds = 5.0;
  options.poll_interval_ms = 5;
  AndroidCaptureResult result = make_controller(fake).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_FALSE(result.complete);
  EXPECT_NE(result.error.find("cancelled"), std::string::npos) << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_TRUE(fake->calls.size() > 0u);
  EXPECT_EQ(fake->settings.at("gpu_debug_layers"), "VK_LAYER_OLD");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.trigger"), "0");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.wait_trigger"), "");
  EXPECT_EQ(fake->dynamic_props.at("debug.perfcattle.cancel"), "");

  // A finalized complete=false sidecar without the cancel warning surfaces as
  // an incomplete capture immediately (also cleaned up).
  auto incomplete = std::make_shared<FakeAdb>();
  incomplete->json_text =
      R"({"format":"perfcattle-gpu-capture","format_version":1,"api":"vulkan","complete":false,"warnings":["capture stopped before all requested frames completed"]})";
  incomplete->dynamic_props = {{"debug.perfcattle.cancel", "0"}};
  options.output_dir = (dir.path / "out-incomplete").string();
  result = make_controller(incomplete).Capture(options);
  EXPECT_FALSE(result.ok);
  EXPECT_FALSE(result.complete);
  EXPECT_NE(result.error.find("incomplete"), std::string::npos)
      << result.error;
  EXPECT_NE(result.error.find("capture stopped"), std::string::npos)
      << result.error;
  EXPECT_TRUE(result.cleanup.ok);
  EXPECT_EQ(incomplete->dynamic_props.at("debug.perfcattle.cancel"), "0");
  EXPECT_EQ(incomplete->dynamic_props.at("debug.perfcattle.wait_trigger"), "");
}
