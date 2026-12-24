#include <gtest/gtest.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "capture_reader.h"
#include "d3d12_capture_state.h"

#include <atomic>
#include <cstdint>
#include <filesystem>
#include <string>
#include <system_error>
#include <vector>

namespace {

using perfcattle::AdapterInfo;
using perfcattle::CaptureDocument;
using perfcattle::CaptureReader;
using perfcattle::D3D12BarrierRecord;
using perfcattle::D3D12CaptureState;
using perfcattle::EventRecord;
using perfcattle::ResourceRecord;

std::filesystem::path unique_temp_dir(const wchar_t* prefix) {
  static std::atomic<uint32_t> counter{0};
  const uint32_t index = counter.fetch_add(1);
  return std::filesystem::temp_directory_path() /
         (std::wstring(prefix) + L"_" +
          std::to_wstring(static_cast<unsigned long>(GetCurrentProcessId())) + L"_" +
          std::to_wstring(index));
}

struct TempDir {
  std::filesystem::path path = unique_temp_dir(L"perfcattle_d3d12_state");

  TempDir() {
    std::error_code ec;
    std::filesystem::remove_all(path, ec);
  }
  ~TempDir() {
    std::error_code ec;
    std::filesystem::remove_all(path, ec);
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

std::vector<uint32_t> json_id_array(const nlohmann::json& details,
                                    const char* key) {
  std::vector<uint32_t> ids;
  if (!details.contains(key) || !details.at(key).is_array()) {
    return ids;
  }
  for (const auto& item : details.at(key)) {
    ids.push_back(item.get<uint32_t>());
  }
  return ids;
}

}  // namespace

TEST(D3D12CaptureState, ResourceRegistrationIsIdempotentAndStable) {
  D3D12CaptureState state;
  ResourceRecord first = make_resource("buffer", "upload");
  first.length = 64;
  ResourceRecord duplicate = make_resource("buffer", "upload_duplicate");
  duplicate.length = 999;

  const uint32_t id1 = state.register_resource(0x1000, first);
  ASSERT_NE(id1, 0u);
  EXPECT_EQ(state.register_resource(0x1000, duplicate), id1);

  ResourceRecord texture = make_resource("texture2d", "backbuffer");
  texture.width = 256;
  texture.height = 256;
  const uint32_t id2 = state.register_resource(0x2000, texture);
  ASSERT_NE(id2, 0u);
  EXPECT_NE(id2, id1);

  EXPECT_EQ(state.find_resource(0x1000), id1);
  EXPECT_EQ(state.find_resource(0x2000), id2);
  EXPECT_EQ(state.find_resource(0x9999), 0u);

  // Key 0 is anonymous and always allocates a fresh ID.
  const uint32_t anonymous_a =
      state.register_resource(0, make_resource("descriptor_heap", "a"));
  const uint32_t anonymous_b =
      state.register_resource(0, make_resource("descriptor_heap", "b"));
  EXPECT_NE(anonymous_a, 0u);
  EXPECT_NE(anonymous_b, 0u);
  EXPECT_NE(anonymous_a, anonymous_b);
}

TEST(D3D12CaptureState, TriggerRejectsZeroFramesAndInvalidConfiguration) {
  D3D12CaptureState state;
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_FALSE(state.last_error().empty());
  EXPECT_FALSE(state.capture_active());

  TempDir dir;
  state.set_capture_directory(dir.path);
  EXPECT_FALSE(state.begin_capture(0u));
  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.last_error().empty());

  ASSERT_TRUE(state.begin_capture(1u));
  EXPECT_TRUE(state.capture_active());
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_FALSE(state.last_error().empty());
  state.stop_capture();
  EXPECT_FALSE(state.capture_active());
}

TEST(D3D12CaptureState, ClearDrawPresentRecordsBoundStateAndCompletes) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);
  state.set_adapter(AdapterInfo{0x10DEu, 0x2684u, "Test D3D12 Adapter"});

  ResourceRecord backbuffer = make_resource("texture2d", "backbuffer");
  backbuffer.width = 256;
  backbuffer.height = 256;
  backbuffer.format = "R8G8B8A8_UNORM";
  const uint32_t tex_id = state.register_resource(0x100, backbuffer);
  const uint32_t rtv_id =
      state.register_resource(0x101, make_resource("rtv", "backbuffer_rtv"));
  const uint32_t dsv_id =
      state.register_resource(0x102, make_resource("dsv", "depth_dsv"));
  const uint32_t pso_id = state.register_resource(
      0x103, make_resource("pipeline_state", "triangle_pso"));
  const uint32_t root_id = state.register_resource(
      0x104, make_resource("root_signature", "root"));
  const uint32_t heap_id = state.register_resource(
      0x105, make_resource("descriptor_heap", "rtv_heap"));
  const uint64_t cmd_key = 0x9000;
  const uint64_t queue_key = 0x9100;
  const uint32_t cmd_id = state.register_resource(
      cmd_key, make_resource("command_list", "graphics_list"));
  const uint32_t queue_id = state.register_resource(
      queue_key, make_resource("command_queue", "queue"));
  const uint32_t swap_id =
      state.register_resource(0x108, make_resource("swapchain", "swapchain"));

  // Bind state before the trigger: the capture must still see it.
  state.bind_pipeline_state(cmd_key, pso_id);
  state.bind_graphics_root_signature(cmd_key, root_id);
  state.bind_render_targets(cmd_key, {rtv_id}, dsv_id);
  state.bind_descriptor_heaps(cmd_key, {heap_id});
  state.bind_primitive_topology(cmd_key, 4u);

  ASSERT_TRUE(state.begin_capture(1u)) << state.last_error();

  const float color[4] = {0.1f, 0.2f, 0.3f, 1.0f};
  state.record_clear_rtv(cmd_key, rtv_id, color, 1u);
  state.record_draw(cmd_key, "DrawInstanced", 3u, 0u, 0u, 0u, 0, 1u, 0u);
  state.record_execute_command_lists(queue_key, {cmd_id});
  state.record_present(swap_id, 1u, 0u);

  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_TRUE(doc.complete);
  EXPECT_EQ(doc.api, perfcattle::Api::D3D12);
  EXPECT_EQ(doc.adapter.vendor_id, 0x10DEu);
  EXPECT_EQ(doc.adapter.device_id, 0x2684u);
  EXPECT_EQ(doc.adapter.description, "Test D3D12 Adapter");
  EXPECT_EQ(doc.frame.index, 0u);
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);

  ASSERT_GE(doc.resources.size(), 9u);
  EXPECT_NE(find_resource(doc, tex_id), nullptr);
  EXPECT_NE(find_resource(doc, pso_id), nullptr);
  EXPECT_NE(find_resource(doc, root_id), nullptr);
  EXPECT_NE(find_resource(doc, heap_id), nullptr);
  EXPECT_NE(find_resource(doc, cmd_id), nullptr);
  EXPECT_NE(find_resource(doc, queue_id), nullptr);

  ASSERT_EQ(doc.events.size(), 4u);
  const EventRecord& clear = doc.events[0];
  EXPECT_EQ(clear.kind, "clear");
  EXPECT_EQ(clear.name, "ClearRenderTargetView");
  EXPECT_EQ(clear.details.at("rtv").get<uint32_t>(), rtv_id);
  EXPECT_EQ(clear.details.at("command_list").get<uint32_t>(), cmd_id);
  const auto& clear_color = clear.details.at("color");
  ASSERT_TRUE(clear_color.is_array());
  ASSERT_EQ(clear_color.size(), 4u);
  EXPECT_NEAR(clear_color[0].get<float>(), 0.1f, 1e-6f);
  EXPECT_NEAR(clear_color[3].get<float>(), 1.0f, 1e-6f);
  EXPECT_EQ(clear.details.value("num_rects", 0u), 1u);

  const EventRecord& draw = doc.events[1];
  ASSERT_EQ(draw.kind, "draw");
  EXPECT_EQ(draw.name, "DrawInstanced");
  EXPECT_EQ(draw.details.at("vertex_count").get<uint32_t>(), 3u);
  EXPECT_EQ(draw.details.at("instance_count").get<uint32_t>(), 1u);
  EXPECT_EQ(draw.details.at("pipeline_state").get<uint32_t>(), pso_id);
  EXPECT_EQ(draw.details.at("root_signature").get<uint32_t>(), root_id);
  EXPECT_EQ(json_id_array(draw.details, "render_targets"),
            (std::vector<uint32_t>{rtv_id}));
  EXPECT_EQ(draw.details.at("depth_stencil").get<uint32_t>(), dsv_id);
  EXPECT_EQ(json_id_array(draw.details, "descriptor_heaps"),
            (std::vector<uint32_t>{heap_id}));
  EXPECT_EQ(draw.details.at("topology").get<std::string>(), "trianglelist");
  EXPECT_EQ(draw.details.at("command_list").get<uint32_t>(), cmd_id);

  const EventRecord& execute = doc.events[2];
  EXPECT_EQ(execute.kind, "execute_command_lists");
  EXPECT_EQ(execute.name, "ExecuteCommandLists");
  EXPECT_EQ(execute.details.at("command_list_count").get<uint32_t>(), 1u);
  EXPECT_EQ(json_id_array(execute.details, "command_lists"),
            (std::vector<uint32_t>{cmd_id}));

  EXPECT_EQ(doc.events[3].kind, "present");
  EXPECT_EQ(doc.events[3].name, "Present");
  EXPECT_EQ(doc.events[3].details.at("swapchain").get<uint32_t>(), swap_id);
  EXPECT_EQ(doc.events[3].details.at("sync_interval").get<uint32_t>(), 1u);

  for (size_t i = 1; i < doc.events.size(); ++i) {
    EXPECT_GE(doc.events[i].timestamp_ns, doc.events[i - 1].timestamp_ns);
  }
  EXPECT_GE(doc.events[3].timestamp_ns, doc.frame.begin_ns);
}

TEST(D3D12CaptureState, MultiFrameCaptureStopsAfterRequestedFrames) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets(0x10, {rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(2u));
  const float color[4] = {0.0f, 0.0f, 0.0f, 1.0f};

  state.record_clear_rtv(0x10, rtv_id, color);
  state.record_draw(0x10, "DrawInstanced", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x20u, 0u, 0u);

  EXPECT_TRUE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 1u);
  EXPECT_EQ(state.current_frame_index(), 1u);

  state.record_clear_rtv(0x10, rtv_id, color);
  state.record_draw(0x10, "DrawInstanced", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x20u, 0u, 0u);

  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 0u);

  // Events after the final frame must not be recorded.
  state.record_clear_rtv(0x10, rtv_id, color);
  state.record_draw(0x10, "DrawInstanced", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x20u, 0u, 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 6u);
  EXPECT_EQ(doc.events[0].kind, "clear");
  EXPECT_EQ(doc.events[1].kind, "draw");
  EXPECT_EQ(doc.events[2].kind, "present");
  EXPECT_EQ(doc.events[3].kind, "clear");
  EXPECT_EQ(doc.events[4].kind, "draw");
  EXPECT_EQ(doc.events[5].kind, "present");
  EXPECT_EQ(doc.frame.index, 1u);
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);
}

TEST(D3D12CaptureState, StopBeforeCompletionWritesIncompleteCaptureWithWarning) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets(0x10, {rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(3u));
  const float color[4] = {1.0f, 0.0f, 0.0f, 1.0f};
  state.record_clear_rtv(0x10, rtv_id, color);
  state.record_draw(0x10, "DrawInstanced", 3u, 0u, 0u, 0u, 0, 1u);
  state.stop_capture();

  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_FALSE(doc.complete);
  EXPECT_EQ(doc.events.size(), 2u);
  EXPECT_FALSE(doc.warnings.empty());

  // Stopping again is a harmless no-op.
  state.stop_capture();
  EXPECT_FALSE(state.capture_active());
}

TEST(D3D12CaptureState, DispatchRecordsGroupCountsAndBoundPipeline) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t pso_id =
      state.register_resource(0x10, make_resource("pipeline_state", "compute"));
  const uint32_t root_id =
      state.register_resource(0x11, make_resource("root_signature", "compute_root"));
  const uint32_t heap_id =
      state.register_resource(0x12, make_resource("descriptor_heap", "srv_heap"));
  state.bind_pipeline_state(0x20, pso_id);
  state.bind_compute_root_signature(0x20, root_id);
  state.bind_descriptor_heaps(0x20, {heap_id});

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_dispatch(0x20, 8u, 4u, 2u);
  state.record_present(0x30u, 0u, 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 2u);
  const EventRecord& dispatch = doc.events[0];
  ASSERT_EQ(dispatch.kind, "dispatch");
  EXPECT_EQ(dispatch.name, "Dispatch");
  EXPECT_EQ(dispatch.details.at("thread_group_count_x").get<uint32_t>(), 8u);
  EXPECT_EQ(dispatch.details.at("thread_group_count_y").get<uint32_t>(), 4u);
  EXPECT_EQ(dispatch.details.at("thread_group_count_z").get<uint32_t>(), 2u);
  EXPECT_EQ(dispatch.details.at("pipeline_state").get<uint32_t>(), pso_id);
  EXPECT_EQ(dispatch.details.at("root_signature").get<uint32_t>(), root_id);
  EXPECT_EQ(json_id_array(dispatch.details, "descriptor_heaps"),
            (std::vector<uint32_t>{heap_id}));
  EXPECT_EQ(doc.events[1].kind, "present");
}

TEST(D3D12CaptureState, BarrierAndRenderPassEventsRecordDetails) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t tex_id =
      state.register_resource(0x1, make_resource("texture2d", "rt"));

  ASSERT_TRUE(state.begin_capture(1u));
  D3D12BarrierRecord transition;
  transition.type = 0u;  // D3D12_RESOURCE_BARRIER_TYPE_TRANSITION
  transition.flags = 0u;
  transition.resource_id = tex_id;
  transition.subresource = 0u;
  transition.state_before = 0u;
  transition.state_after = 4u;
  state.record_resource_barrier(0x10, {transition});
  state.record_render_pass(0x10, "BeginRenderPass", 1u);
  state.record_render_pass(0x10, "EndRenderPass", 1u);
  state.record_present(0x20u, 0u, 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 4u);
  const EventRecord& barrier = doc.events[0];
  EXPECT_EQ(barrier.kind, "barrier");
  EXPECT_EQ(barrier.name, "ResourceBarrier");
  EXPECT_EQ(barrier.details.at("barrier_count").get<uint32_t>(), 1u);
  const auto& barriers = barrier.details.at("barriers");
  ASSERT_TRUE(barriers.is_array());
  ASSERT_EQ(barriers.size(), 1u);
  EXPECT_EQ(barriers[0].at("resource").get<uint32_t>(), tex_id);
  EXPECT_EQ(barriers[0].at("state_before").get<uint32_t>(), 0u);
  EXPECT_EQ(barriers[0].at("state_after").get<uint32_t>(), 4u);
  EXPECT_EQ(doc.events[1].kind, "render_pass");
  EXPECT_EQ(doc.events[1].name, "BeginRenderPass");
  EXPECT_EQ(doc.events[2].name, "EndRenderPass");
  EXPECT_EQ(doc.events[3].kind, "present");
}

TEST(D3D12CaptureState, ResourcesRegisteredDuringCaptureAreWritten) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t first_id =
      state.register_resource(0x1, make_resource("buffer", "before"));
  ASSERT_TRUE(state.begin_capture(1u));
  const uint32_t second_id =
      state.register_resource(0x2, make_resource("buffer", "during"));
  ASSERT_NE(second_id, first_id);
  EXPECT_EQ(state.register_resource(0x1, make_resource("buffer", "again")),
            first_id);
  state.record_present(0x30u, 0u, 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.resources.size(), 2u);
  EXPECT_EQ(doc.resources[0].id, first_id);
  EXPECT_EQ(doc.resources[0].name, "before");
  EXPECT_EQ(doc.resources[1].id, second_id);
  EXPECT_EQ(doc.resources[1].name, "during");
}

TEST(D3D12CaptureState, ResetCommandListStateClearsBindings) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  const uint32_t pso_id =
      state.register_resource(0x2, make_resource("pipeline_state", "pso"));
  state.bind_render_targets(0x40, {rtv_id}, 0u);
  state.bind_pipeline_state(0x40, pso_id);
  state.reset_command_list_state(0x40);

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw(0x40, "DrawInstanced", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x50u, 0u, 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  ASSERT_GE(doc.events.size(), 1u);
  const EventRecord& draw = doc.events[0];
  EXPECT_EQ(draw.details.at("pipeline_state").get<uint32_t>(), 0u);
  EXPECT_TRUE(json_id_array(draw.details, "render_targets").empty());
}

TEST(D3D12CaptureState, StopWithNoPresentWritesSpecificNoPresentWarning) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets(0x10, {rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(1u));
  const float color[4] = {0.0f, 0.0f, 0.0f, 1.0f};
  state.record_clear_rtv(0x10, rtv_id, color);
  state.record_draw(0x10, "DrawInstanced", 3u, 0u, 0u, 0u, 0, 1u);
  state.stop_capture();

  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_FALSE(doc.complete);
  ASSERT_FALSE(doc.warnings.empty());
  bool found_no_present = false;
  for (const std::string& warning : doc.warnings) {
    if (warning.find("no Present") != std::string::npos) {
      found_no_present = true;
    }
  }
  EXPECT_TRUE(found_no_present) << nlohmann::json(doc.warnings).dump();
}

TEST(D3D12CaptureState, WriteFailureDuringEventLeavesCaptureIncomplete) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets(0x10, {rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(1u));
  state.inject_writer_failure_for_testing("synthetic event write failure");
  const float color[4] = {0.5f, 0.5f, 0.5f, 1.0f};
  state.record_clear_rtv(0x10, rtv_id, color);
  EXPECT_NE(state.last_error().find("synthetic event write failure"),
            std::string::npos)
      << state.last_error();

  state.record_present(0x300u, 0u, 0u);
  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_NE(state.last_error().find("synthetic event write failure"),
            std::string::npos)
      << state.last_error();

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_FALSE(doc.complete);
}

TEST(D3D12CaptureState,
     WriteFailureDuringResourceRegistrationLeavesCaptureIncomplete) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);

  ASSERT_TRUE(state.begin_capture(1u));
  state.inject_writer_failure_for_testing("synthetic resource write failure");
  const uint32_t id = state.register_resource(
      0x42, make_resource("buffer", "late_buffer"));
  ASSERT_NE(id, 0u);
  EXPECT_NE(state.last_error().find("synthetic resource write failure"),
            std::string::npos)
      << state.last_error();

  state.record_present(0x300u, 0u, 0u);
  EXPECT_FALSE(state.capture_complete());
  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_FALSE(doc.complete);
}

TEST(D3D12CaptureState, CaptureEndAndStopClearResourceMaps) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t first_id =
      state.register_resource(0x100, make_resource("rtv", "first"));
  ASSERT_NE(first_id, 0u);
  state.bind_render_targets(0x10, {first_id}, 0u);

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_present(0x10u, 0u, 0u);
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_EQ(state.find_resource(0x100), 0u);

  // A reused pointer key gets a fresh registration after the maps were cleared.
  const uint32_t second_id =
      state.register_resource(0x100, make_resource("rtv", "second"));
  ASSERT_NE(second_id, 0u);
  EXPECT_EQ(state.find_resource(0x100), second_id);

  D3D12CaptureState stoppable;
  stoppable.set_capture_directory(dir.path);
  ASSERT_NE(stoppable.register_resource(0x200, make_resource("rtv", "stop")),
            0u);
  ASSERT_TRUE(stoppable.begin_capture(1u));
  stoppable.stop_capture();
  EXPECT_EQ(stoppable.find_resource(0x200), 0u);
  EXPECT_FALSE(stoppable.capture_active());
}

TEST(D3D12CaptureState, SecondTriggerAfterCaptureIsRejected) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_FALSE(state.capture_finished());

  state.register_resource(0x1, make_resource("rtv", "rtv"));
  ASSERT_TRUE(state.begin_capture(1u));
  EXPECT_FALSE(state.capture_finished());
  state.record_present(0x10u, 0u, 0u);
  EXPECT_TRUE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());

  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_NE(state.last_error().find("only one capture"), std::string::npos)
      << state.last_error();
  EXPECT_TRUE(state.capture_complete());
  EXPECT_FALSE(state.capture_active());
}

TEST(D3D12CaptureState, SecondTriggerAfterStopIsRejected) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);

  ASSERT_TRUE(state.begin_capture(3u));
  state.stop_capture();
  EXPECT_TRUE(state.capture_finished());
  EXPECT_FALSE(state.capture_complete());

  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_NE(state.last_error().find("only one capture"), std::string::npos)
      << state.last_error();
  EXPECT_FALSE(state.capture_active());
}

TEST(D3D12CaptureState, Present1NameAndDetailsAreRecorded) {
  TempDir dir;
  D3D12CaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_TRUE(state.begin_capture(1u));
  const float color[4] = {0.0f, 0.0f, 0.0f, 1.0f};
  state.record_clear_rtv(0x10, 0u, color);
  state.record_present(0x30u, 0u, 0x40u, "Present1");

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 2u);
  EXPECT_EQ(doc.events[1].name, "Present1");
  EXPECT_EQ(doc.events[1].details.at("flags").get<uint32_t>(), 0x40u);
}
