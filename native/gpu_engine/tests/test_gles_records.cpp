#include <gtest/gtest.h>

#include "capture_reader.h"
#include "capture_schema.h"
#include "gles_capture_state.h"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <system_error>
#include <vector>

namespace {

using perfcattle::AdapterInfo;
using perfcattle::Api;
using perfcattle::CaptureDocument;
using perfcattle::CaptureReader;
using perfcattle::EventRecord;
using perfcattle::GlesCaptureState;
using perfcattle::ResourceRecord;

namespace fs = std::filesystem;

constexpr uint32_t kGlArrayBuffer = 0x8892u;
constexpr uint32_t kGlElementArrayBuffer = 0x8893u;
constexpr uint32_t kGlFramebuffer = 0x8D40u;
constexpr uint32_t kGlTriangles = 0x0004u;
constexpr uint32_t kGlColorBufferBit = 0x4000u;
constexpr uint32_t kGlDepthBufferBit = 0x0100u;
constexpr uint32_t kGlUnsignedShort = 0x1403u;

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
  fs::path path = unique_temp_dir("perfcattle_gles_state");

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

std::string read_file(const fs::path& path) {
  std::ifstream in(path, std::ios::binary);
  return std::string((std::istreambuf_iterator<char>(in)),
                     std::istreambuf_iterator<char>());
}

}  // namespace

TEST(GlesCaptureState, DrawGeometryUsesExplicitAvailabilityContract) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x01, make_resource("egl_surface", "surface"));
  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 3, 1, false);
  state.record_present("eglSwapBuffers", surface_id, 0u);
  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 2u);
  const auto& geometry = doc.events[0].details.at("geometry");
  EXPECT_EQ(geometry.at("status").get<std::string>(), "unavailable");
  EXPECT_FALSE(geometry.at("reason").get<std::string>().empty());
  EXPECT_TRUE(geometry.at("positions").is_array());
  EXPECT_TRUE(geometry.at("indices").is_array());
  EXPECT_TRUE(geometry.at("attributes").is_array());
}

TEST(GlesCaptureState, ResourceMetadataCanUpdateDuringCapture) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  ResourceRecord initial = make_resource("buffer", "buffer_1");
  const uint32_t id = state.register_resource(0x10, initial);
  ASSERT_TRUE(state.begin_capture(1u));
  ResourceRecord updated = initial;
  updated.length = 128;
  updated.details = {{"gl_name", 1u}, {"byte_size", 128u}};
  EXPECT_EQ(state.register_or_update_resource(0x10, updated), id);
  state.record_present("eglSwapBuffers", 0x20u, 0u);
  const CaptureDocument doc = read_document(dir.path);
  const ResourceRecord* resource = find_resource(doc, id);
  ASSERT_NE(resource, nullptr);
  EXPECT_EQ(resource->length, 128u);
  EXPECT_EQ(resource->details.at("byte_size").get<uint32_t>(), 128u);
}

TEST(GlesCaptureState, ResourceRegistrationIsIdempotentAndStable) {
  GlesCaptureState state;
  ResourceRecord surface = make_resource("egl_surface", "egl_surface");
  surface.width = 1280;
  surface.height = 720;
  const uint32_t surface_id = state.register_resource(0x1000, surface);
  ASSERT_NE(surface_id, 0u);

  ResourceRecord duplicate = make_resource("egl_surface", "duplicate");
  EXPECT_EQ(state.register_resource(0x1000, duplicate), surface_id);

  ResourceRecord buffer = make_resource("buffer", "vertex_buffer");
  buffer.length = 256;
  const uint32_t buffer_id = state.register_resource(0x2000, buffer);
  ASSERT_NE(buffer_id, 0u);
  EXPECT_NE(buffer_id, surface_id);
  EXPECT_EQ(state.find_resource(0x1000), surface_id);
  EXPECT_EQ(state.find_resource(0x2000), buffer_id);
  EXPECT_EQ(state.find_resource(0x9999), 0u);

  // Key 0 is anonymous and always allocates a fresh ID.
  const uint32_t anon_a = state.register_resource(0, make_resource("program", "a"));
  const uint32_t anon_b = state.register_resource(0, make_resource("program", "b"));
  EXPECT_NE(anon_a, 0u);
  EXPECT_NE(anon_b, 0u);
  EXPECT_NE(anon_a, anon_b);
}

TEST(GlesCaptureState, TriggerRejectsZeroFramesAndInvalidConfiguration) {
  GlesCaptureState state;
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

TEST(GlesCaptureState, RecordsGlesEventsResourcesAndFrame) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  state.set_adapter(AdapterInfo{0u, 0u, "Adreno (TM) 750 | GLES 3.2"});

  const uint32_t display_id =
      state.register_resource(0xA1, make_resource("egl_display", "egl_display"));
  const uint32_t context_id =
      state.register_resource(0xA2, make_resource("egl_context", "egl_context"));
  ResourceRecord surface = make_resource("egl_surface", "egl_surface");
  surface.width = 1080;
  surface.height = 2400;
  const uint32_t surface_id = state.register_resource(0xA3, surface);
  const uint32_t program_id =
      state.register_resource(0xA4, make_resource("program", "program_1"));
  const uint32_t buffer_id =
      state.register_resource(0xA5, make_resource("buffer", "buffer_1"));
  const uint32_t ebo_id =
      state.register_resource(0xA6, make_resource("buffer", "index_buffer"));
  const uint32_t fb_id =
      state.register_resource(0xA7, make_resource("framebuffer", "framebuffer_1"));

  // Bind state before the trigger: the capture must still see it.
  state.bind_context(context_id);
  state.bind_program(program_id);
  state.bind_buffer(kGlArrayBuffer, buffer_id);
  state.bind_buffer(kGlElementArrayBuffer, ebo_id);
  state.bind_framebuffer(kGlFramebuffer, fb_id);
  state.set_viewport(0, 0, 1080, 2400);
  state.set_clear_color(0.1f, 0.2f, 0.3f, 1.0f);
  state.set_clear_depth(0.5f);
  state.set_clear_stencil(3);

  ASSERT_TRUE(state.begin_capture(1u)) << state.last_error();
  EXPECT_EQ(state.remaining_frames(), 1u);

  state.record_clear(kGlColorBufferBit | kGlDepthBufferBit);
  state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 3, 1, false);
  state.record_draw_elements("glDrawElements", kGlTriangles, 6,
                             kGlUnsignedShort, 0x1000u, 1, false);
  state.record_draw_arrays("glDrawArraysInstanced", kGlTriangles, 0, 3, 2,
                           true);
  state.record_draw_elements("glDrawElementsInstanced", kGlTriangles, 6,
                             kGlUnsignedShort, 0x2000u, 4, true);
  state.record_present("eglSwapBuffers", surface_id, 0u);

  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());
  EXPECT_EQ(state.remaining_frames(), 0u);

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  EXPECT_EQ(doc.api, Api::GLES);
  EXPECT_EQ(doc.adapter.vendor_id, 0u);
  EXPECT_EQ(doc.adapter.device_id, 0u);
  EXPECT_EQ(doc.adapter.description, "Adreno (TM) 750 | GLES 3.2");
  EXPECT_EQ(doc.frame.index, 0u);
  EXPECT_GT(doc.frame.end_ns, doc.frame.begin_ns);

  ASSERT_EQ(doc.resources.size(), 7u);
  EXPECT_NE(find_resource(doc, display_id), nullptr);
  EXPECT_NE(find_resource(doc, context_id), nullptr);
  EXPECT_NE(find_resource(doc, surface_id), nullptr);
  EXPECT_NE(find_resource(doc, program_id), nullptr);
  EXPECT_NE(find_resource(doc, buffer_id), nullptr);
  EXPECT_NE(find_resource(doc, fb_id), nullptr);
  EXPECT_EQ(find_resource(doc, surface_id)->kind, "egl_surface");
  EXPECT_EQ(find_resource(doc, surface_id)->width, 1080u);
  EXPECT_EQ(find_resource(doc, surface_id)->height, 2400u);
  EXPECT_EQ(find_resource(doc, buffer_id)->kind, "buffer");

  ASSERT_EQ(doc.events.size(), 6u);
  const EventRecord& clear = doc.events[0];
  ASSERT_EQ(clear.kind, "clear");
  EXPECT_EQ(clear.name, "glClear");
  EXPECT_EQ(clear.details.at("mask").get<uint32_t>(),
            kGlColorBufferBit | kGlDepthBufferBit);
  EXPECT_TRUE(clear.details.at("color").get<bool>());
  EXPECT_TRUE(clear.details.at("depth").get<bool>());
  EXPECT_FALSE(clear.details.at("stencil").get<bool>());
  ASSERT_EQ(clear.details.at("clear_color").size(), 4u);
  EXPECT_NEAR(clear.details.at("clear_color")[0].get<double>(), 0.1, 1e-6);
  EXPECT_NEAR(clear.details.at("clear_color")[3].get<double>(), 1.0, 1e-6);
  EXPECT_NEAR(clear.details.at("clear_depth").get<double>(), 0.5, 1e-6);
  EXPECT_EQ(clear.details.at("clear_stencil").get<int32_t>(), 3);
  EXPECT_EQ(clear.details.at("program").get<uint32_t>(), program_id);
  EXPECT_EQ(clear.details.at("array_buffer").get<uint32_t>(), buffer_id);
  EXPECT_EQ(clear.details.at("element_array_buffer").get<uint32_t>(), ebo_id);
  EXPECT_EQ(clear.details.at("framebuffer").get<uint32_t>(), fb_id);
  ASSERT_EQ(clear.details.at("viewport").size(), 4u);
  EXPECT_EQ(clear.details.at("viewport")[2].get<int32_t>(), 1080);
  EXPECT_EQ(clear.details.at("viewport")[3].get<int32_t>(), 2400);
  EXPECT_EQ(clear.details.at("context").get<uint32_t>(), context_id);

  const EventRecord& arrays = doc.events[1];
  ASSERT_EQ(arrays.kind, "draw");
  EXPECT_EQ(arrays.name, "glDrawArrays");
  EXPECT_EQ(arrays.details.at("draw_kind").get<std::string>(), "arrays");
  EXPECT_EQ(arrays.details.at("primitive_mode").get<uint32_t>(), kGlTriangles);
  EXPECT_EQ(arrays.details.at("mode_name").get<std::string>(), "GL_TRIANGLES");
  EXPECT_EQ(arrays.details.at("count").get<int32_t>(), 3);
  EXPECT_EQ(arrays.details.at("vertex_count").get<int32_t>(), 3);
  EXPECT_EQ(arrays.details.at("index_count").get<int32_t>(), 0);
  EXPECT_FALSE(arrays.details.at("indexed").get<bool>());
  EXPECT_FALSE(arrays.details.at("instanced").get<bool>());
  EXPECT_EQ(arrays.details.at("first_vertex").get<int32_t>(), 0);
  EXPECT_EQ(arrays.details.at("instance_count").get<int32_t>(), 1);
  EXPECT_EQ(arrays.details.at("program").get<uint32_t>(), program_id);
  EXPECT_EQ(arrays.details.at("array_buffer").get<uint32_t>(), buffer_id);
  EXPECT_EQ(arrays.details.at("element_array_buffer").get<uint32_t>(), ebo_id);
  EXPECT_EQ(arrays.details.at("framebuffer").get<uint32_t>(), fb_id);
  ASSERT_EQ(arrays.details.at("viewport").size(), 4u);
  EXPECT_EQ(arrays.details.at("viewport")[2].get<int32_t>(), 1080);

  const EventRecord& elements = doc.events[2];
  ASSERT_EQ(elements.kind, "draw");
  EXPECT_EQ(elements.name, "glDrawElements");
  EXPECT_EQ(elements.details.at("draw_kind").get<std::string>(), "elements");
  EXPECT_EQ(elements.details.at("count").get<int32_t>(), 6);
  EXPECT_EQ(elements.details.at("index_count").get<int32_t>(), 6);
  EXPECT_EQ(elements.details.at("vertex_count").get<int32_t>(), 0);
  EXPECT_EQ(elements.details.at("type").get<uint32_t>(), kGlUnsignedShort);
  EXPECT_EQ(elements.details.at("type_name").get<std::string>(),
            "GL_UNSIGNED_SHORT");
  EXPECT_TRUE(elements.details.at("indexed").get<bool>());
  EXPECT_FALSE(elements.details.at("instanced").get<bool>());
  EXPECT_EQ(elements.details.at("indices").get<uint64_t>(), 0x1000u);

  const EventRecord& arrays_instanced = doc.events[3];
  EXPECT_EQ(arrays_instanced.name, "glDrawArraysInstanced");
  EXPECT_EQ(arrays_instanced.details.at("draw_kind").get<std::string>(),
            "arrays_instanced");
  EXPECT_TRUE(arrays_instanced.details.at("instanced").get<bool>());
  EXPECT_EQ(arrays_instanced.details.at("instance_count").get<int32_t>(), 2);

  const EventRecord& elements_instanced = doc.events[4];
  EXPECT_EQ(elements_instanced.name, "glDrawElementsInstanced");
  EXPECT_EQ(elements_instanced.details.at("draw_kind").get<std::string>(),
            "elements_instanced");
  EXPECT_TRUE(elements_instanced.details.at("instanced").get<bool>());
  EXPECT_EQ(elements_instanced.details.at("instance_count").get<int32_t>(), 4);

  const EventRecord& present = doc.events[5];
  ASSERT_EQ(present.kind, "present");
  EXPECT_EQ(present.name, "eglSwapBuffers");
  EXPECT_EQ(present.details.at("surface").get<uint32_t>(), surface_id);
  EXPECT_EQ(present.details.at("damage_rect_count").get<uint32_t>(), 0u);
  EXPECT_EQ(present.details.at("swap").get<std::string>(), "core");

  for (size_t i = 1; i < doc.events.size(); ++i) {
    EXPECT_GE(doc.events[i].timestamp_ns, doc.events[i - 1].timestamp_ns);
  }
  EXPECT_GE(doc.events.back().timestamp_ns, doc.frame.begin_ns);
}

TEST(GlesCaptureState, PresentRecordsSwapPathKhr) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x20, make_resource("egl_surface", "surface"));

  ASSERT_TRUE(state.begin_capture(1u));
  state.set_viewport(0, 0, 800, 600);
  state.record_clear(kGlColorBufferBit);
  state.record_present("eglSwapBuffersWithDamageKHR", surface_id, 2u);
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 2u);
  const EventRecord& present = doc.events[1];
  ASSERT_EQ(present.kind, "present");
  EXPECT_EQ(present.name, "eglSwapBuffersWithDamageKHR");
  EXPECT_EQ(present.details.at("surface").get<uint32_t>(), surface_id);
  EXPECT_EQ(present.details.at("damage_rect_count").get<uint32_t>(), 2u);
  EXPECT_EQ(present.details.at("swap").get<std::string>(), "khr");
}

TEST(GlesCaptureState, MultiFrameCaptureStopsAfterRequestedFrames) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t program_id =
      state.register_resource(0x10, make_resource("program", "program"));
  const uint32_t surface_id =
      state.register_resource(0x11, make_resource("egl_surface", "surface"));
  state.bind_program(program_id);

  ASSERT_TRUE(state.begin_capture(2u));
  for (uint32_t frame = 0; frame < 2; ++frame) {
    state.set_viewport(0, 0, 640, 480);
    state.record_clear(kGlColorBufferBit);
    state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 3, 1, false);
    state.record_present("eglSwapBuffers", surface_id, 0u);
  }
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  EXPECT_EQ(state.remaining_frames(), 0u);
  EXPECT_EQ(state.current_frame_index(), 1u);

  // Events after the final frame must not be recorded.
  state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 3, 1, false);
  state.record_present("eglSwapBuffers", surface_id, 0u);

  const CaptureDocument doc = read_document(dir.path);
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

TEST(GlesCaptureState, StopBeforeCompletionWritesIncompleteCaptureWithWarning) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x1, make_resource("egl_surface", "surface"));

  ASSERT_TRUE(state.begin_capture(3u));
  state.record_clear(kGlColorBufferBit);
  state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 3, 1, false);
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

  // Stopping after at least one present still finalizes incomplete with a
  // distinct warning.
  TempDir dir2;
  GlesCaptureState partial;
  partial.set_capture_directory(dir2.path);
  ASSERT_TRUE(partial.begin_capture(3u));
  partial.record_clear(kGlColorBufferBit);
  partial.record_present("eglSwapBuffers", surface_id, 0u);
  partial.stop_capture();
  const CaptureDocument partial_doc = read_document(dir2.path);
  EXPECT_FALSE(partial_doc.complete);
  ASSERT_EQ(partial_doc.events.size(), 2u);
  ASSERT_FALSE(partial_doc.warnings.empty());
  EXPECT_NE(partial_doc.warnings.front().find("before all requested frames"),
            std::string::npos);
  EXPECT_GT(partial_doc.frame.end_ns, partial_doc.frame.begin_ns);
}

TEST(GlesCaptureState, CancelActiveCaptureWritesIncompleteWithCancelWarning) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  state.bind_context(0x10u);
  state.bind_program(state.register_resource(0x100, make_resource("program", "program_1")));
  const uint32_t surface_id =
      state.register_resource(0x20, make_resource("egl_surface", "egl_surface"));

  ASSERT_TRUE(state.begin_capture(3u));
  state.record_clear(kGlColorBufferBit);
  state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 3, 1, false);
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

  (void)surface_id;
  state.cancel_capture();
  EXPECT_FALSE(state.capture_active());
}

TEST(GlesCaptureState, CancelAfterCompletePreservesCompletedState) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x20, make_resource("egl_surface", "egl_surface"));

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_clear(kGlColorBufferBit);
  state.record_present("eglSwapBuffers", surface_id, 0u);
  ASSERT_TRUE(state.capture_complete());

  state.cancel_capture();
  EXPECT_TRUE(state.capture_finished());
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());
  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
}

TEST(GlesCaptureState, BoundaryCaptureThumbnailRequiresFrameWork) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x20, make_resource("egl_surface", "egl_surface"));

  ASSERT_TRUE(state.begin_capture(1u, true));
  // Before any frame work, the next Present (from a foreign surface) is not
  // recorded: no thumbnail is due, and a foreign readback/warning must not be
  // latched for that Present.
  EXPECT_FALSE(state.present_recordable());
  EXPECT_FALSE(state.thumbnail_due());
  EXPECT_FALSE(state.record_thumbnail_rgba(1u, 1u, {9, 9, 9, 255}));
  state.note_thumbnail_unavailable("foreign surface");
  state.record_present("eglSwapBuffers", surface_id, 0u);
  EXPECT_TRUE(state.capture_active());
  EXPECT_FALSE(state.thumbnail_due());

  // Once the target's frame work starts, the thumbnail is due and recorded.
  state.record_clear(kGlColorBufferBit);
  EXPECT_TRUE(state.present_recordable());
  EXPECT_TRUE(state.thumbnail_due());
  const std::vector<uint8_t> pixels = {1, 2, 3, 255};
  ASSERT_TRUE(state.record_thumbnail_rgba(1u, 1u, pixels)) << state.last_error();
  state.record_present("eglSwapBuffers", surface_id, 0u);
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  EXPECT_TRUE(doc.warnings.empty()) << nlohmann::json(doc.warnings).dump();
  ASSERT_TRUE(doc.thumbnail.has_value());
  const std::string bytes = read_file(dir.path / "thumbnail.rgba");
  EXPECT_EQ(std::vector<uint8_t>(bytes.begin(), bytes.end()), pixels);
}

TEST(GlesCaptureState, BoundaryCaptureSkipsPresentWithoutFrameWork) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x20, make_resource("egl_surface", "egl_surface"));

  ASSERT_TRUE(state.begin_capture(1u, true));
  // A Present with no recorded frame work (another EGL context) must not
  // become a present-only completed frame.
  state.record_present("eglSwapBuffers", surface_id, 0u);
  EXPECT_TRUE(state.capture_active());
  EXPECT_FALSE(state.capture_finished());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_FALSE(fs::exists(dir.path / "capture.json"));

  // The target's next complete frame is recorded.
  state.record_clear(kGlColorBufferBit);
  state.record_present("eglSwapBuffers", surface_id, 0u);
  EXPECT_TRUE(state.capture_complete());
  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.events.size(), 2u);
  EXPECT_EQ(doc.events[0].kind, "clear");
  EXPECT_EQ(doc.events[1].kind, "present");
}

TEST(GlesCaptureState, CancelBeforeStartRejectsAnyLaterCapture) {
  TempDir dir;
  GlesCaptureState state;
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

TEST(GlesCaptureState, ResourcesRegisteredDuringCaptureAreWritten) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);

  const uint32_t first_id =
      state.register_resource(0x1, make_resource("buffer", "before"));
  ASSERT_TRUE(state.begin_capture(1u));
  const uint32_t second_id =
      state.register_resource(0x2, make_resource("buffer", "during"));
  ASSERT_NE(second_id, first_id);
  EXPECT_EQ(state.register_resource(0x1, make_resource("buffer", "again")),
            first_id);
  state.record_present("eglSwapBuffers", 0x30u, 0u);

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  ASSERT_EQ(doc.resources.size(), 2u);
  EXPECT_EQ(doc.resources[0].id, first_id);
  EXPECT_EQ(doc.resources[0].name, "before");
  EXPECT_EQ(doc.resources[1].id, second_id);
  EXPECT_EQ(doc.resources[1].name, "during");
}

TEST(GlesCaptureState, WriteFailureDuringEventLeavesCaptureIncomplete) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x1, make_resource("egl_surface", "surface"));

  ASSERT_TRUE(state.begin_capture(1u));
  state.inject_writer_failure_for_testing("synthetic event write failure");
  state.record_clear(kGlColorBufferBit);
  EXPECT_NE(state.last_error().find("synthetic event write failure"),
            std::string::npos)
      << state.last_error();

  // The later Present must not turn the capture complete nor clear the error.
  state.record_present("eglSwapBuffers", surface_id, 0u);
  EXPECT_FALSE(state.capture_active());
  EXPECT_FALSE(state.capture_complete());
  EXPECT_NE(state.last_error().find("synthetic event write failure"),
            std::string::npos)
      << state.last_error();

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_FALSE(doc.complete);
}

TEST(GlesCaptureState, WriteFailureDuringResourceRegistrationLeavesCaptureIncomplete) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);

  ASSERT_TRUE(state.begin_capture(1u));
  state.inject_writer_failure_for_testing("synthetic resource write failure");
  const uint32_t id =
      state.register_resource(0x42, make_resource("program", "late_program"));
  ASSERT_NE(id, 0u);
  EXPECT_NE(state.last_error().find("synthetic resource write failure"),
            std::string::npos)
      << state.last_error();

  state.record_present("eglSwapBuffers", 0x300u, 0u);
  EXPECT_FALSE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_FALSE(doc.complete);
}

TEST(GlesCaptureState, BindingStateIsTrackedAndResetsOnContextChange) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t context_a =
      state.register_resource(0x10, make_resource("egl_context", "context_a"));
  const uint32_t context_b =
      state.register_resource(0x11, make_resource("egl_context", "context_b"));
  const uint32_t program_id =
      state.register_resource(0x12, make_resource("program", "program"));
  const uint32_t buffer_id =
      state.register_resource(0x13, make_resource("buffer", "buffer"));
  const uint32_t fb_id =
      state.register_resource(0x14, make_resource("framebuffer", "fb"));

  state.bind_context(context_a);
  state.bind_program(program_id);
  state.bind_buffer(kGlArrayBuffer, buffer_id);
  state.bind_framebuffer(kGlFramebuffer, fb_id);
  state.set_viewport(1, 2, 3, 4);
  state.set_clear_color(0.25f, 0.5f, 0.75f, 1.0f);

  ASSERT_TRUE(state.begin_capture(1u));
  // Re-binding the same context keeps the state.
  state.bind_context(context_a);
  state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 3, 1, false);
  // Switching context resets program/buffer/framebuffer/viewport/clear state.
  state.bind_context(context_b);
  state.record_clear(kGlColorBufferBit);
  state.record_draw_arrays("glDrawArrays", kGlTriangles, 0, 6, 1, false);
  state.record_present("eglSwapBuffers", 0x20u, 0u);

  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 4u);
  const EventRecord& first_draw = doc.events[0];
  EXPECT_EQ(first_draw.details.at("context").get<uint32_t>(), context_a);
  EXPECT_EQ(first_draw.details.at("program").get<uint32_t>(), program_id);
  EXPECT_EQ(first_draw.details.at("array_buffer").get<uint32_t>(), buffer_id);
  EXPECT_EQ(first_draw.details.at("framebuffer").get<uint32_t>(), fb_id);
  EXPECT_EQ(first_draw.details.at("viewport")[2].get<int32_t>(), 3);

  const EventRecord& clear = doc.events[1];
  EXPECT_EQ(clear.details.at("context").get<uint32_t>(), context_b);
  EXPECT_EQ(clear.details.at("program").get<uint32_t>(), 0u);
  EXPECT_EQ(clear.details.at("array_buffer").get<uint32_t>(), 0u);
  EXPECT_EQ(clear.details.at("framebuffer").get<uint32_t>(), 0u);
  EXPECT_EQ(clear.details.at("viewport")[2].get<int32_t>(), 0);
  EXPECT_NEAR(clear.details.at("clear_color")[0].get<double>(), 0.0, 1e-6);

  const EventRecord& second_draw = doc.events[2];
  EXPECT_EQ(second_draw.details.at("context").get<uint32_t>(), context_b);
  EXPECT_EQ(second_draw.details.at("program").get<uint32_t>(), 0u);
  EXPECT_EQ(second_draw.details.at("array_buffer").get<uint32_t>(), 0u);
}

TEST(GlesCaptureState, FramebufferTargetsAndBufferTargetsAreTracked) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t array_id =
      state.register_resource(0x21, make_resource("buffer", "array_buffer"));
  const uint32_t element_id =
      state.register_resource(0x22, make_resource("buffer", "element_buffer"));
  const uint32_t read_fb =
      state.register_resource(0x23, make_resource("framebuffer", "read_fb"));
  const uint32_t draw_fb =
      state.register_resource(0x24, make_resource("framebuffer", "draw_fb"));

  state.bind_buffer(kGlArrayBuffer, array_id);
  state.bind_buffer(kGlElementArrayBuffer, element_id);
  state.bind_framebuffer(0x8CA8u, read_fb);   // GL_READ_FRAMEBUFFER
  state.bind_framebuffer(0x8CA9u, draw_fb);   // GL_DRAW_FRAMEBUFFER

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw_elements("glDrawElements", kGlTriangles, 3,
                             kGlUnsignedShort, 0u, 1, false);
  state.record_present("eglSwapBuffers", 0x30u, 0u);

  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 2u);
  const EventRecord& draw = doc.events[0];
  EXPECT_EQ(draw.details.at("array_buffer").get<uint32_t>(), array_id);
  EXPECT_EQ(draw.details.at("element_array_buffer").get<uint32_t>(), element_id);
  EXPECT_EQ(draw.details.at("framebuffer").get<uint32_t>(), draw_fb);
  EXPECT_EQ(draw.details.at("read_framebuffer").get<uint32_t>(), read_fb);
}

TEST(GlesCaptureState, SecondTriggerAfterCaptureOrStopIsRejected) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_FALSE(state.capture_finished());

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_present("eglSwapBuffers", 0x10u, 0u);
  EXPECT_TRUE(state.capture_complete());
  EXPECT_TRUE(state.capture_finished());
  EXPECT_FALSE(state.begin_capture(1u));
  EXPECT_NE(state.last_error().find("only one capture"), std::string::npos)
      << state.last_error();

  TempDir dir2;
  GlesCaptureState stopped;
  stopped.set_capture_directory(dir2.path);
  ASSERT_TRUE(stopped.begin_capture(3u));
  stopped.stop_capture();
  EXPECT_TRUE(stopped.capture_finished());
  EXPECT_FALSE(stopped.capture_complete());
  EXPECT_FALSE(stopped.begin_capture(1u));
  EXPECT_NE(stopped.last_error().find("only one capture"), std::string::npos)
      << stopped.last_error();
}

TEST(GlesCaptureState, ThumbnailIsRecordedOnceOnCompletingSwap) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  EXPECT_FALSE(state.thumbnail_due());

  ASSERT_TRUE(state.begin_capture(2u));
  EXPECT_FALSE(state.thumbnail_due());
  state.record_clear(kGlColorBufferBit);
  state.record_present("eglSwapBuffers", 0x10u, 0u);
  EXPECT_TRUE(state.thumbnail_due());

  const std::vector<uint8_t> pixels = {1, 2, 3, 255, 4, 5, 6, 255,
                                       7, 8, 9, 255, 10, 11, 12, 255};
  ASSERT_TRUE(state.record_thumbnail_rgba(2u, 2u, pixels)) << state.last_error();
  EXPECT_FALSE(state.thumbnail_due());
  EXPECT_FALSE(state.record_thumbnail_rgba(2u, 2u, pixels));

  state.record_present("eglSwapBuffers", 0x10u, 0u);
  EXPECT_FALSE(state.capture_active());
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  EXPECT_EQ(doc.api, Api::GLES);
  ASSERT_TRUE(doc.thumbnail.has_value());
  EXPECT_EQ(doc.thumbnail->file, "thumbnail.rgba");
  EXPECT_EQ(doc.thumbnail->width, 2u);
  EXPECT_EQ(doc.thumbnail->height, 2u);
  EXPECT_EQ(doc.thumbnail->format, "rgba8");
  const std::string bytes = read_file(dir.path / "thumbnail.rgba");
  ASSERT_EQ(bytes.size(), pixels.size());
  EXPECT_EQ(std::vector<uint8_t>(bytes.begin(), bytes.end()), pixels);
}

TEST(GlesCaptureState, UnavailableThumbnailWarnsWithoutFailingCapture) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  ASSERT_TRUE(state.begin_capture(1u));
  EXPECT_TRUE(state.thumbnail_due());
  state.note_thumbnail_unavailable("no current GL context at swap");
  EXPECT_FALSE(state.thumbnail_due());
  state.record_present("eglSwapBuffersWithDamageKHR", 0x10u, 1u);
  EXPECT_TRUE(state.capture_complete());

  const CaptureDocument doc = read_document(dir.path);
  EXPECT_TRUE(doc.complete);
  EXPECT_FALSE(doc.thumbnail.has_value());
  ASSERT_FALSE(doc.warnings.empty());
  EXPECT_NE(doc.warnings.front().find("no current GL context"),
            std::string::npos);
}


TEST(GlesCaptureState, RenderStateAndIndirectDrawsAreRecorded) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t context_id =
      state.register_resource(0x30, make_resource("egl_context", "ctx"));
  const uint32_t program_id =
      state.register_resource(0x31, make_resource("program", "program"));
  const uint32_t indirect_id =
      state.register_resource(0x32, make_resource("buffer", "indirect"));
  const uint32_t surface_id =
      state.register_resource(0x33, make_resource("egl_surface", "surface"));

  state.bind_context(context_id);
  state.bind_program(program_id);
  state.set_capability(0x0BE2u, true);  // GL_BLEND
  state.set_capability(0x0B71u, true);  // GL_DEPTH_TEST
  state.set_capability(0x0B44u, true);  // GL_CULL_FACE
  state.set_blend_func(0x0302u, 0x0303u, 0x0001u, 0x0000u);
  state.set_blend_equation(0x8006u, 0x8006u);
  state.set_depth_func(0x0203u);  // GL_LEQUAL
  state.set_depth_mask(false);
  state.set_cull_face(0x0404u);  // GL_FRONT
  state.set_front_face(0x0900u);  // GL_CW
  state.set_color_mask(true, false, true, true);
  state.bind_buffer(0x8F3Fu, indirect_id);

  // glDrawElementsIndirect args: count=6, instance=3, firstIndex=0,
  // baseVertex=5, baseInstance=2.
  std::vector<uint8_t> args(20u);
  auto put = [&args](size_t index, uint32_t value) {
    args[index * 4u] = static_cast<uint8_t>(value & 0xFFu);
    args[index * 4u + 1u] = static_cast<uint8_t>((value >> 8) & 0xFFu);
    args[index * 4u + 2u] = static_cast<uint8_t>((value >> 16) & 0xFFu);
    args[index * 4u + 3u] = static_cast<uint8_t>((value >> 24) & 0xFFu);
  };
  put(0, 6u);
  put(1, 3u);
  put(2, 0u);
  put(3, 5u);
  put(4, 2u);
  state.record_buffer_data(0x8F3Fu, args.data(), args.size(), 0u, true);

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw_elements_indirect("glDrawElementsIndirect",
                                      kGlTriangles, kGlUnsignedShort, 0u);
  state.record_draw_arrays_indirect("glDrawArraysIndirect", kGlTriangles, 0u);
  state.record_present("eglSwapBuffers", surface_id, 0u);

  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 3u);
  const EventRecord& draw = doc.events[0];
  EXPECT_EQ(draw.kind, "draw");
  EXPECT_EQ(draw.name, "glDrawElementsIndirect");
  EXPECT_EQ(draw.details.at("draw_kind").get<std::string>(),
            "elements_indirect");
  EXPECT_TRUE(draw.details.at("indexed").get<bool>());
  EXPECT_TRUE(draw.details.at("indirect").get<bool>());
  EXPECT_TRUE(draw.details.at("indirect_args_known").get<bool>());
  EXPECT_EQ(draw.details.at("index_count").get<int32_t>(), 6);
  EXPECT_EQ(draw.details.at("instance_count").get<int32_t>(), 3);
  EXPECT_TRUE(draw.details.at("instanced").get<bool>());
  EXPECT_EQ(draw.details.at("base_vertex").get<uint32_t>(), 5u);
  EXPECT_EQ(draw.details.at("base_instance").get<uint32_t>(), 2u);
  EXPECT_EQ(draw.details.at("draw_indirect_buffer").get<uint32_t>(),
            indirect_id);
  const auto& rs = draw.details.at("render_state");
  EXPECT_TRUE(rs.at("blend").get<bool>());
  EXPECT_EQ(rs.at("blend_src_rgb").get<std::string>(), "GL_SRC_ALPHA");
  EXPECT_EQ(rs.at("blend_dst_rgb").get<std::string>(),
            "GL_ONE_MINUS_SRC_ALPHA");
  EXPECT_EQ(rs.at("blend_src_alpha").get<std::string>(), "GL_ONE");
  EXPECT_EQ(rs.at("blend_dst_alpha").get<std::string>(), "GL_ZERO");
  EXPECT_TRUE(rs.at("depth_test").get<bool>());
  EXPECT_FALSE(rs.at("depth_mask").get<bool>());
  EXPECT_EQ(rs.at("depth_func").get<std::string>(), "GL_LEQUAL");
  EXPECT_TRUE(rs.at("cull_face").get<bool>());
  EXPECT_EQ(rs.at("cull_face_mode").get<std::string>(), "GL_FRONT");
  EXPECT_EQ(rs.at("front_face").get<std::string>(), "GL_CW");
  EXPECT_TRUE(rs.at("color_mask")[1].get<bool>() == false);

  // Arrays-indirect reads only the first 16 bytes of the same buffer.
  const EventRecord& arrays = doc.events[1];
  EXPECT_EQ(arrays.details.at("draw_kind").get<std::string>(),
            "arrays_indirect");
  EXPECT_FALSE(arrays.details.at("indexed").get<bool>());
  EXPECT_EQ(arrays.details.at("vertex_count").get<int32_t>(), 6);
  EXPECT_EQ(arrays.details.at("instance_count").get<int32_t>(), 3);
  EXPECT_EQ(arrays.details.at("first_vertex").get<int32_t>(), 0);
}

TEST(GlesCaptureState, IndirectDrawsWithoutBufferDataAreStillRecorded) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x40, make_resource("egl_surface", "surface"));
  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw_elements_indirect("glDrawElementsIndirect",
                                      kGlTriangles, kGlUnsignedShort, 0u);
  state.record_present("eglSwapBuffers", surface_id, 0u);
  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 2u);
  EXPECT_EQ(doc.events[0].details.at("draw_kind").get<std::string>(),
            "elements_indirect");
  EXPECT_FALSE(doc.events[0].details.at("indirect_args_known").get<bool>());
}

TEST(GlesCaptureState, ShaderAndProgramResourcesCanBeUpsertedBeforeCapture) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint64_t shader_key = 0x5000ull;
  ResourceRecord shader = make_resource("shader", "shader_7");
  shader.details = {{"gl_name", 7u}, {"source", "old"}, {"stage", "GL_VERTEX_SHADER"}};
  const uint32_t shader_id = state.register_or_update_resource(shader_key, shader);
  ASSERT_NE(shader_id, 0u);

  shader.details = {{"gl_name", 7u}, {"source", "void main() {}"},
                    {"stage", "GL_VERTEX_SHADER"}};
  EXPECT_EQ(state.register_or_update_resource(shader_key, shader), shader_id);

  ResourceRecord program = make_resource("program", "program_9");
  program.details = {{"gl_name", 9u},
                     {"shaders", nlohmann::json::array({{{"gl_name", 7u}, {"resource", shader_id}}})}};
  const uint32_t program_id =
      state.register_or_update_resource(0x5001ull, program);
  ASSERT_NE(program_id, 0u);

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_clear(kGlColorBufferBit);
  state.stop_capture();

  const CaptureDocument doc = read_document(dir.path);
  const ResourceRecord* stored_shader = find_resource(doc, shader_id);
  ASSERT_NE(stored_shader, nullptr);
  EXPECT_EQ(stored_shader->details.at("source").get<std::string>(),
            "void main() {}");
  const ResourceRecord* stored_program = find_resource(doc, program_id);
  ASSERT_NE(stored_program, nullptr);
  ASSERT_EQ(stored_program->details.at("shaders").size(), 1u);
  EXPECT_EQ(stored_program->details.at("shaders")[0].at("resource").get<uint32_t>(),
            shader_id);
}


TEST(GlesCaptureState, CopiesBufferSnapshotsIntoIndirectDrawArgs) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t staging_id =
      state.register_resource(0x50, make_resource("buffer", "staging"));
  const uint32_t indirect_id =
      state.register_resource(0x51, make_resource("buffer", "indirect"));
  const uint32_t surface_id =
      state.register_resource(0x52, make_resource("egl_surface", "surface"));
  state.bind_buffer(0x8F37u, staging_id);  // GL_COPY_WRITE_BUFFER
  std::vector<uint8_t> staging(20u, 0u);
  auto put = [&staging](size_t index, uint32_t value) {
    staging[index * 4u] = static_cast<uint8_t>(value & 0xFFu);
    staging[index * 4u + 1u] = static_cast<uint8_t>((value >> 8) & 0xFFu);
    staging[index * 4u + 2u] = static_cast<uint8_t>((value >> 16) & 0xFFu);
    staging[index * 4u + 3u] = static_cast<uint8_t>((value >> 24) & 0xFFu);
  };
  put(0, 12u);  // index count
  put(1, 4u);   // instance count
  put(2, 0u);
  put(3, 2u);
  put(4, 1u);
  state.record_buffer_data(0x8F37u, staging.data(), staging.size(), 0u, true);
  state.bind_buffer(0x8F3Fu, indirect_id);  // GL_DRAW_INDIRECT_BUFFER
  state.copy_buffer_data(0x8F37u, 0x8F3Fu, 0u, 0u, staging.size());
  EXPECT_TRUE(state.has_indirect_buffer_snapshot());

  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw_elements_indirect("glDrawElementsIndirect",
                                      kGlTriangles, kGlUnsignedShort, 0u);
  state.record_present("eglSwapBuffers", surface_id, 0u);
  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 2u);
  const auto& details = doc.events[0].details;
  EXPECT_TRUE(details.at("indirect_args_known").get<bool>());
  EXPECT_EQ(details.at("index_count").get<int32_t>(), 12);
  EXPECT_EQ(details.at("instance_count").get<int32_t>(), 4);
  EXPECT_EQ(details.at("base_vertex").get<uint32_t>(), 2u);
  EXPECT_EQ(details.at("base_instance").get<uint32_t>(), 1u);
}

TEST(GlesCaptureState, BaseVertexDrawsRecordBaseVertex) {
  TempDir dir;
  GlesCaptureState state;
  state.set_capture_directory(dir.path);
  const uint32_t surface_id =
      state.register_resource(0x50, make_resource("egl_surface", "surface"));
  ASSERT_TRUE(state.begin_capture(1u));
  state.record_draw_elements("glDrawElementsBaseVertex", kGlTriangles, 6,
                             kGlUnsignedShort, 0x1000u, 1, false, 12);
  state.record_draw_elements("glDrawElementsInstancedBaseVertex", kGlTriangles,
                             12, kGlUnsignedShort, 0x2000u, 3, true, 24);
  state.record_present("eglSwapBuffers", surface_id, 0u);

  const CaptureDocument doc = read_document(dir.path);
  ASSERT_EQ(doc.events.size(), 3u);
  const EventRecord& base = doc.events[0];
  ASSERT_EQ(base.kind, "draw");
  EXPECT_EQ(base.name, "glDrawElementsBaseVertex");
  EXPECT_EQ(base.details.at("draw_kind").get<std::string>(), "elements");
  EXPECT_TRUE(base.details.at("indexed").get<bool>());
  EXPECT_FALSE(base.details.at("instanced").get<bool>());
  EXPECT_EQ(base.details.at("index_count").get<int32_t>(), 6);
  EXPECT_EQ(base.details.at("base_vertex").get<int32_t>(), 12);
  EXPECT_EQ(base.details.at("instance_count").get<int32_t>(), 1);

  const EventRecord& instanced = doc.events[1];
  ASSERT_EQ(instanced.kind, "draw");
  EXPECT_EQ(instanced.name, "glDrawElementsInstancedBaseVertex");
  EXPECT_EQ(instanced.details.at("draw_kind").get<std::string>(),
            "elements_instanced");
  EXPECT_TRUE(instanced.details.at("instanced").get<bool>());
  EXPECT_EQ(instanced.details.at("index_count").get<int32_t>(), 12);
  EXPECT_EQ(instanced.details.at("base_vertex").get<int32_t>(), 24);
  EXPECT_EQ(instanced.details.at("instance_count").get<int32_t>(), 3);
}
