#include <gtest/gtest.h>

#include "perfcattle_gpu.h"

#include <filesystem>
#include <string>
#include <system_error>

namespace {

const char* non_empty_error() {
  const char* error = pc_gpu_last_error();
  EXPECT_NE(error, nullptr);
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

TEST(StartCapture, ValidArgumentsReturnNotImplementedWithoutTouchingFiles) {
  const auto output = temp_path("perfcattle_task2_not_created.pcgpu");
  std::error_code ec;
  std::filesystem::remove(output, ec);

  uint32_t session_id = 0;
  const std::string output_str = output.string();
  EXPECT_EQ(pc_gpu_start_capture("target.exe", "--flag", output_str.c_str(), "{}",
                                 &session_id),
            PC_ERR_NOT_IMPLEMENTED);
  const char* error = non_empty_error();
  EXPECT_NE(std::string(error).find("not implemented"), std::string::npos);
  EXPECT_FALSE(std::filesystem::exists(output));

  std::filesystem::remove(output, ec);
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
