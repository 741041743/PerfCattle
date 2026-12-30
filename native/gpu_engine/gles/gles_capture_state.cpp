#include "gles_capture_state.h"

#include <algorithm>
#include <chrono>
#include <cstring>
#include <utility>

namespace perfcattle {
namespace {

constexpr uint32_t kGlColorBufferBit = 0x4000u;
constexpr uint32_t kGlDepthBufferBit = 0x0100u;
constexpr uint32_t kGlStencilBufferBit = 0x0400u;
constexpr uint32_t kGlArrayBuffer = 0x8892u;
constexpr uint32_t kGlElementArrayBuffer = 0x8893u;
constexpr uint32_t kGlFramebuffer = 0x8D40u;
constexpr uint32_t kGlReadFramebuffer = 0x8CA8u;
constexpr uint32_t kGlDrawFramebuffer = 0x8CA9u;
constexpr uint32_t kGlDrawIndirectBuffer = 0x8F3Fu;
constexpr size_t kMaxIndirectBufferBytes = 262144u;

uint64_t monotonic_now_ns() {
  return static_cast<uint64_t>(
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::steady_clock::now().time_since_epoch())
          .count());
}

const char* mode_name(uint32_t mode) {
  switch (mode) {
    case 0x0000u:
      return "GL_POINTS";
    case 0x0001u:
      return "GL_LINES";
    case 0x0002u:
      return "GL_LINE_LOOP";
    case 0x0003u:
      return "GL_LINE_STRIP";
    case 0x0004u:
      return "GL_TRIANGLES";
    case 0x0005u:
      return "GL_TRIANGLE_STRIP";
    case 0x0006u:
      return "GL_TRIANGLE_FAN";
    case 0x000Au:
      return "GL_LINES_ADJACENCY";
    case 0x000Bu:
      return "GL_LINE_STRIP_ADJACENCY";
    case 0x000Cu:
      return "GL_TRIANGLES_ADJACENCY";
    case 0x000Du:
      return "GL_TRIANGLE_STRIP_ADJACENCY";
    default:
      return "GL_UNKNOWN";
  }
}

const char* index_type_name(uint32_t type) {
  switch (type) {
    case 0x0000u:
      return "";
    case 0x1401u:
      return "GL_UNSIGNED_BYTE";
    case 0x1403u:
      return "GL_UNSIGNED_SHORT";
    case 0x1405u:
      return "GL_UNSIGNED_INT";
    default:
      return "GL_UNKNOWN";
  }
}

const char* enum_name(uint32_t value, const char* fallback) {
  switch (value) {
    case 0x0000u: return "GL_ZERO";
    case 0x0001u: return "GL_ONE";
    case 0x0300u: return "GL_SRC_COLOR";
    case 0x0301u: return "GL_ONE_MINUS_SRC_COLOR";
    case 0x0302u: return "GL_SRC_ALPHA";
    case 0x0303u: return "GL_ONE_MINUS_SRC_ALPHA";
    case 0x0304u: return "GL_DST_ALPHA";
    case 0x0305u: return "GL_ONE_MINUS_DST_ALPHA";
    case 0x0306u: return "GL_DST_COLOR";
    case 0x0307u: return "GL_ONE_MINUS_DST_COLOR";
    case 0x0308u: return "GL_SRC_ALPHA_SATURATE";
    case 0x8001u: return "GL_CONSTANT_COLOR";
    case 0x8002u: return "GL_ONE_MINUS_CONSTANT_COLOR";
    case 0x8003u: return "GL_CONSTANT_ALPHA";
    case 0x8004u: return "GL_ONE_MINUS_CONSTANT_ALPHA";
    case 0x8006u: return "GL_FUNC_ADD";
    case 0x800Au: return "GL_MIN";
    case 0x800Bu: return "GL_MAX";
    case 0x8007u: return "GL_FUNC_SUBTRACT";
    case 0x8008u: return "GL_FUNC_REVERSE_SUBTRACT";
    case 0x0200u: return "GL_NEVER";
    case 0x0201u: return "GL_LESS";
    case 0x0202u: return "GL_EQUAL";
    case 0x0203u: return "GL_LEQUAL";
    case 0x0204u: return "GL_GREATER";
    case 0x0205u: return "GL_NOTEQUAL";
    case 0x0206u: return "GL_GEQUAL";
    case 0x0207u: return "GL_ALWAYS";
    case 0x0404u: return "GL_FRONT";
    case 0x0405u: return "GL_BACK";
    case 0x0408u: return "GL_FRONT_AND_BACK";
    case 0x0900u: return "GL_CW";
    case 0x0901u: return "GL_CCW";
    case 0x1E00u: return "GL_KEEP";
    case 0x1E01u: return "GL_REPLACE";
    case 0x1E02u: return "GL_INCR";
    case 0x1E03u: return "GL_DECR";
    case 0x150Au: return "GL_INVERT";
    case 0x8507u: return "GL_INCR_WRAP";
    case 0x8508u: return "GL_DECR_WRAP";
    default: return fallback;
  }
}

}  // namespace

GlesCaptureState::GlesCaptureState() = default;
GlesCaptureState::~GlesCaptureState() = default;

void GlesCaptureState::set_error_locked(const std::string& message) {
  last_error_ = message.empty() ? "unknown error" : message;
}

void GlesCaptureState::set_write_failure_locked(const std::string& message) {
  write_failed_ = true;
  // Keep the first recorded failure; never let a later success clear it.
  if (last_error_.empty()) {
    set_error_locked(message);
  }
}

bool GlesCaptureState::take_injected_failure_locked(std::string& message) {
  if (injected_write_failure_.empty()) {
    return false;
  }
  message = injected_write_failure_;
  injected_write_failure_.clear();
  return true;
}

void GlesCaptureState::reset_render_state_locked() {
  blend_enabled_ = false;
  blend_src_rgb_ = 1u;
  blend_dst_rgb_ = 0u;
  blend_src_alpha_ = 1u;
  blend_dst_alpha_ = 0u;
  blend_equation_rgb_ = 0x8006u;
  blend_equation_alpha_ = 0x8006u;
  depth_test_ = false;
  depth_mask_ = true;
  depth_func_ = 0x0201u;
  cull_face_enabled_ = false;
  cull_face_mode_ = 0x0405u;
  front_face_ = 0x0901u;
  color_mask_[0] = true;
  color_mask_[1] = true;
  color_mask_[2] = true;
  color_mask_[3] = true;
  stencil_test_ = false;
  stencil_func_front_ = 0x0207u;
  stencil_func_back_ = 0x0207u;
  stencil_ref_front_ = 0;
  stencil_ref_back_ = 0;
  stencil_value_mask_front_ = 0xFFFFFFFFu;
  stencil_value_mask_back_ = 0xFFFFFFFFu;
  stencil_fail_front_ = 0x1E00u;
  stencil_zfail_front_ = 0x1E00u;
  stencil_zpass_front_ = 0x1E00u;
  stencil_fail_back_ = 0x1E00u;
  stencil_zfail_back_ = 0x1E00u;
  stencil_zpass_back_ = 0x1E00u;
  stencil_write_mask_front_ = 0xFFFFFFFFu;
  stencil_write_mask_back_ = 0xFFFFFFFFu;
  scissor_test_ = false;
  scissor_box_[0] = 0;
  scissor_box_[1] = 0;
  scissor_box_[2] = 0;
  scissor_box_[3] = 0;
  polygon_offset_fill_ = false;
  polygon_offset_factor_ = 0.0f;
  polygon_offset_units_ = 0.0f;
  dither_ = true;
  sample_alpha_to_coverage_ = false;
  sample_coverage_ = false;
  rasterizer_discard_ = false;
}

nlohmann::json GlesCaptureState::render_state_json_locked() const {
  nlohmann::json state = nlohmann::json::object();
  state["blend"] = blend_enabled_;
  state["blend_src_rgb"] = enum_name(blend_src_rgb_, "GL_UNKNOWN");
  state["blend_dst_rgb"] = enum_name(blend_dst_rgb_, "GL_UNKNOWN");
  state["blend_src_alpha"] = enum_name(blend_src_alpha_, "GL_UNKNOWN");
  state["blend_dst_alpha"] = enum_name(blend_dst_alpha_, "GL_UNKNOWN");
  state["blend_equation_rgb"] = enum_name(blend_equation_rgb_, "GL_UNKNOWN");
  state["blend_equation_alpha"] =
      enum_name(blend_equation_alpha_, "GL_UNKNOWN");
  state["depth_test"] = depth_test_;
  state["depth_mask"] = depth_mask_;
  state["depth_func"] = enum_name(depth_func_, "GL_UNKNOWN");
  state["cull_face"] = cull_face_enabled_;
  state["cull_face_mode"] = enum_name(cull_face_mode_, "GL_UNKNOWN");
  state["front_face"] = enum_name(front_face_, "GL_UNKNOWN");
  state["color_mask"] = nlohmann::json::array(
      {color_mask_[0], color_mask_[1], color_mask_[2], color_mask_[3]});
  state["stencil_test"] = stencil_test_;
  state["stencil_func_front"] =
      enum_name(stencil_func_front_, "GL_UNKNOWN");
  state["stencil_func_back"] = enum_name(stencil_func_back_, "GL_UNKNOWN");
  state["stencil_ref_front"] = stencil_ref_front_;
  state["stencil_ref_back"] = stencil_ref_back_;
  state["stencil_value_mask_front"] = stencil_value_mask_front_;
  state["stencil_value_mask_back"] = stencil_value_mask_back_;
  state["stencil_op_front"] = nlohmann::json::object({
      {"fail", enum_name(stencil_fail_front_, "GL_UNKNOWN")},
      {"zfail", enum_name(stencil_zfail_front_, "GL_UNKNOWN")},
      {"zpass", enum_name(stencil_zpass_front_, "GL_UNKNOWN")},
  });
  state["stencil_op_back"] = nlohmann::json::object({
      {"fail", enum_name(stencil_fail_back_, "GL_UNKNOWN")},
      {"zfail", enum_name(stencil_zfail_back_, "GL_UNKNOWN")},
      {"zpass", enum_name(stencil_zpass_back_, "GL_UNKNOWN")},
  });
  state["stencil_write_mask_front"] = stencil_write_mask_front_;
  state["stencil_write_mask_back"] = stencil_write_mask_back_;
  state["scissor_test"] = scissor_test_;
  state["scissor"] = nlohmann::json::array(
      {scissor_box_[0], scissor_box_[1], scissor_box_[2], scissor_box_[3]});
  state["polygon_offset_fill"] = polygon_offset_fill_;
  state["polygon_offset"] = nlohmann::json::array(
      {polygon_offset_factor_, polygon_offset_units_});
  state["dither"] = dither_;
  state["sample_alpha_to_coverage"] = sample_alpha_to_coverage_;
  state["sample_coverage"] = sample_coverage_;
  state["rasterizer_discard"] = rasterizer_discard_;
  return state;
}

void GlesCaptureState::reset_bindings_locked() {
  program_id_ = 0;
  read_framebuffer_ = 0;
  draw_framebuffer_ = 0;
  viewport_x_ = 0;
  viewport_y_ = 0;
  viewport_width_ = 0;
  viewport_height_ = 0;
  clear_color_[0] = 0.0f;
  clear_color_[1] = 0.0f;
  clear_color_[2] = 0.0f;
  clear_color_[3] = 0.0f;
  clear_depth_ = 1.0f;
  clear_stencil_ = 0;
  reset_render_state_locked();
}

void GlesCaptureState::clear_capture_state_locked() {
  key_to_id_.clear();
  resources_.clear();
  next_resource_id_ = 1;
  reset_bindings_locked();
  indirect_buffers_.clear();
  inputs_.clear();
  current_.clear();
  snapshot_bytes_ = 0;
  context_id_ = 0;
  thumbnail_recorded_ = false;
  require_frame_work_for_first_present_ = false;
  injected_write_failure_.clear();
}

void GlesCaptureState::inject_writer_failure_for_testing(
    const std::string& message) {
  std::lock_guard<std::mutex> lock(mutex_);
  injected_write_failure_ = message.empty() ? "injected write failure" : message;
}

void GlesCaptureState::set_capture_directory(
    const std::filesystem::path& directory) {
  std::lock_guard<std::mutex> lock(mutex_);
  directory_ = directory;
}

std::filesystem::path GlesCaptureState::capture_directory() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return directory_;
}

void GlesCaptureState::set_adapter(const AdapterInfo& adapter) {
  std::lock_guard<std::mutex> lock(mutex_);
  adapter_ = adapter;
  have_adapter_ = true;
  if (active_ && writer_) {
    writer_->set_adapter(adapter);
  }
}

uint32_t GlesCaptureState::register_resource(uint64_t key,
                                             const ResourceRecord& record) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (key != 0u) {
    const auto it = key_to_id_.find(key);
    if (it != key_to_id_.end()) {
      return it->second;
    }
  }

  uint32_t id = next_resource_id_++;
  if (id == 0u) {
    id = next_resource_id_++;
  }
  ResourceRecord stored = record;
  stored.id = id;
  if (key != 0u) {
    key_to_id_[key] = id;
  }
  resources_[id] = stored;
  if (stored.kind != "buffer" && active_ && writer_) {
    std::string injected;
    if (take_injected_failure_locked(injected)) {
      set_write_failure_locked(injected);
    } else if (!writer_->write_resource(stored)) {
      set_write_failure_locked(writer_->last_error());
    }
  }
  return id;
}

uint32_t GlesCaptureState::register_or_update_resource(
    uint64_t key, const ResourceRecord& record) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (key != 0u) {
    const auto it = key_to_id_.find(key);
    if (it != key_to_id_.end()) {
      uint32_t id = it->second;
      if (!active_ || record.kind == "buffer") {
        resources_[id] = record;
        resources_[id].id = id;
      }
      return id;
    }
  }
  uint32_t id = next_resource_id_++;
  if (id == 0u) {
    id = next_resource_id_++;
  }
  ResourceRecord stored = record;
  stored.id = id;
  if (key != 0u) {
    key_to_id_[key] = id;
  }
  resources_[id] = stored;
  if (stored.kind != "buffer" && active_ && writer_) {
    std::string injected;
    if (take_injected_failure_locked(injected)) {
      set_write_failure_locked(injected);
    } else if (!writer_->write_resource(stored)) {
      set_write_failure_locked(writer_->last_error());
    }
  }
  return id;
}

uint32_t GlesCaptureState::find_resource(uint64_t key) const {
  if (key == 0u) {
    return 0u;
  }
  std::lock_guard<std::mutex> lock(mutex_);
  const auto it = key_to_id_.find(key);
  return it == key_to_id_.end() ? 0u : it->second;
}

void GlesCaptureState::delete_resource(uint64_t key) {
  if (key == 0u) {
    return;
  }
  std::lock_guard<std::mutex> lock(mutex_);
  const auto it = key_to_id_.find(key);
  if (it == key_to_id_.end()) {
    return;
  }
  const auto id = it->second;
  if (!active_) resources_.erase(id);
  auto snap = indirect_buffers_.find(id);
  if (snap != indirect_buffers_.end()) {
    snapshot_bytes_ -= snap->second.size();
    indirect_buffers_.erase(snap);
  }
  for (auto& ctx : inputs_) {
    for (auto& binding : ctx.second.buffers) if (binding.second == id) binding.second = 0;
    for (auto& vao : ctx.second.arrays) {
      if (vao.second.element == id) vao.second.element = 0;
      for (auto& a : vao.second.attributes) if (a.second.buffer == id) a.second.buffer = 0;
    }
  }
  key_to_id_.erase(it);
}

bool GlesCaptureState::begin_capture(
    uint32_t frames, bool require_frame_work_for_first_present) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (frames == 0u) {
    set_error_locked("frame count must be greater than zero");
    return false;
  }
  if (active_) {
    set_error_locked("capture is already active");
    return false;
  }
  if (capture_finished_) {
    set_error_locked(
        "only one capture can be triggered per target process");
    return false;
  }
  if (directory_.empty()) {
    set_error_locked("capture directory is not configured");
    return false;
  }

  std::unique_ptr<CaptureWriter> writer(new CaptureWriter());
  if (!writer->open(directory_, Api::GLES)) {
    set_error_locked(writer->last_error());
    return false;
  }
  if (have_adapter_) {
    writer->set_adapter(adapter_);
  }
  for (const auto& entry : resources_) {
    if (entry.second.kind == "buffer") continue;
    if (!writer->write_resource(entry.second)) {
      set_error_locked(writer->last_error());
      writer->finish(false);
      return false;
    }
  }

  writer_ = std::move(writer);
  active_ = true;
  finished_complete_ = false;
  remaining_frames_ = frames;
  frame_index_ = 0;
  frame_started_ = false;
  require_frame_work_for_first_present_ = require_frame_work_for_first_present;
  frame_begin_ns_ = 0;
  event_index_ = 0;
  last_timestamp_ns_ = 0;
  any_present_ = false;
  write_failed_ = false;
  thumbnail_recorded_ = false;
  injected_write_failure_.clear();
  last_error_.clear();
  return true;
}

// Both streams are append-only: emit each buffer generation once at finish.
void GlesCaptureState::flush_buffers_locked() {
  for (const auto& entry : resources_) {
    if (entry.second.kind == "buffer" && !writer_->write_resource(entry.second))
      set_write_failure_locked(writer_->last_error());
  }
}

void GlesCaptureState::finish_incomplete_locked(const std::string& warning) {
  if (active_ && writer_) {
    std::string injected;
    if (take_injected_failure_locked(injected)) {
      set_write_failure_locked(injected);
    } else if (!writer_->write_warning(warning)) {
      set_write_failure_locked(writer_->last_error());
    }
    if (frame_started_) {
      uint64_t end_ns = monotonic_now_ns();
      if (end_ns <= frame_begin_ns_) {
        end_ns = frame_begin_ns_ + 1u;
      }
      writer_->set_frame(FrameInfo{frame_index_, frame_begin_ns_, end_ns});
    }
    flush_buffers_locked();
    if (!writer_->finish(false)) {
      set_write_failure_locked(writer_->last_error());
    }
    writer_.reset();
  }
  active_ = false;
  finished_complete_ = false;
  capture_finished_ = true;
  any_present_ = false;
  clear_capture_state_locked();
}

void GlesCaptureState::stop_capture() {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    // Still clear tracked state so teardown leaves no stale handle keys.
    clear_capture_state_locked();
    return;
  }
  const std::string warning =
      any_present_
          ? "capture stopped before all requested frames completed"
          : "capture armed but no Present was observed before stop; no frame "
            "completed";
  finish_incomplete_locked(warning);
}

void GlesCaptureState::cancel_capture() {
  std::lock_guard<std::mutex> lock(mutex_);
  if (active_ && writer_) {
    finish_incomplete_locked("capture cancelled by user");
    return;
  }
  // Cancelled before starting: never allow a later start in this process.
  // A capture that already finished complete keeps its completed state.
  active_ = false;
  if (!capture_finished_) {
    finished_complete_ = false;
    capture_finished_ = true;
    any_present_ = false;
  }
  clear_capture_state_locked();
}

bool GlesCaptureState::capture_active() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return active_;
}

bool GlesCaptureState::capture_complete() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return finished_complete_;
}

bool GlesCaptureState::capture_finished() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return capture_finished_;
}

uint32_t GlesCaptureState::remaining_frames() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return remaining_frames_;
}

uint32_t GlesCaptureState::current_frame_index() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return frame_index_;
}

std::string GlesCaptureState::last_error() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return last_error_;
}

void GlesCaptureState::bind_context(uint64_t context_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  current_[std::this_thread::get_id()] = context_id;
  if (context_id != context_id_) {
    reset_bindings_locked();
    context_id_ = context_id;
  }
}

void GlesCaptureState::bind_program(uint32_t program_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  program_id_ = program_id;
}

void GlesCaptureState::bind_buffer(uint32_t target, uint32_t buffer_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  auto& ctx = inputs();
  ctx.buffers[target] = buffer_id;
  if (target == kGlElementArrayBuffer) ctx.arrays[ctx.vao].element = buffer_id;
}

void GlesCaptureState::bind_vertex_array(uint32_t name) {
  std::lock_guard<std::mutex> lock(mutex_);
  auto& ctx = inputs();
  ctx.vao = name;
  ctx.buffers[kGlElementArrayBuffer] = ctx.arrays[name].element;
}

void GlesCaptureState::delete_vertex_array(uint32_t name) {
  std::lock_guard<std::mutex> lock(mutex_);
  auto& ctx = inputs();
  ctx.arrays.erase(name);
  if (ctx.vao == name) {
    ctx.vao = 0;
    ctx.buffers[kGlElementArrayBuffer] = ctx.arrays[0].element;
  }
}

void GlesCaptureState::update_attribute(uint32_t slot, Attribute a, Field field) {
  if (slot >= 32) return;
  std::lock_guard<std::mutex> lock(mutex_);
  auto& ctx = inputs();
  auto& old = ctx.arrays[ctx.vao].attributes[slot];
  if (field == Field::Enabled) old.enabled = a.enabled;
  else if (field == Field::Divisor) old.divisor = a.divisor;
  else {
    a.enabled = old.enabled;
    a.divisor = old.divisor;
    a.buffer = ctx.buffers[kGlArrayBuffer];
    old = a;
  }
}

GlesCaptureState::VertexArray GlesCaptureState::vertex_array() const {
  std::lock_guard<std::mutex> lock(mutex_);
  auto& ctx = inputs();
  return ctx.arrays[ctx.vao];
}

uint32_t GlesCaptureState::bound_buffer(uint32_t target) const {
  std::lock_guard<std::mutex> lock(mutex_);
  return inputs().buffers[target];
}

void GlesCaptureState::set_buffer_length(uint32_t id, uint64_t length) {
  std::lock_guard<std::mutex> lock(mutex_);
  auto it = resources_.find(id);
  if (it == resources_.end()) return;
  it->second.length = length;
  it->second.details["byte_size"] = length;
}

void GlesCaptureState::set_draw_geometry(nlohmann::json geometry, uint32_t position) {
  std::lock_guard<std::mutex> lock(mutex_);
  inputs().geometry = std::move(geometry);
  inputs().position = position;
}

void GlesCaptureState::bind_framebuffer(uint32_t target,
                                        uint32_t framebuffer_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (target == kGlFramebuffer) {
    read_framebuffer_ = framebuffer_id;
    draw_framebuffer_ = framebuffer_id;
  } else if (target == kGlReadFramebuffer) {
    read_framebuffer_ = framebuffer_id;
  } else if (target == kGlDrawFramebuffer) {
    draw_framebuffer_ = framebuffer_id;
  }
}

void GlesCaptureState::set_viewport(int32_t x, int32_t y, int32_t width,
                                    int32_t height) {
  std::lock_guard<std::mutex> lock(mutex_);
  viewport_x_ = x;
  viewport_y_ = y;
  viewport_width_ = width;
  viewport_height_ = height;
}

void GlesCaptureState::set_clear_color(float r, float g, float b, float a) {
  std::lock_guard<std::mutex> lock(mutex_);
  clear_color_[0] = r;
  clear_color_[1] = g;
  clear_color_[2] = b;
  clear_color_[3] = a;
}

void GlesCaptureState::set_clear_depth(float depth) {
  std::lock_guard<std::mutex> lock(mutex_);
  clear_depth_ = depth;
}

void GlesCaptureState::set_clear_stencil(int32_t stencil) {
  std::lock_guard<std::mutex> lock(mutex_);
  clear_stencil_ = stencil;
}

void GlesCaptureState::set_capability(uint32_t capability, bool enabled) {
  std::lock_guard<std::mutex> lock(mutex_);
  switch (capability) {
    case 0x0BE2u: blend_enabled_ = enabled; break;
    case 0x0B71u: depth_test_ = enabled; break;
    case 0x0B90u: stencil_test_ = enabled; break;
    case 0x0B44u: cull_face_enabled_ = enabled; break;
    case 0x0C11u: scissor_test_ = enabled; break;
    case 0x8037u: polygon_offset_fill_ = enabled; break;
    case 0x0BD0u: dither_ = enabled; break;
    case 0x809Eu: sample_alpha_to_coverage_ = enabled; break;
    case 0x80A0u: sample_coverage_ = enabled; break;
    case 0x8C89u: rasterizer_discard_ = enabled; break;
    default: break;
  }
}

void GlesCaptureState::set_blend_func(uint32_t src_rgb, uint32_t dst_rgb,
                                      uint32_t src_alpha,
                                      uint32_t dst_alpha) {
  std::lock_guard<std::mutex> lock(mutex_);
  blend_src_rgb_ = src_rgb;
  blend_dst_rgb_ = dst_rgb;
  blend_src_alpha_ = src_alpha;
  blend_dst_alpha_ = dst_alpha;
}

void GlesCaptureState::set_blend_equation(uint32_t mode_rgb,
                                          uint32_t mode_alpha) {
  std::lock_guard<std::mutex> lock(mutex_);
  blend_equation_rgb_ = mode_rgb;
  blend_equation_alpha_ = mode_alpha;
}

void GlesCaptureState::set_depth_mask(bool enabled) {
  std::lock_guard<std::mutex> lock(mutex_);
  depth_mask_ = enabled;
}

void GlesCaptureState::set_depth_func(uint32_t func) {
  std::lock_guard<std::mutex> lock(mutex_);
  depth_func_ = func;
}

void GlesCaptureState::set_cull_face(uint32_t mode) {
  std::lock_guard<std::mutex> lock(mutex_);
  cull_face_mode_ = mode;
}

void GlesCaptureState::set_front_face(uint32_t mode) {
  std::lock_guard<std::mutex> lock(mutex_);
  front_face_ = mode;
}

void GlesCaptureState::set_color_mask(bool red, bool green, bool blue,
                                      bool alpha) {
  std::lock_guard<std::mutex> lock(mutex_);
  color_mask_[0] = red;
  color_mask_[1] = green;
  color_mask_[2] = blue;
  color_mask_[3] = alpha;
}

void GlesCaptureState::set_stencil_func(uint32_t face, uint32_t func,
                                        int32_t ref, uint32_t mask) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (face == 0x0404u || face == 0x0408u) {
    stencil_func_front_ = func;
    stencil_ref_front_ = ref;
    stencil_value_mask_front_ = mask;
  }
  if (face == 0x0405u || face == 0x0408u) {
    stencil_func_back_ = func;
    stencil_ref_back_ = ref;
    stencil_value_mask_back_ = mask;
  }
}

void GlesCaptureState::set_stencil_op(uint32_t face, uint32_t fail,
                                      uint32_t zfail, uint32_t zpass) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (face == 0x0404u || face == 0x0408u) {
    stencil_fail_front_ = fail;
    stencil_zfail_front_ = zfail;
    stencil_zpass_front_ = zpass;
  }
  if (face == 0x0405u || face == 0x0408u) {
    stencil_fail_back_ = fail;
    stencil_zfail_back_ = zfail;
    stencil_zpass_back_ = zpass;
  }
}

void GlesCaptureState::set_stencil_mask(uint32_t face, uint32_t mask) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (face == 0x0404u || face == 0x0408u) {
    stencil_write_mask_front_ = mask;
  }
  if (face == 0x0405u || face == 0x0408u) {
    stencil_write_mask_back_ = mask;
  }
}

void GlesCaptureState::set_scissor(int32_t x, int32_t y, int32_t width,
                                   int32_t height) {
  std::lock_guard<std::mutex> lock(mutex_);
  scissor_box_[0] = x;
  scissor_box_[1] = y;
  scissor_box_[2] = width;
  scissor_box_[3] = height;
}

void GlesCaptureState::set_polygon_offset(float factor, float units) {
  std::lock_guard<std::mutex> lock(mutex_);
  polygon_offset_factor_ = factor;
  polygon_offset_units_ = units;
}

void GlesCaptureState::record_buffer_data(uint32_t target, const void* data,
                                          size_t size, uint64_t offset,
                                          bool replace) {
  std::lock_guard<std::mutex> lock(mutex_);
  const auto id = inputs().buffers[target];
  if (!id) return;
  if (replace && resources_.count(id)) {
    resources_[id].length = size;
    resources_[id].details["byte_size"] = size;
  }
  auto& buffer = indirect_buffers_[id];
  snapshot_bytes_ -= buffer.size();
  if (replace || !data) std::vector<uint8_t>().swap(buffer);
  // Only retain a contiguous observed prefix. Never fill gaps with zeroes.
  if (data && offset <= buffer.size() && offset < kMaxIndirectBufferBytes) {
    const size_t take = std::min(size, kMaxIndirectBufferBytes - size_t(offset));
    const size_t end = size_t(offset) + take;
    if (snapshot_bytes_ + end > 8u * 1024u * 1024u) {
      std::vector<uint8_t>().swap(buffer);
    } else {
      if (buffer.size() < end) buffer.resize(end);
      if (take) std::memcpy(buffer.data() + offset, data, take);
    }
  }
  snapshot_bytes_ += buffer.size();
}

bool GlesCaptureState::read_snapshot(uint32_t id, uint64_t offset, size_t bytes, void* out) const {
  std::lock_guard<std::mutex> lock(mutex_);
  auto it = indirect_buffers_.find(id);
  if (!out || it == indirect_buffers_.end() || offset > it->second.size() ||
      bytes > it->second.size() - offset) return false;
  std::memcpy(out, it->second.data() + offset, bytes);
  return true;
}

uint64_t GlesCaptureState::start_event_locked(
    const std::string& kind, const std::string& name, nlohmann::json details,
    uint32_t* event_index_out) {
  if (!active_ || !writer_) {
    return 0u;
  }
  uint64_t ts = monotonic_now_ns();
  if (ts <= last_timestamp_ns_) {
    ts = last_timestamp_ns_ + 1u;
  }
  last_timestamp_ns_ = ts;
  if (!frame_started_) {
    frame_started_ = true;
    frame_begin_ns_ = ts;
  }
  if (kind == "draw") {
    auto& ctx = inputs();
    if (!ctx.geometry.is_null()) {
      details["geometry"] = std::move(ctx.geometry);
      if (ctx.position) details["array_buffer"] = ctx.position;
    } else {
      details["geometry"] = {{"status", "unavailable"}, {"reason", "no vertex layout supplied"},
          {"positions", nlohmann::json::array()}, {"indices", nlohmann::json::array()},
          {"attributes", nlohmann::json::array()}};
    }
  }
  EventRecord event;
  event.index = event_index_++;
  if (event_index_out != nullptr) {
    *event_index_out = event.index;
  }
  event.kind = kind;
  event.name = name;
  event.timestamp_ns = ts;
  event.details = std::move(details);
  std::string injected;
  if (take_injected_failure_locked(injected)) {
    set_write_failure_locked(injected);
  } else if (!writer_->write_event(event)) {
    set_write_failure_locked(writer_->last_error());
  }
  return ts;
}

nlohmann::json GlesCaptureState::binding_details_locked() const {
  nlohmann::json details = nlohmann::json::object();
  details["context"] = current_[std::this_thread::get_id()];
  details["vertex_array"] = inputs().vao;
  details["program"] = program_id_;
  details["array_buffer"] = inputs().buffers[kGlArrayBuffer];
  details["element_array_buffer"] = inputs().buffers[kGlElementArrayBuffer];
  details["framebuffer"] = draw_framebuffer_;
  details["read_framebuffer"] = read_framebuffer_;
  details["draw_indirect_buffer"] = inputs().buffers[kGlDrawIndirectBuffer];
  details["viewport"] = nlohmann::json::array(
      {viewport_x_, viewport_y_, viewport_width_, viewport_height_});
  details["render_state"] = render_state_json_locked();
  return details;
}

void GlesCaptureState::record_clear(uint32_t mask) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = binding_details_locked();
  details["mask"] = mask;
  details["color"] = (mask & kGlColorBufferBit) != 0u;
  details["depth"] = (mask & kGlDepthBufferBit) != 0u;
  details["stencil"] = (mask & kGlStencilBufferBit) != 0u;
  details["clear_color"] = nlohmann::json::array(
      {clear_color_[0], clear_color_[1], clear_color_[2], clear_color_[3]});
  details["clear_depth"] = clear_depth_;
  details["clear_stencil"] = clear_stencil_;
  (void)start_event_locked("clear", "glClear", std::move(details));
}

int32_t GlesCaptureState::record_draw_arrays(const char* name, uint32_t mode,
                                             int32_t first, int32_t count,
                                             int32_t instance_count,
                                             bool instanced) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return -1;
  }
  nlohmann::json details = binding_details_locked();
  details["draw_kind"] = instanced ? "arrays_instanced" : "arrays";
  details["primitive_mode"] = mode;
  details["mode_name"] = mode_name(mode);
  details["count"] = count;
  details["vertex_count"] = count;
  details["index_count"] = 0;
  details["type"] = 0u;
  details["type_name"] = "";
  details["indexed"] = false;
  details["instanced"] = instanced;
  details["first_vertex"] = first;
  details["first_index"] = 0;
  details["first_instance"] = 0;
  details["instance_count"] = instance_count;
  details["indices"] = static_cast<uint64_t>(0u);
  uint32_t index = 0u;
  start_event_locked("draw", name == nullptr ? "glDrawArrays" : name,
                     std::move(details), &index);
  return static_cast<int32_t>(index);
}

int32_t GlesCaptureState::record_draw_elements(const char* name, uint32_t mode,
                                               int32_t count, uint32_t type,
                                               uint64_t indices,
                                               int32_t instance_count,
                                               bool instanced,
                                               int32_t base_vertex) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return -1;
  }
  nlohmann::json details = binding_details_locked();
  details["draw_kind"] = instanced ? "elements_instanced" : "elements";
  details["primitive_mode"] = mode;
  details["mode_name"] = mode_name(mode);
  details["count"] = count;
  details["vertex_count"] = 0;
  details["index_count"] = count;
  details["type"] = type;
  details["type_name"] = index_type_name(type);
  details["indexed"] = true;
  details["instanced"] = instanced;
  details["first_vertex"] = 0;
  details["first_index"] = 0;
  details["first_instance"] = 0;
  details["base_vertex"] = base_vertex;
  details["instance_count"] = instance_count;
  details["indices"] = indices;
  uint32_t index = 0u;
  start_event_locked("draw", name == nullptr ? "glDrawElements" : name,
                     std::move(details), &index);
  return static_cast<int32_t>(index);
}

bool GlesCaptureState::has_indirect_buffer_snapshot() const {
  std::lock_guard<std::mutex> lock(mutex_);
  if (inputs().buffers[kGlDrawIndirectBuffer] == 0u) return false;
  const auto it = indirect_buffers_.find(inputs().buffers[kGlDrawIndirectBuffer]);
  return it != indirect_buffers_.end() && !it->second.empty();
}

void GlesCaptureState::copy_buffer_data(uint32_t read_target,
                                       uint32_t write_target,
                                       uint64_t read_offset,
                                       uint64_t write_offset, size_t size) {
  if (!size) return;
  std::vector<uint8_t> bytes(std::min(size, kMaxIndirectBufferBytes));
  bool known = read_snapshot(bound_buffer(read_target), read_offset, bytes.size(), bytes.data());
  record_buffer_data(write_target, known ? bytes.data() : nullptr, bytes.size(), write_offset, false);
}

int32_t GlesCaptureState::record_draw_arrays_indirect(const char* name,
                                                      uint32_t mode,
                                                      uint64_t offset) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return -1;
  }
  uint32_t count = 0u;
  uint32_t instance_count = 1u;
  uint32_t first = 0u;
  uint32_t base_instance = 0u;
  bool args_known = false;
  const auto it = indirect_buffers_.find(inputs().buffers[kGlDrawIndirectBuffer]);
  if (inputs().buffers[kGlDrawIndirectBuffer] != 0u && it != indirect_buffers_.end() &&
      offset <= it->second.size() && 16u <= it->second.size() - offset) {
    const uint8_t* raw = it->second.data() + static_cast<size_t>(offset);
    count = static_cast<uint32_t>(raw[0]) |
            (static_cast<uint32_t>(raw[1]) << 8) |
            (static_cast<uint32_t>(raw[2]) << 16) |
            (static_cast<uint32_t>(raw[3]) << 24);
    instance_count = static_cast<uint32_t>(raw[4]) |
                     (static_cast<uint32_t>(raw[5]) << 8) |
                     (static_cast<uint32_t>(raw[6]) << 16) |
                     (static_cast<uint32_t>(raw[7]) << 24);
    first = static_cast<uint32_t>(raw[8]) |
            (static_cast<uint32_t>(raw[9]) << 8) |
            (static_cast<uint32_t>(raw[10]) << 16) |
            (static_cast<uint32_t>(raw[11]) << 24);
    base_instance = static_cast<uint32_t>(raw[12]) |
                    (static_cast<uint32_t>(raw[13]) << 8) |
                    (static_cast<uint32_t>(raw[14]) << 16) |
                    (static_cast<uint32_t>(raw[15]) << 24);
    args_known = true;
  }
  nlohmann::json details = binding_details_locked();
  details["draw_kind"] = "arrays_indirect";
  details["primitive_mode"] = mode;
  details["mode_name"] = mode_name(mode);
  details["count"] = static_cast<int32_t>(count);
  details["vertex_count"] = static_cast<int32_t>(count);
  details["index_count"] = 0;
  details["type"] = 0u;
  details["type_name"] = "";
  details["indexed"] = false;
  details["instanced"] = instance_count > 1u;
  details["first_vertex"] = static_cast<int32_t>(first);
  details["first_index"] = 0;
  details["first_instance"] = static_cast<int32_t>(base_instance);
  details["instance_count"] = static_cast<int32_t>(instance_count);
  details["base_instance"] = base_instance;
  details["indices"] = static_cast<uint64_t>(0u);
  details["indirect"] = true;
  details["indirect_offset"] = offset;
  details["indirect_args_known"] = args_known;
  uint32_t index = 0u;
  start_event_locked("draw", name == nullptr ? "glDrawArraysIndirect" : name,
                     std::move(details), &index);
  return static_cast<int32_t>(index);
}

int32_t GlesCaptureState::record_draw_elements_indirect(const char* name,
                                                        uint32_t mode,
                                                        uint32_t type,
                                                        uint64_t offset) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return -1;
  }
  uint32_t count = 0u;
  uint32_t instance_count = 1u;
  uint32_t first_index = 0u;
  uint32_t base_vertex = 0u;
  uint32_t base_instance = 0u;
  bool args_known = false;
  const auto it = indirect_buffers_.find(inputs().buffers[kGlDrawIndirectBuffer]);
  if (inputs().buffers[kGlDrawIndirectBuffer] != 0u && it != indirect_buffers_.end() &&
      offset <= it->second.size() && 20u <= it->second.size() - offset) {
    const uint8_t* raw = it->second.data() + static_cast<size_t>(offset);
    auto read_u32 = [raw](size_t index) -> uint32_t {
      const uint8_t* p = raw + index * 4u;
      return static_cast<uint32_t>(p[0]) |
             (static_cast<uint32_t>(p[1]) << 8) |
             (static_cast<uint32_t>(p[2]) << 16) |
             (static_cast<uint32_t>(p[3]) << 24);
    };
    count = read_u32(0);
    instance_count = read_u32(1);
    first_index = read_u32(2);
    base_vertex = read_u32(3);
    base_instance = read_u32(4);
    args_known = true;
  }
  nlohmann::json details = binding_details_locked();
  details["draw_kind"] = "elements_indirect";
  details["primitive_mode"] = mode;
  details["mode_name"] = mode_name(mode);
  details["count"] = static_cast<int32_t>(count);
  details["vertex_count"] = 0;
  details["index_count"] = static_cast<int32_t>(count);
  details["type"] = type;
  details["type_name"] = index_type_name(type);
  details["indexed"] = true;
  details["instanced"] = instance_count > 1u;
  details["first_vertex"] = 0;
  details["first_index"] = static_cast<int32_t>(first_index);
  details["first_instance"] = static_cast<int32_t>(base_instance);
  details["instance_count"] = static_cast<int32_t>(instance_count);
  details["base_vertex"] = base_vertex;
  details["base_instance"] = base_instance;
  details["indices"] = static_cast<uint64_t>(0u);
  details["indirect"] = true;
  details["indirect_offset"] = offset;
  details["indirect_args_known"] = args_known;
  uint32_t index = 0u;
  start_event_locked("draw",
                     name == nullptr ? "glDrawElementsIndirect" : name,
                     std::move(details), &index);
  return static_cast<int32_t>(index);
}

void GlesCaptureState::record_present(const char* name, uint32_t surface_id,
                                      uint32_t damage_rect_count) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  if (!present_recordable_locked()) {
    // No non-Present frame event has been recorded since the capture began at
    // the trigger boundary: this Present comes from another in-process EGL
    // context. Ignore it so the target's next full frame is recorded.
    return;
  }
  require_frame_work_for_first_present_ = false;
  any_present_ = true;
  const char* swap_name = name == nullptr ? "eglSwapBuffers" : name;
  nlohmann::json details = nlohmann::json::object();
  details["surface"] = surface_id;
  details["damage_rect_count"] = damage_rect_count;
  /* Records which entry point produced this present:
   * "khr" for eglSwapBuffersWithDamageKHR, "core" for eglSwapBuffers. */
  details["swap"] =
      std::strcmp(swap_name, "eglSwapBuffersWithDamageKHR") == 0 ? "khr"
                                                                 : "core";
  const uint64_t ts = start_event_locked("present", swap_name,
                                         std::move(details));
  if (ts == 0u || !writer_) {
    return;
  }

  uint64_t end_ns = ts;
  if (end_ns <= frame_begin_ns_) {
    end_ns = frame_begin_ns_ + 1u;
  }
  writer_->set_frame(FrameInfo{frame_index_, frame_begin_ns_, end_ns});
  frame_started_ = false;

  if (remaining_frames_ > 0u) {
    --remaining_frames_;
  }
  if (remaining_frames_ == 0u) {
    flush_buffers_locked();
    const bool requested_complete = !write_failed_;
    if (!writer_->finish(requested_complete)) {
      set_write_failure_locked(writer_->last_error());
      finished_complete_ = false;
    } else if (requested_complete) {
      finished_complete_ = true;
      last_error_.clear();
    } else {
      finished_complete_ = false;
    }
    writer_.reset();
    active_ = false;
    capture_finished_ = true;
    any_present_ = false;
    clear_capture_state_locked();
  } else {
    ++frame_index_;
  }
}

void GlesCaptureState::record_timings(
    uint32_t frame_index, uint64_t frame_gpu_time_ns,
    const std::vector<std::pair<uint32_t, uint64_t>>& results) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["frame"] = frame_index;
  if (frame_gpu_time_ns > 0u) {
    details["frame_gpu_time_ns"] = frame_gpu_time_ns;
  }
  nlohmann::json rows = nlohmann::json::array();
  for (const auto& result : results) {
    rows.push_back({result.first, result.second});
  }
  details["results"] = rows;
  (void)start_event_locked("gpu_timings", "gpu_timings", std::move(details));
}

bool GlesCaptureState::present_recordable_locked() const {
  return active_ && writer_ &&
         !(require_frame_work_for_first_present_ && !frame_started_);
}

bool GlesCaptureState::present_recordable() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return present_recordable_locked();
}

bool GlesCaptureState::thumbnail_due() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return present_recordable_locked() && !thumbnail_recorded_ &&
         remaining_frames_ == 1u;
}

bool GlesCaptureState::record_thumbnail_rgba(
    uint32_t width, uint32_t height, const std::vector<uint8_t>& rgba) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!present_recordable_locked() || thumbnail_recorded_) {
    return false;
  }
  thumbnail_recorded_ = true;
  // Thumbnail is optional: a write failure records a warning in the capture
  // but must not mark the capture itself as failed/incomplete.
  return writer_->write_thumbnail_rgba(width, height, rgba);
}

void GlesCaptureState::note_thumbnail_unavailable(const std::string& reason) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!present_recordable_locked() || thumbnail_recorded_) {
    return;
  }
  thumbnail_recorded_ = true;
  const std::string message =
      "thumbnail unavailable: " + (reason.empty() ? "unknown reason" : reason);
  (void)writer_->write_warning(message);
}

}  // namespace perfcattle
