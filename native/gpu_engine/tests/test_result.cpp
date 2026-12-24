#include <gtest/gtest.h>

#include "perfcattle_gpu.h"

#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <system_error>
#include <thread>

namespace {

const char* non_empty_error() {
  const char* error = pc_gpu_last_error();
  EXPECT_NE(error, nullptr);
  if (error == nullptr) {
    return "";
  }
  EXPECT_STRNE(error, "");
  return error;
}

std::filesystem::path temp_path(const char* name) {
  return std::filesystem::temp_directory_path() / name;
}

}  // namespace

TEST(ResultCodes, NumericValuesAreStable) {
  EXPECT_EQ(PC_OK, 0);
  EXPECT_EQ(PC_ERR_INVALID_ARGUMENT, 1);
  EXPECT_EQ(PC_ERR_NOT_FOUND, 2);
  EXPECT_EQ(PC_ERR_NOT_IMPLEMENTED, 3);
  EXPECT_EQ(PC_ERR_IO, 4);
  EXPECT_EQ(PC_ERR_UNAVAILABLE, 5);
  EXPECT_EQ(PC_ERR_INTERNAL, 6);
}

TEST(EngineVersion, ReturnsAbiVersion) {
  EXPECT_EQ(pc_gpu_engine_version(), PC_GPU_ABI_VERSION);
  EXPECT_NE(pc_gpu_engine_version(), 0u);
  EXPECT_EQ(PC_GPU_ABI_VERSION, 1u);
  EXPECT_EQ(PC_GPU_SCHEMA_VERSION, 1u);
}

TEST(LastError, PointerIsNeverNullAndErrorsAreNonEmpty) {
  ASSERT_EQ(pc_gpu_shutdown(), PC_OK);
  ASSERT_NE(pc_gpu_last_error(), nullptr);
  EXPECT_STREQ(pc_gpu_last_error(), "");

  ASSERT_EQ(pc_gpu_start_capture(nullptr, nullptr, nullptr, nullptr, nullptr),
            PC_ERR_INVALID_ARGUMENT);
  ASSERT_NE(pc_gpu_last_error(), nullptr);
  EXPECT_STRNE(pc_gpu_last_error(), "");
}

TEST(StartCapture, RejectsInvalidArguments) {
  uint32_t session_id = 0;
  EXPECT_EQ(pc_gpu_start_capture(nullptr, nullptr, "out.pcgpu", nullptr, &session_id),
            PC_ERR_INVALID_ARGUMENT);
  non_empty_error();

  EXPECT_EQ(pc_gpu_start_capture("", nullptr, "out.pcgpu", nullptr, &session_id),
            PC_ERR_INVALID_ARGUMENT);
  non_empty_error();

  EXPECT_EQ(pc_gpu_start_capture("target.exe", nullptr, nullptr, nullptr, &session_id),
            PC_ERR_INVALID_ARGUMENT);
  non_empty_error();

  EXPECT_EQ(pc_gpu_start_capture("target.exe", nullptr, "", nullptr, &session_id),
            PC_ERR_INVALID_ARGUMENT);
  non_empty_error();

  EXPECT_EQ(pc_gpu_start_capture("target.exe", nullptr, "out.pcgpu", nullptr, nullptr),
            PC_ERR_INVALID_ARGUMENT);
  non_empty_error();
}

TEST(StartCapture, ValidArgumentsReportMissingTargetWithoutTouchingFiles) {
  const auto output = temp_path("perfcattle_task2_not_created.pcgpu");
  const auto missing = temp_path("perfcattle_task2_missing_target.exe");
  std::error_code ec;
  std::filesystem::remove(output, ec);
  std::filesystem::remove(missing, ec);

  uint32_t session_id = 777;
  const std::string output_str = output.string();
  const std::string missing_str = missing.string();
  EXPECT_EQ(pc_gpu_start_capture(missing_str.c_str(), "--flag", output_str.c_str(), "{}",
                                 &session_id),
            PC_ERR_NOT_FOUND);
  non_empty_error();
  EXPECT_EQ(session_id, 0u);
  EXPECT_FALSE(std::filesystem::exists(output));

  std::filesystem::remove(output, ec);
}

TEST(StartCapture, RejectsInvalidOptionsJsonBeforeLaunching) {
  const std::string missing = (temp_path("perfcattle_task2_invalid_options_target.exe")).string();
  const char* invalid_options[] = {
      "{bad",
      "[]",
      "{\"handshake_timeout_ms\": \"slow\"}",
      "{\"handshake_timeout_ms\": -1}",
      "{\"handshake_timeout_ms\": 2.5}",
  };
  for (const char* options : invalid_options) {
    uint32_t session_id = 777;
    EXPECT_EQ(pc_gpu_start_capture(missing.c_str(), nullptr, "out.pcgpu", options,
                                   &session_id),
              PC_ERR_INVALID_ARGUMENT)
        << options;
    const char* error = non_empty_error();
    EXPECT_NE(std::string(error).find("options"), std::string::npos) << error;
    EXPECT_EQ(session_id, 0u) << options;
  }
}

TEST(TriggerCapture, RejectsZeroFrameCount) {
  EXPECT_EQ(pc_gpu_trigger_capture(1u, 0u), PC_ERR_INVALID_ARGUMENT);
  non_empty_error();
}

TEST(TriggerCapture, UnknownSessionReturnsNotFound) {
  EXPECT_EQ(pc_gpu_trigger_capture(424242u, 1u), PC_ERR_NOT_FOUND);
  const char* error = non_empty_error();
  EXPECT_NE(std::string(error).find("session"), std::string::npos);
}

TEST(StopCapture, UnknownSessionReturnsNotFound) {
  EXPECT_EQ(pc_gpu_stop_capture(987654u), PC_ERR_NOT_FOUND);
  non_empty_error();
}

TEST(ReplayToJson, RejectsInvalidArguments) {
  EXPECT_EQ(pc_gpu_replay_to_json(nullptr, "out.json", nullptr), PC_ERR_INVALID_ARGUMENT);
  non_empty_error();

  EXPECT_EQ(pc_gpu_replay_to_json("", "out.json", nullptr), PC_ERR_INVALID_ARGUMENT);
  non_empty_error();

  EXPECT_EQ(pc_gpu_replay_to_json("capture.pcgpu", nullptr, nullptr),
            PC_ERR_INVALID_ARGUMENT);
  non_empty_error();

  EXPECT_EQ(pc_gpu_replay_to_json("capture.pcgpu", "", nullptr), PC_ERR_INVALID_ARGUMENT);
  non_empty_error();
}

TEST(ReplayToJson, NonexistentCapturePathReturnsErrorWithLastError) {
  const auto missing = temp_path("perfcattle_task2_missing_capture.pcgpu");
  std::error_code ec;
  std::filesystem::remove(missing, ec);
  ASSERT_FALSE(std::filesystem::exists(missing));

  const std::string missing_str = missing.string();
  const int result = pc_gpu_replay_to_json(missing_str.c_str(), "out.json", nullptr);
  EXPECT_EQ(result, PC_ERR_NOT_FOUND);
  const char* error = non_empty_error();
  EXPECT_NE(std::string(error).find("not found"), std::string::npos);
}

TEST(ReplayToJson, ExistingInvalidFileReturnsErrorWithoutWritingOutput) {
  const auto capture = temp_path("perfcattle_task10_existing_capture.pcgpu");
  const auto output = temp_path("perfcattle_task10_replay_output.json");
  std::error_code ec;
  std::filesystem::remove(capture, ec);
  std::filesystem::remove(output, ec);

  {
    std::ofstream file(capture, std::ios::binary);
    ASSERT_TRUE(file.good());
    file << "PCGPU placeholder capture";
  }

  const std::string capture_str = capture.string();
  const std::string output_str = output.string();

  EXPECT_EQ(pc_gpu_replay_to_json(capture_str.c_str(), output_str.c_str(), nullptr),
            PC_ERR_INVALID_ARGUMENT);
  const char* error = non_empty_error();
  EXPECT_NE(std::string(error).find("invalid capture"), std::string::npos);
  EXPECT_FALSE(std::filesystem::exists(output));

  {
    std::ofstream file(output, std::ios::binary);
    ASSERT_TRUE(file.good());
    file << "sentinel";
  }

  EXPECT_EQ(pc_gpu_replay_to_json(capture_str.c_str(), output_str.c_str(), nullptr),
            PC_ERR_INVALID_ARGUMENT);

  std::ifstream input(output, std::ios::binary);
  const std::string contents((std::istreambuf_iterator<char>(input)),
                             std::istreambuf_iterator<char>());
  EXPECT_EQ(contents, "sentinel");

  std::filesystem::remove(capture, ec);
  std::filesystem::remove(output, ec);
}

TEST(ReplayToJson, ValidCaptureExportsJsonWithReplaySection) {
  const auto directory = temp_path("perfcattle_task10_valid_capture");
  const auto output = temp_path("perfcattle_task10_valid_replay.json");
  std::error_code ec;
  std::filesystem::remove_all(directory, ec);
  std::filesystem::remove(output, ec);
  std::filesystem::create_directories(directory);

  std::string pccap;
  pccap.append("PCGPUCAP", 8);
  auto append_u32 = [&pccap](uint32_t value) {
    for (int shift = 0; shift < 32; shift += 8) {
      pccap.push_back(static_cast<char>((value >> shift) & 0xFFu));
    }
  };
  append_u32(1u);  // format version
  append_u32(1u);  // api code: d3d11
  const std::string end_payload = "{\"complete\":true}";
  append_u32(4u);  // end record
  append_u32(static_cast<uint32_t>(end_payload.size()));
  pccap += end_payload;
  {
    std::ofstream file(directory / "capture.pccap",
                       std::ios::binary | std::ios::trunc);
    ASSERT_TRUE(file.good());
    file.write(pccap.data(), static_cast<std::streamsize>(pccap.size()));
  }
  const std::string sidecar =
      "{\"format\":\"perfcattle-gpu-capture\",\"format_version\":1,"
      "\"api\":\"d3d11\",\"adapter\":{\"vendor_id\":0,\"device_id\":0,"
      "\"description\":\"\"},\"frame\":{\"index\":0,\"begin_ns\":0,"
      "\"end_ns\":10},\"resources\":[],\"events\":[],\"warnings\":[],"
      "\"complete\":true}";
  {
    std::ofstream file(directory / "capture.json",
                       std::ios::binary | std::ios::trunc);
    ASSERT_TRUE(file.good());
    file << sidecar;
  }

  const std::string directory_str = directory.string();
  const std::string output_str = output.string();
  ASSERT_EQ(pc_gpu_replay_to_json(directory_str.c_str(), output_str.c_str(),
                                  nullptr),
            PC_OK)
      << pc_gpu_last_error();
  EXPECT_STREQ(pc_gpu_last_error(), "");
  ASSERT_TRUE(std::filesystem::exists(output));

  std::ifstream input(output, std::ios::binary);
  const std::string contents((std::istreambuf_iterator<char>(input)),
                             std::istreambuf_iterator<char>());
  EXPECT_NE(contents.find("\"replay\""), std::string::npos) << contents;
  EXPECT_NE(contents.find("\"format\""), std::string::npos) << contents;

  std::filesystem::remove_all(directory, ec);
  std::filesystem::remove(output, ec);
}

TEST(LastError, IsIsolatedPerThread) {
  ASSERT_EQ(pc_gpu_trigger_capture(111111u, 1u), PC_ERR_NOT_FOUND);
  const std::string main_error = pc_gpu_last_error();
  ASSERT_FALSE(main_error.empty());

  std::string worker_initial = "unset";
  std::string worker_error;
  int worker_result = PC_OK;
  std::thread worker([&]() {
    const char* initial = pc_gpu_last_error();
    worker_initial = initial == nullptr ? "<null>" : initial;
    worker_result = pc_gpu_trigger_capture(222222u, 1u);
    const char* error = pc_gpu_last_error();
    worker_error = error == nullptr ? "<null>" : error;
  });
  worker.join();

  EXPECT_EQ(worker_initial, "");
  EXPECT_EQ(worker_result, PC_ERR_NOT_FOUND);
  EXPECT_NE(worker_error.find("222222"), std::string::npos);
  EXPECT_EQ(worker_error.find("111111"), std::string::npos);
  EXPECT_EQ(std::string(pc_gpu_last_error()), main_error);
}

TEST(Shutdown, IsIdempotentAndClearsLastError) {
  ASSERT_EQ(pc_gpu_trigger_capture(12345u, 1u), PC_ERR_NOT_FOUND);
  ASSERT_STRNE(pc_gpu_last_error(), "");

  EXPECT_EQ(pc_gpu_shutdown(), PC_OK);
  EXPECT_STREQ(pc_gpu_last_error(), "");

  EXPECT_EQ(pc_gpu_shutdown(), PC_OK);
  EXPECT_STREQ(pc_gpu_last_error(), "");
}

TEST(ProbeD3D11, ReturnsOkOrUnavailableConsistently) {
  const int result = pc_gpu_probe_d3d11();
  ASSERT_TRUE(result == PC_OK || result == PC_ERR_UNAVAILABLE);
  ASSERT_NE(pc_gpu_last_error(), nullptr);
  if (result == PC_OK) {
    EXPECT_STREQ(pc_gpu_last_error(), "");
  } else {
    EXPECT_STRNE(pc_gpu_last_error(), "");
  }
}
