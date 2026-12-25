#include <gtest/gtest.h>

#include "capture_reader.h"
#include "capture_schema.h"
#include "vk_capture_state.h"
#include "vk_layer_negotiate.h"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <filesystem>
#include <string>
#include <system_error>
#include <vector>

namespace {

using perfcattle::AdapterInfo;
using perfcattle::Api;
using perfcattle::CaptureDocument;
using perfcattle::CaptureReader;
using perfcattle::EventRecord;
using perfcattle::ResourceRecord;
using perfcattle::VulkanCaptureState;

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
  fs::path path = unique_temp_dir("perfcattle_vulkan_state");

  TempDir() {
    std::error_code ec;
    fs::remove_all(path, ec);
  }
  ~TempDir() {
    std::error_code ec;
    fs::remove_all(path, ec);
  }
  TempDir(const TempDir&) = delete;
  TempDir& operator=(const TempDir&) = delete;
};

ResourceRecord make_resource(const char* kind, const std::string& name) {
  ResourceRecord record;
  record.kind = kind;
  record.name = name;
  return record;
}

const ResourceRecord* find_resource(const CaptureDocument& doc, uint32_t id) {
  for (const ResourceRecord& resource : doc.resources) {
    if (resource.id == id) {
      return &resource;
    }
  }
  return nullptr;
}

CaptureDocument read_document(const fs::path& dir) {
  CaptureDocument doc;
  EXPECT_NO_THROW(doc = CaptureReader::read(dir));
  return doc;
}

}  // namespace

TEST(VulkanCaptureState, ResourceRegistrationIsIdempotentAndStable) {
  VulkanCaptureState state;
  ResourceRecord swapchain = make_resource("swapchain", "swapchain");
  swapchain.width = 1280;
  swapchain.height = 720;
  const uint32_t swapchain_id = state.register_resource(0x1000, swapchain);
  ASSERT_NE(swapchain_id, 0u);

  ResourceRecord duplicate = make_resource("swapchain", "duplicate");
  EXPECT_EQ(state.register_resource(0x1000, duplicate), swapchain_id);

  ResourceRecord buffer = make_resource("buffer", "vertex_buffer");
  buffer.length = 256;
  const uint32_t buffer_id = state.register_resource(0x2000, buffer);
  ASSERT_NE(buffer_id, 0u);
  EXPECT_NE(buffer_id, swapchain_id);
  EXPECT_EQ(state.find_resource(0x1000), swapchain_id);
  EXPECT_EQ(state.find_resource(0x2000), buffer_id);
  EXPECT_EQ(state.find_resource(0x9999), 0u);

  // Key 0 is anonymous and always allocates a fresh ID.
  const uint32_t anon_a = state.register_resource(0, make_resource("image", "a"));
  const uint32_t anon_b = state.register_resource(0, make_resource("image", "b"));
  EXPECT_NE(anon_a, 0u);
  EXPECT_NE(anon_b, 0u);
  EXPECT_NE(anon_a, anon_b);
}

TEST(VulkanCaptureState, TriggerRejectsZeroFramesAndInvalidConfiguration) {
  VulkanCaptureState state;
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_FALSE(state.last_error().empty());
  EXPECT_FALSE(state.capture_active());

  TempDir dir;
  state.set_capture_directory(dir.path);
  EXPECT_FALSE(state.begin_capture(0u));
  EXPECT_FALSE(state.capture_active());

  ASSERT_TRUE(state.begin_capture(1u)) << state.last_error();
  EXPECT_TRUE(state.capture_active());
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_FALSE(state.last_error().empty());
  state.stop_capture();
  EXPECT_FALSE(state.capture_active());
}

TEST(VulkanCaptureState, RecordsVulkanEventsResourcesAndFrame) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  state.set_adapter(AdapterInfo{0x5143u, 0x4307511u, "Adreno (TM) 750"});

  ResourceRecord swapchain = make_resource("swapchain", "swapchain");
  swapchain.width = 1080;
  swapchain.height = 2400;
  swapchain.format = "VK_FORMAT_R8G8B8A8_UNORM";
  const uint32_t swapchain_id = state.register_resource(0xA1, swapchain);

  ResourceRecord image = make_resource("image", "swapchain_image_0");
  image.width = 1080;
  image.height = 2400;
  const uint32_t image_id = state.register_resource(0xA2, image);
  const uint32_t buffer_id =
      state.register_resource(0xA3, make_resource("buffer", "triangle_vb"));
  const uint32_t pipeline_id =
      state.register_resource(0xA4, make_resource("pipeline", "triangle_pipeline"));
  const uint32_t pass_id =
      state.register_resource(0xA5, make_resource("render_pass", "main_pass"));
  const uint32_t fb_id =
      state.register_resource(0xA6, make_resource("framebuffer", "main_fb"));

  // Bind state before the trigger: the capture must still see it.
  state.bind_pipeline(0xB1, pipeline_id);

  ASSERT_TRUE(state.begin_capture(1u)) << state.last_error();
  const uint32_t remaining_start = state.remaining_frames();

  state.record_acquire_next_image(swapchain_id, 0u);
  state.record_render_pass_begin(0xB1, pass_id, fb_id, 1080u, 2400u);
  state.record_draw(0xB1, 3u, 1u, 0u, 0u);
  state.record_draw_indexed(0xB1, 36u, 1u, 0u, 0, 0u);
  state.record_dispatch(0xB1, 4u, 2u, 1u);
  state.record_render_pass_end(0xB1, pass_id);
  state.record_queue_submit(0xC1, 1u);
  state.record_present(swapchain_id, 0u);

  EXPECT_EQ(remaining_start, 1u);
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());
  EXPECT_EQ(state.remaining_frames(), 0u);

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  EXPECT_EQ(doc.api, Api::Vulkan);
  EXPECT_EQ(doc.adapter.vendor_id, 0x5143u);
  EXPECT_EQ(doc.adapter.device_id, 0x4307511u);
  EXPECT_EQ(doc.adapter.description, "Adreno (TM) 750");
  EXPECT_EQ(doc.frame.index, 0u);
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);

  ASSERT_EQ(doc.resources.size(), 6u);
  EXPECT_NE(find_resource(doc, swapchain_id), nullptr);
  EXPECT_NE(find_resource(doc, image_id), nullptr);
  EXPECT_NE(find_resource(doc, buffer_id), nullptr);
  EXPECT_NE(find_resource(doc, pipeline_id), nullptr);
  EXPECT_NE(find_resource(doc, pass_id), nullptr);
  EXPECT_NE(find_resource(doc, fb_id), nullptr);
  EXPECT_EQ(find_resource(doc, swapchain_id)->kind, "swapchain");
  EXPECT_EQ(find_resource(doc, buffer_id)->kind, "buffer");

  ASSERT_EQ(doc.events.size(), 8u);
  EXPECT_EQ(doc.events[0].kind, "acquire");
  EXPECT_EQ(doc.events[0].details.at("swapchain").get<uint32_t>(), swapchain_id);
  EXPECT_EQ(doc.events[0].details.at("image_index").get<uint32_t>(), 0u);

  EXPECT_EQ(doc.events[1].kind, "render_pass");
  EXPECT_EQ(doc.events[1].name, "BeginRenderPass");
  EXPECT_EQ(doc.events[1].details.at("render_pass").get<uint32_t>(), pass_id);
  EXPECT_EQ(doc.events[1].details.at("framebuffer").get<uint32_t>(), fb_id);
  EXPECT_EQ(doc.events[1].details.at("width").get<uint32_t>(), 1080u);
  EXPECT_EQ(doc.events[1].details.at("height").get<uint32_t>(), 2400u);

  const EventRecord& draw = doc.events[2];
  ASSERT_EQ(draw.kind, "draw");
  EXPECT_EQ(draw.name, "Draw");
  EXPECT_EQ(draw.details.at("pipeline").get<uint32_t>(), pipeline_id);
  EXPECT_EQ(draw.details.at("render_pass").get<uint32_t>(), pass_id);
  EXPECT_EQ(draw.details.at("framebuffer").get<uint32_t>(), fb_id);
  EXPECT_EQ(draw.details.at("vertex_count").get<uint32_t>(), 3u);
  EXPECT_EQ(draw.details.at("instance_count").get<uint32_t>(), 1u);
  EXPECT_EQ(draw.details.at("swapchain_image_index").get<uint32_t>(), 0u);

  const EventRecord& indexed = doc.events[3];
  ASSERT_EQ(indexed.kind, "draw");
  EXPECT_EQ(indexed.name, "DrawIndexed");
  EXPECT_EQ(indexed.details.at("index_count").get<uint32_t>(), 36u);
  EXPECT_EQ(indexed.details.at("first_index").get<uint32_t>(), 0u);
  EXPECT_EQ(indexed.details.at("vertex_offset").get<int32_t>(), 0);
  EXPECT_EQ(indexed.details.at("pipeline").get<uint32_t>(), pipeline_id);

  const EventRecord& dispatch = doc.events[4];
  ASSERT_EQ(dispatch.kind, "dispatch");
  EXPECT_EQ(dispatch.details.at("group_count_x").get<uint32_t>(), 4u);
  EXPECT_EQ(dispatch.details.at("group_count_y").get<uint32_t>(), 2u);
  EXPECT_EQ(dispatch.details.at("group_count_z").get<uint32_t>(), 1u);
  EXPECT_EQ(dispatch.details.at("pipeline").get<uint32_t>(), pipeline_id);

  EXPECT_EQ(doc.events[5].kind, "render_pass");
  EXPECT_EQ(doc.events[5].name, "EndRenderPass");
  EXPECT_EQ(doc.events[6].kind, "submit");
  EXPECT_EQ(doc.events[6].details.at("queue").get<uint64_t>(), 0xC1u);
  EXPECT_EQ(doc.events[7].kind, "present");
  EXPECT_EQ(doc.events[7].name, "QueuePresentKHR");
  EXPECT_EQ(doc.events[7].details.at("swapchain").get<uint32_t>(), swapchain_id);
  EXPECT_EQ(doc.events[7].details.at("image_index").get<uint32_t>(), 0u);

  for (size_t i = 1; i < doc.events.size(); ++i) {
    EXPECT_GE(doc.events[i].timestamp_ns, doc.events[i - 1].timestamp_ns);
  }
  EXPECT_GE(doc.events.back().timestamp_ns, doc.frame.begin_ns);
}

TEST(VulkanCaptureState, MultiFrameCaptureStopsAfterRequestedFrames) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t swapchain_id =
      state.register_resource(0x10, make_resource("swapchain", "swapchain"));
  const uint32_t pipeline_id =
      state.register_resource(0x11, make_resource("pipeline", "pipeline"));
  state.bind_pipeline(0x20, pipeline_id);

  ASSERT_TRUE(state.begin_capture(2u));
  for (uint32_t frame = 0; frame < 2; ++frame) {
    state.record_acquire_next_image(swapchain_id, frame);
    state.record_draw(0x20, 3u, 1u, 0u, 0u);
    state.record_present(swapchain_id, frame);
  }
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 0u);

  // Events after the final frame must not be recorded.
  state.record_draw(0x20, 3u, 1u, 0u, 0u);
  state.record_present(swapchain_id, 0u);

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 6u);
  EXPECT_EQ(doc.events[0].kind, "acquire");
  EXPECT_EQ(doc.events[1].kind, "draw");
  EXPECT_EQ(doc.events[2].kind, "present");
  EXPECT_EQ(doc.events[3].kind, "acquire");
  EXPECT_EQ(doc.events[4].kind, "draw");
  EXPECT_EQ(doc.events[5].kind, "present");
  EXPECT_EQ(doc.events[3].details.at("image_index").get<uint32_t>(), 1u);
  EXPECT_EQ(doc.frame.index, 1u);
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);
}

TEST(VulkanCaptureState, StopBeforeCompletionWritesIncompleteCaptureWithWarning) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t swapchain_id =
      state.register_resource(0x1, make_resource("swapchain", "swapchain"));

  ASSERT_TRUE(state.begin_capture(3u));
  state.record_acquire_next_image(swapchain_id, 0u);
  state.record_draw(0x5, 3u, 1u, 0u, 0u);
  state.stop_capture();

  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_FALSE(doc.complete);
  EXPECT_EQ(doc.events.size(), 2u);
  ASSERT_FALSE(doc.warnings.empty());
  EXPECT_NE(doc.warnings.front().find("no Present"), std::string::npos);

  // Stopping again is a harmless no-op.
  state.stop_capture();
  EXPECT_FALSE(state.capture_active());
}

TEST(VulkanCaptureState, CancelActiveCaptureWritesIncompleteWithCancelWarning) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t swapchain_id =
      state.register_resource(0x1, make_resource("swapchain", "swapchain"));

  ASSERT_TRUE(state.begin_capture(3u));
  state.record_acquire_next_image(swapchain_id, 0u);
  state.record_draw(0x5, 3u, 1u, 0u, 0u);
  state.cancel_capture();

  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_FALSE(doc.complete);
  EXPECT_EQ(doc.events.size(), 2u);
  ASSERT_FALSE(doc.warnings.empty());
  EXPECT_NE(doc.warnings.front().find("capture cancelled by user"),
            std::string::npos);

  // Repeating cancel is a harmless no-op.
  state.cancel_capture();
  EXPECT_FALSE(state.capture_active());
}

TEST(VulkanCaptureState, CancelAfterCompletePreservesCompletedState) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t swapchain_id =
      state.register_resource(0x1, make_resource("swapchain", "swapchain"));

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_acquire_next_image(swapchain_id, 0u);
  state.record_present(swapchain_id, 0u);
  ASSERT_TRUE(state.capture_complete());

  state.cancel_capture();
  EXPECT_TRUE(state.capture_finished());
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
}

TEST(VulkanCaptureState, BoundaryCaptureSkipsPresentWithoutFrameWork) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t swapchain_id =
      state.register_resource(0x1, make_resource("swapchain", "swapchain"));

  ASSERT_TRUE(state.begin_capture(1u, true));
  // A Present with no recorded frame work (another in-process context) must
  // not become a present-only completed frame.
  state.record_present(swapchain_id, 0u);
  EXPECT_TRUE(state.capture_active());
  EXPECT_FALSE(state.capture_finished());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_FALSE(fs::exists(dir.path / "capture.json"));
  state.record_present(swapchain_id, 1u);
  EXPECT_TRUE(state.capture_active());

  // The target's next complete frame starts with acquire and is recorded.
  state.record_acquire_next_image(swapchain_id, 2u);
  state.record_present(swapchain_id, 2u);
  EXPECT_TRUE(state.capture_complete());
  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 2u);
  EXPECT_EQ(doc.events[0].kind, "acquire");
  EXPECT_EQ(doc.events[1].kind, "present");
  EXPECT_EQ(doc.events[1].details.at("image_index").get<uint32_t>(), 2u);
}

TEST(VulkanCaptureState, BoundaryCaptureSkippedPresentDoesNotUpdateSwapchainState) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t swapchain_a =
      state.register_resource(0x1, make_resource("swapchain", "target_swapchain"));
  const uint32_t swapchain_b =
      state.register_resource(0x2, make_resource("swapchain", "foreign_swapchain"));

  // Pre-capture acquire from the target context establishes its state.
  state.record_acquire_next_image(swapchain_a, 0u);
  ASSERT_TRUE(state.begin_capture(1u, true));

  // A skipped empty Present from another swapchain must not overwrite the
  // current swapchain/image state used by subsequent frame events.
  state.record_present(swapchain_b, 5u);
  EXPECT_TRUE(state.capture_active());

  state.record_render_pass_begin(0x40u, 0x41u, 0x42u, 2u, 2u);
  state.record_present(swapchain_a, 0u);
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 2u);
  EXPECT_EQ(doc.events[0].kind, "render_pass");
  EXPECT_EQ(doc.events[0].details.at("swapchain").get<uint32_t>(),
            swapchain_a);
  EXPECT_EQ(doc.events[0].details.at("swapchain_image_index").get<uint32_t>(),
            0u);
  EXPECT_EQ(doc.events[1].details.at("swapchain").get<uint32_t>(),
            swapchain_a);
}

TEST(VulkanCaptureState, CancelBeforeStartRejectsAnyLaterCapture) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  state.cancel_capture();
  EXPECT_TRUE(state.capture_finished());
  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_NE(state.last_error().find("only one capture"), std::string::npos)
      << state.last_error();
  EXPECT_FALSE(fs::exists(dir.path / "capture.json"));
  EXPECT_FALSE(fs::exists(dir.path / "capture.pccap"));
}

TEST(VulkanCaptureState, ResourcesRegisteredDuringCaptureAreWritten) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t first_id =
      state.register_resource(0x1, make_resource("buffer", "before"));
  ASSERT_TRUE(state.begin_capture(1u));
  const uint32_t second_id =
      state.register_resource(0x2, make_resource("buffer", "during"));
  ASSERT_NE(second_id, first_id);
  EXPECT_EQ(state.register_resource(0x1, make_resource("buffer", "again")),
            first_id);
  state.record_present(0x30u, 0u);

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.resources.size(), 2u);
  EXPECT_EQ(doc.resources[0].id, first_id);
  EXPECT_EQ(doc.resources[0].name, "before");
  EXPECT_EQ(doc.resources[1].id, second_id);
  EXPECT_EQ(doc.resources[1].name, "during");
}

TEST(VulkanCaptureState, WriteFailureDuringEventLeavesCaptureIncomplete) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t swapchain_id =
      state.register_resource(0x1, make_resource("swapchain", "swapchain"));

  ASSERT_TRUE(state.begin_capture(1u));
  state.inject_writer_failure_for_testing("synthetic event write failure");
  state.record_acquire_next_image(swapchain_id, 0u);
  EXPECT_NE(state.last_error().find("synthetic event write failure"),
            std::string::npos)
      << state.last_error();

  // The later Present must not turn the capture complete nor clear the error.
  state.record_present(swapchain_id, 0u);
  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_NE(state.last_error().find("synthetic event write failure"),
            std::string::npos)
      << state.last_error();

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_FALSE(doc.complete);
}

TEST(VulkanCaptureState, WriteFailureDuringResourceRegistrationLeavesCaptureIncomplete) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);

  ASSERT_TRUE(state.begin_capture(1u));
  state.inject_writer_failure_for_testing("synthetic resource write failure");
  const uint32_t id =
      state.register_resource(0x42, make_resource("buffer", "late_buffer"));
  ASSERT_NE(id, 0u);
  EXPECT_NE(state.last_error().find("synthetic resource write failure"),
            std::string::npos)
      << state.last_error();

  state.record_present(0x300u, 0u);
  EXPECT_FALSE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_FALSE(doc.complete);
}

TEST(VulkanCaptureState, CommandBufferStateIsIsolatedAndCleared) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t pipeline_a =
      state.register_resource(0x10, make_resource("pipeline", "a"));
  const uint32_t pipeline_b =
      state.register_resource(0x11, make_resource("pipeline", "b"));

  state.bind_pipeline(0x1, pipeline_a);
  state.bind_pipeline(0x2, pipeline_a);
  state.bind_render_pass(0x1, 5u, 6u, 640u, 480u);
  state.clear_command_buffer(0x2);
  state.bind_pipeline(0x2, pipeline_b);

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw(0x1, 3u, 1u, 0u, 0u);
  state.record_draw(0x2, 6u, 1u, 0u, 0u);
  state.record_present(0x20u, 0u);

  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 3u);
  EXPECT_EQ(doc.events[0].details.at("pipeline").get<uint32_t>(), pipeline_a);
  EXPECT_EQ(doc.events[0].details.at("render_pass").get<uint32_t>(), 5u);
  EXPECT_EQ(doc.events[0].details.at("framebuffer").get<uint32_t>(), 6u);
  EXPECT_EQ(doc.events[1].details.at("pipeline").get<uint32_t>(), pipeline_b);
  EXPECT_EQ(doc.events[1].details.at("render_pass").get<uint32_t>(), 0u);
}

TEST(VulkanCaptureState, SecondTriggerAfterCaptureOrStopIsRejected) {
  TempDir dir;
  VulkanCaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_FALSE(state.capture_finished());

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_present(0x10u, 0u);
  EXPECT_TRUE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_NE(state.last_error().find("only one capture"), std::string::npos)
      << state.last_error();

  TempDir dir2;
  VulkanCaptureState stopped;
  stopped.set_capture_directory(dir2.path);
  ASSERT_TRUE(stopped.begin_capture(3u));
  stopped.stop_capture();
  EXPECT_TRUE(stopped.capture_finished());
  EXPECT_FALSE(stopped.capture_complete());
  EXPECT_FALSE(stopped.begin_capture(1u));
  EXPECT_NE(stopped.last_error().find("only one capture"), std::string::npos)
      << stopped.last_error();
}

namespace {

void dummyLayerProc() {}

perfcattle::vk_negotiate::ProcAddress fakeGetInstanceProcAddr(void*,
                                                              const char*) {
  return &dummyLayerProc;
}

perfcattle::vk_negotiate::ProcAddress fakeGetDeviceProcAddr(void*, const char*) {
  return &dummyLayerProc;
}

perfcattle::vk_negotiate::ProcAddress fakeGetPhysicalDeviceProcAddr(
    void*, const char*) {
  return &dummyLayerProc;
}

}  // namespace

TEST(VulkanLayerNegotiate, StructMatchesCanonicalAbiLayout) {
  using perfcattle::vk_negotiate::NegotiateLayerInterface;
  static_assert(offsetof(NegotiateLayerInterface, sType) == 0);
  static_assert(offsetof(NegotiateLayerInterface, pNext) == 8);
  static_assert(offsetof(NegotiateLayerInterface, loaderLayerInterfaceVersion) == 16);
  static_assert(offsetof(NegotiateLayerInterface, pfnGetInstanceProcAddr) == 24);
  static_assert(offsetof(NegotiateLayerInterface, pfnGetDeviceProcAddr) == 32);
  static_assert(offsetof(NegotiateLayerInterface, pfnGetPhysicalDeviceProcAddr) == 40);
  static_assert(sizeof(NegotiateLayerInterface) == 48);
  EXPECT_EQ(perfcattle::vk_negotiate::kLayerNegotiateInterfaceStruct, 1);
  EXPECT_EQ(perfcattle::vk_negotiate::kLayerNegotiateUninitialized, 0);
  EXPECT_EQ(perfcattle::vk_negotiate::kMinSupportedVersion, 1u);
  EXPECT_EQ(perfcattle::vk_negotiate::kMaxSupportedVersion, 2u);
}

TEST(VulkanLayerNegotiate, NegotiatesV2AndClampsHigherVersions) {
  using namespace perfcattle::vk_negotiate;
  int sentinel = 42;
  NegotiateLayerInterface version{};
  version.sType = kLayerNegotiateInterfaceStruct;
  version.pNext = &sentinel;
  version.loaderLayerInterfaceVersion = 2;
  EXPECT_EQ(Negotiate(&version, &fakeGetInstanceProcAddr,
                      &fakeGetDeviceProcAddr, &fakeGetPhysicalDeviceProcAddr),
            kResultSuccess);
  EXPECT_EQ(version.loaderLayerInterfaceVersion, 2u);
  EXPECT_EQ(version.pNext, &sentinel);
  EXPECT_EQ(version.pfnGetInstanceProcAddr, &fakeGetInstanceProcAddr);
  EXPECT_EQ(version.pfnGetDeviceProcAddr, &fakeGetDeviceProcAddr);
  EXPECT_EQ(version.pfnGetPhysicalDeviceProcAddr,
            &fakeGetPhysicalDeviceProcAddr);

  NegotiateLayerInterface higher{};
  higher.sType = kLayerNegotiateInterfaceStruct;
  higher.loaderLayerInterfaceVersion = 7;
  EXPECT_EQ(Negotiate(&higher, &fakeGetInstanceProcAddr, &fakeGetDeviceProcAddr,
                      &fakeGetPhysicalDeviceProcAddr),
            kResultSuccess);
  EXPECT_EQ(higher.loaderLayerInterfaceVersion, 2u);
  EXPECT_EQ(higher.pfnGetPhysicalDeviceProcAddr,
            &fakeGetPhysicalDeviceProcAddr);
}

TEST(VulkanLayerNegotiate, VersionOneSetsProcAddressesWithoutPhysicalLookup) {
  using namespace perfcattle::vk_negotiate;
  NegotiateLayerInterface version{};
  version.sType = kLayerNegotiateInterfaceStruct;
  version.loaderLayerInterfaceVersion = 1;
  EXPECT_EQ(Negotiate(&version, &fakeGetInstanceProcAddr,
                      &fakeGetDeviceProcAddr, &fakeGetPhysicalDeviceProcAddr),
            kResultSuccess);
  EXPECT_EQ(version.loaderLayerInterfaceVersion, 1u);
  EXPECT_EQ(version.pfnGetInstanceProcAddr, &fakeGetInstanceProcAddr);
  EXPECT_EQ(version.pfnGetDeviceProcAddr, &fakeGetDeviceProcAddr);
  EXPECT_EQ(version.pfnGetPhysicalDeviceProcAddr, nullptr);
}

TEST(VulkanLayerNegotiate, RejectsBadStructTypeAndUnsupportedVersion) {
  using namespace perfcattle::vk_negotiate;
  NegotiateLayerInterface wrong_type{};
  wrong_type.sType = kLayerNegotiateUninitialized;
  wrong_type.pNext = reinterpret_cast<void*>(0x1234);
  wrong_type.loaderLayerInterfaceVersion = 2;
  wrong_type.pfnGetInstanceProcAddr = nullptr;
  EXPECT_EQ(Negotiate(&wrong_type, &fakeGetInstanceProcAddr,
                      &fakeGetDeviceProcAddr, &fakeGetPhysicalDeviceProcAddr),
            kResultErrorInitializationFailed);
  EXPECT_EQ(wrong_type.loaderLayerInterfaceVersion, 2u);
  EXPECT_EQ(wrong_type.pNext, reinterpret_cast<void*>(0x1234));
  EXPECT_EQ(wrong_type.pfnGetInstanceProcAddr, nullptr);

  NegotiateLayerInterface version_zero{};
  version_zero.sType = kLayerNegotiateInterfaceStruct;
  version_zero.loaderLayerInterfaceVersion = 0;
  EXPECT_EQ(Negotiate(&version_zero, &fakeGetInstanceProcAddr,
                      &fakeGetDeviceProcAddr, &fakeGetPhysicalDeviceProcAddr),
            kResultErrorInitializationFailed);
  EXPECT_EQ(version_zero.loaderLayerInterfaceVersion, 0u);
  EXPECT_EQ(version_zero.pfnGetInstanceProcAddr, nullptr);

  EXPECT_EQ(Negotiate(nullptr, &fakeGetInstanceProcAddr,
                      &fakeGetDeviceProcAddr, &fakeGetPhysicalDeviceProcAddr),
            kResultErrorInitializationFailed);
}
