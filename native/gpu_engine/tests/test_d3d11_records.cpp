#include <gtest/gtest.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "capture_reader.h"
#include "d3d11_capture_state.h"

#include <atomic>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <system_error>
#include <vector>

namespace {

using perfcattle::AdapterInfo;
using perfcattle::CaptureDocument;
using perfcattle::CaptureReader;
using perfcattle::D3D11CaptureState;
using perfcattle::D3D11VertexBufferBinding;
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
  std::filesystem::path path = unique_temp_dir(L"perfcattle_d3d11_state");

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

std::string read_file(const std::filesystem::path& path) {
  std::ifstream in(path, std::ios::binary);
  return std::string((std::istreambuf_iterator<char>(in)),
                     std::istreambuf_iterator<char>());
}

CaptureDocument read_document(const std::filesystem::path& dir) {
  CaptureDocument doc;
  EXPECT_NO_THROW(doc = CaptureReader::read(dir));
  return doc;
}

}  // namespace

TEST(D3D11CaptureState, ResourceRegistrationIsIdempotentAndStable) {
  D3D11CaptureState state;
  ResourceRecord first = make_resource("buffer", "vb");
  first.length = 64;
  ResourceRecord duplicate = make_resource("buffer", "vb_duplicate");
  duplicate.length = 999;

  const uint32_t id1 = state.register_resource(0x1000, first);
  ASSERT_NE(id1, 0u);
  const uint32_t id1_again = state.register_resource(0x1000, duplicate);
  EXPECT_EQ(id1_again, id1);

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
  const uint32_t anonymous_a = state.register_resource(0, make_resource("rtv", "a"));
  const uint32_t anonymous_b = state.register_resource(0, make_resource("rtv", "b"));
  EXPECT_NE(anonymous_a, 0u);
  EXPECT_NE(anonymous_b, 0u);
  EXPECT_NE(anonymous_a, anonymous_b);
}

TEST(D3D11CaptureState, TriggerRejectsZeroFramesAndInvalidConfiguration) {
  D3D11CaptureState state;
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
  // A second trigger while armed is rejected.
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_FALSE(state.last_error().empty());
  state.stop_capture();
  EXPECT_FALSE(state.capture_active());
}

TEST(D3D11CaptureState, ClearDrawPresentRecordsBoundStateAndCompletesCapture) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);
  state.set_adapter(AdapterInfo{0x10DEu, 0x1234u, "Test Adapter"});

  ResourceRecord backbuffer = make_resource("texture2d", "backbuffer");
  backbuffer.width = 256;
  backbuffer.height = 256;
  backbuffer.format = "R8G8B8A8_UNORM";
  const uint32_t tex_id = state.register_resource(0x100, backbuffer);

  const uint32_t rtv_id =
      state.register_resource(0x101, make_resource("rtv", "backbuffer_rtv"));
  const uint32_t dsv_id =
      state.register_resource(0x102, make_resource("dsv", "depth_dsv"));
  const uint32_t vb_id =
      state.register_resource(0x103, make_resource("buffer", "triangle_vb"));
  const uint32_t ib_id =
      state.register_resource(0x104, make_resource("buffer", "triangle_ib"));
  const uint32_t layout_id =
      state.register_resource(0x105, make_resource("input_layout", "layout"));
  const uint32_t vs_id =
      state.register_resource(0x106, make_resource("shader", "vs"));
  const uint32_t ps_id =
      state.register_resource(0x107, make_resource("shader", "ps"));
  const uint32_t srv_id =
      state.register_resource(0x108, make_resource("srv", "texture_srv"));

  // Bind state before the trigger: the capture must still see it.
  state.bind_render_targets({rtv_id}, dsv_id);
  state.bind_input_layout(layout_id);
  state.bind_vertex_buffers(
      0u, {{0u, vb_id, 8u, 0u}});
  state.bind_index_buffer(ib_id, 57u, 0u);
  state.bind_vertex_shader(vs_id);
  state.bind_pixel_shader(ps_id);
  state.bind_primitive_topology(4u);
  state.bind_ps_shader_resources(0u, {srv_id});

  ASSERT_TRUE(state.begin_capture(1u)) << state.last_error();

  const float color[4] = {0.1f, 0.2f, 0.3f, 1.0f};
  state.record_clear_rtv(rtv_id, color);
  state.record_clear_dsv(dsv_id, 1u, 1.0f, 0u);
  state.record_draw("DrawIndexed", 0u, 3u, 0u, 0u, 0, 1u);
  state.record_present(0x300u, 0u, 0u);

  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_TRUE(doc.complete);
  EXPECT_EQ(doc.api, perfcattle::Api::D3D11);
  EXPECT_EQ(doc.adapter.vendor_id, 0x10DEu);
  EXPECT_EQ(doc.adapter.device_id, 0x1234u);
  EXPECT_EQ(doc.adapter.description, "Test Adapter");
  EXPECT_EQ(doc.frame.index, 0u);
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);

  // All resources registered before the trigger are present, in ID order.
  ASSERT_GE(doc.resources.size(), 9u);
  EXPECT_NE(find_resource(doc, tex_id), nullptr);
  EXPECT_NE(find_resource(doc, rtv_id), nullptr);
  EXPECT_NE(find_resource(doc, srv_id), nullptr);

  ASSERT_EQ(doc.events.size(), 4u);
  EXPECT_EQ(doc.events[0].kind, "clear");
  EXPECT_EQ(doc.events[0].name, "ClearRenderTargetView");
  EXPECT_EQ(doc.events[0].details.at("rtv").get<uint32_t>(), rtv_id);
  const auto& clear_color = doc.events[0].details.at("color");
  ASSERT_TRUE(clear_color.is_array());
  ASSERT_EQ(clear_color.size(), 4u);
  EXPECT_NEAR(clear_color[0].get<float>(), 0.1f, 1e-6f);
  EXPECT_NEAR(clear_color[3].get<float>(), 1.0f, 1e-6f);

  EXPECT_EQ(doc.events[1].kind, "clear");
  EXPECT_EQ(doc.events[1].name, "ClearDepthStencilView");
  EXPECT_EQ(doc.events[1].details.at("dsv").get<uint32_t>(), dsv_id);
  EXPECT_EQ(doc.events[1].details.at("flags").get<uint32_t>(), 1u);
  EXPECT_NEAR(doc.events[1].details.at("depth").get<float>(), 1.0f, 1e-6f);
  EXPECT_EQ(doc.events[1].details.at("stencil").get<uint32_t>(), 0u);

  const EventRecord& draw = doc.events[2];
  ASSERT_EQ(draw.kind, "draw");
  EXPECT_EQ(draw.name, "DrawIndexed");
  EXPECT_EQ(draw.details.at("index_count").get<uint32_t>(), 3u);
  EXPECT_EQ(draw.details.at("vertex_count").get<uint32_t>(), 0u);
  EXPECT_EQ(draw.details.at("start_index").get<uint32_t>(), 0u);
  EXPECT_EQ(draw.details.at("base_vertex").get<int32_t>(), 0);
  EXPECT_EQ(draw.details.at("instance_count").get<uint32_t>(), 1u);
  EXPECT_EQ(draw.details.at("topology").get<std::string>(), "trianglelist");
  EXPECT_EQ(json_id_array(draw.details, "render_targets"),
            (std::vector<uint32_t>{rtv_id}));
  EXPECT_EQ(draw.details.at("depth_stencil").get<uint32_t>(), dsv_id);
  EXPECT_EQ(json_id_array(draw.details, "vertex_buffers"),
            (std::vector<uint32_t>{vb_id}));
  EXPECT_EQ(json_id_array(draw.details, "vertex_buffer_strides"),
            (std::vector<uint32_t>{8u}));
  EXPECT_EQ(json_id_array(draw.details, "vertex_buffer_offsets"),
            (std::vector<uint32_t>{0u}));
  EXPECT_EQ(draw.details.at("index_buffer").get<uint32_t>(), ib_id);
  EXPECT_EQ(draw.details.at("input_layout").get<uint32_t>(), layout_id);
  EXPECT_EQ(draw.details.at("vertex_shader").get<uint32_t>(), vs_id);
  EXPECT_EQ(draw.details.at("pixel_shader").get<uint32_t>(), ps_id);
  EXPECT_EQ(json_id_array(draw.details, "shader_resources"),
            (std::vector<uint32_t>{srv_id}));

  EXPECT_EQ(doc.events[3].kind, "present");
  EXPECT_EQ(doc.events[3].name, "Present");
  EXPECT_EQ(doc.events[3].details.at("swapchain").get<uint32_t>(), 0x300u);

  for (size_t i = 1; i < doc.events.size(); ++i) {
    EXPECT_GE(doc.events[i].timestamp_ns, doc.events[i - 1].timestamp_ns);
  }
  EXPECT_GE(doc.events[3].timestamp_ns, doc.frame.begin_ns);
}

TEST(D3D11CaptureState, MultiFrameCaptureStopsAfterRequestedFrames) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets({rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(2u));
  const float color[4] = {0.0f, 0.0f, 0.0f, 1.0f};

  state.record_clear_rtv(rtv_id, color);
  state.record_draw("Draw", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x10u, 0u, 0u);

  EXPECT_TRUE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 1u);
  EXPECT_EQ(state.current_frame_index(), 1u);

  state.record_clear_rtv(rtv_id, color);
  state.record_draw("Draw", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x10u, 0u, 0u);

  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 0u);

  // Events after the final frame must not be recorded.
  state.record_clear_rtv(rtv_id, color);
  state.record_draw("Draw", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x10u, 0u, 0u);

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

TEST(D3D11CaptureState, StopBeforeCompletionWritesIncompleteCaptureWithWarning) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets({rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(3u));
  const float color[4] = {1.0f, 0.0f, 0.0f, 1.0f};
  state.record_clear_rtv(rtv_id, color);
  state.record_draw("Draw", 3u, 0u, 0u, 0u, 0, 1u);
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

TEST(D3D11CaptureState, DispatchRecordsGroupCountsAndComputeShader) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t cs_id =
      state.register_resource(0x10, make_resource("shader", "cs"));
  const uint32_t srv_id =
      state.register_resource(0x11, make_resource("srv", "cs_srv"));
  state.bind_compute_shader(cs_id);
  state.bind_cs_shader_resources(0u, {srv_id});

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_dispatch("Dispatch", 8u, 4u, 2u);
  state.record_present(0x20u, 0u, 0u);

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
  EXPECT_EQ(dispatch.details.at("compute_shader").get<uint32_t>(), cs_id);
  EXPECT_EQ(json_id_array(dispatch.details, "shader_resources"),
            (std::vector<uint32_t>{srv_id}));
  EXPECT_EQ(doc.events[1].kind, "present");
}

TEST(D3D11CaptureState, ResourcesRegisteredDuringCaptureAreWritten) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t first_id =
      state.register_resource(0x1, make_resource("buffer", "before"));
  ASSERT_TRUE(state.begin_capture(1u));
  const uint32_t second_id =
      state.register_resource(0x2, make_resource("buffer", "during"));
  ASSERT_NE(second_id, first_id);
  // Re-registering a known key during capture does not duplicate the record.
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

TEST(D3D11CaptureState, VertexBufferUnbindRemovesSlot) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t vb0 = state.register_resource(0x1, make_resource("buffer", "vb0"));
  const uint32_t vb1 = state.register_resource(0x2, make_resource("buffer", "vb1"));

  // Bind slots 0 and 1; then unbind slot 0 while keeping slot 1.
  state.bind_vertex_buffers(0u, {{0u, vb0, 4u, 0u}, {1u, vb1, 8u, 0u}});
  state.bind_vertex_buffers(0u, {{0u, 0u, 0u, 0u}, {1u, vb1, 8u, 0u}});

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw("Draw", 3u, 0u, 0u, 0u, 0, 1u);
  state.record_present(0x40u, 0u, 0u);

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  ASSERT_EQ(doc.events.size(), 2u);
  EXPECT_EQ(json_id_array(doc.events[0].details, "vertex_buffers"),
            (std::vector<uint32_t>{vb1}));
}

TEST(D3D11CaptureState, StopWithNoPresentWritesSpecificNoPresentWarning) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets({rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(1u));
  const float color[4] = {0.0f, 0.0f, 0.0f, 1.0f};
  state.record_clear_rtv(rtv_id, color);
  state.record_draw("Draw", 3u, 0u, 0u, 0u, 0, 1u);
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

TEST(D3D11CaptureState, WriteFailureDuringEventLeavesCaptureIncomplete) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t rtv_id =
      state.register_resource(0x1, make_resource("rtv", "rtv"));
  state.bind_render_targets({rtv_id}, 0u);

  ASSERT_TRUE(state.begin_capture(1u));
  state.inject_writer_failure_for_testing("synthetic event write failure");
  const float color[4] = {0.5f, 0.5f, 0.5f, 1.0f};
  state.record_clear_rtv(rtv_id, color);
  EXPECT_NE(state.last_error().find("synthetic event write failure"),
            std::string::npos)
      << state.last_error();

  // The later Present must not turn the capture complete nor clear the error.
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

TEST(D3D11CaptureState,
     WriteFailureDuringResourceRegistrationLeavesCaptureIncomplete) {
  TempDir dir;
  D3D11CaptureState state;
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
  EXPECT_NE(state.last_error().find("synthetic resource write failure"),
            std::string::npos)
      << state.last_error();

  CaptureDocument doc;
  ASSERT_NO_THROW(doc = CaptureReader::read(dir.path));
  EXPECT_FALSE(doc.complete);
}

TEST(D3D11CaptureState, CaptureEndAndStopClearResourceMaps) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t first_id =
      state.register_resource(0x100, make_resource("rtv", "first"));
  ASSERT_NE(first_id, 0u);
  state.bind_render_targets({first_id}, 0u);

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

  // A fresh state exercises stop_capture() clearing tracked state.
  D3D11CaptureState stoppable;
  stoppable.set_capture_directory(dir.path);
  ASSERT_NE(stoppable.register_resource(0x200, make_resource("rtv", "stop")),
            0u);
  ASSERT_TRUE(stoppable.begin_capture(1u));
  stoppable.stop_capture();
  EXPECT_EQ(stoppable.find_resource(0x200), 0u);
  EXPECT_FALSE(stoppable.capture_active());
}

TEST(D3D11CaptureState, SecondTriggerAfterCaptureIsRejected) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_FALSE(state.capture_finished());

  state.register_resource(0x1, make_resource("rtv", "rtv"));
  ASSERT_TRUE(state.begin_capture(1u));
  EXPECT_FALSE(state.capture_finished());
  state.record_present(0x10u, 0u, 0u);
  EXPECT_TRUE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());

  // The recorder cleared its maps at capture end, so a second trigger would
  // produce an empty capture; reject it explicitly instead.
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_NE(state.last_error().find("only one capture"), std::string::npos)
      << state.last_error();
  EXPECT_TRUE(state.capture_complete());
  EXPECT_FALSE(state.capture_active());
}

TEST(D3D11CaptureState, SecondTriggerAfterStopIsRejected) {
  TempDir dir;
  D3D11CaptureState state;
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

TEST(D3D11CaptureState, ThumbnailIsRecordedOnceOnCompletingFrame) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);
  EXPECT_FALSE(state.thumbnail_due());

  ASSERT_TRUE(state.begin_capture(2u));
  EXPECT_FALSE(state.thumbnail_due());
  state.record_clear_rtv(1u, nullptr);
  state.record_present(0x10u, 0u, 0u);
  // One requested frame remains: the next Present completes the capture.
  EXPECT_TRUE(state.thumbnail_due());

  const std::vector<uint8_t> pixels = {10, 20, 30, 255, 40, 50, 60, 255,
                                       70, 80, 90, 255, 100, 110, 120, 255};
  ASSERT_TRUE(state.record_thumbnail_rgba(2u, 2u, pixels)) << state.last_error();
  EXPECT_FALSE(state.thumbnail_due());
  // A second thumbnail attempt within the same capture is ignored.
  EXPECT_FALSE(state.record_thumbnail_rgba(2u, 2u, pixels));

  state.record_present(0x10u, 0u, 0u);
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  ASSERT_TRUE(doc.thumbnail.has_value());
  EXPECT_EQ(doc.thumbnail->file, "thumbnail.rgba");
  EXPECT_EQ(doc.thumbnail->width, 2u);
  EXPECT_EQ(doc.thumbnail->height, 2u);
  EXPECT_EQ(doc.thumbnail->format, "rgba8");
  const std::string bytes = read_file(dir.path / "thumbnail.rgba");
  ASSERT_EQ(bytes.size(), pixels.size());
  EXPECT_EQ(std::vector<uint8_t>(bytes.begin(), bytes.end()), pixels);
}

TEST(D3D11CaptureState, UnavailableThumbnailWarnsWithoutFailingCapture) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_TRUE(state.begin_capture(1u));
  EXPECT_TRUE(state.thumbnail_due());
  state.note_thumbnail_unavailable("MSAA backbuffer is not supported");
  EXPECT_FALSE(state.thumbnail_due());
  state.note_thumbnail_unavailable("second reason is ignored");
  state.record_present(0x10u, 0u, 0u);
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  EXPECT_FALSE(doc.thumbnail.has_value());
  ASSERT_FALSE(doc.warnings.empty());
  EXPECT_NE(doc.warnings.front().find("MSAA backbuffer"), std::string::npos);
  bool has_second = false;
  for (const std::string& warning : doc.warnings) {
    if (warning.find("second reason") != std::string::npos) {
      has_second = true;
    }
  }
  EXPECT_FALSE(has_second);
}

TEST(D3D11CaptureState, ThumbnailWriteFailureWarnsWithoutFailingCapture) {
  TempDir dir;
  D3D11CaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_TRUE(state.begin_capture(1u));
  EXPECT_FALSE(state.record_thumbnail_rgba(2u, 2u, std::vector<uint8_t>(3u)));
  EXPECT_FALSE(state.thumbnail_due());
  state.record_present(0x10u, 0u, 0u);
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  EXPECT_FALSE(doc.thumbnail.has_value());
  ASSERT_FALSE(doc.warnings.empty());
  EXPECT_NE(doc.warnings.front().find("thumbnail"), std::string::npos);
}
