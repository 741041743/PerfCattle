#include "gles_capture_state.h"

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

void GlesCaptureState::reset_bindings_locked() {
  program_id_ = 0;
  array_buffer_ = 0;
  element_array_buffer_ = 0;
  bound_buffers_.clear();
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
}

void GlesCaptureState::clear_capture_state_locked() {
  key_to_id_.clear();
  resources_.clear();
  next_resource_id_ = 1;
  reset_bindings_locked();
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

  if (active_ && writer_) {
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
  if (buffer_id == 0u) {
    bound_buffers_.erase(target);
  } else {
    bound_buffers_[target] = buffer_id;
  }
  if (target == kGlArrayBuffer) {
    array_buffer_ = buffer_id;
  } else if (target == kGlElementArrayBuffer) {
    element_array_buffer_ = buffer_id;
  }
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

uint64_t GlesCaptureState::start_event_locked(
    const std::string& kind, const std::string& name, nlohmann::json details) {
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
  EventRecord event;
  event.index = event_index_++;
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
  details["context"] = context_id_;
  details["program"] = program_id_;
  details["array_buffer"] = array_buffer_;
  details["element_array_buffer"] = element_array_buffer_;
  details["framebuffer"] = draw_framebuffer_;
  details["read_framebuffer"] = read_framebuffer_;
  details["viewport"] = nlohmann::json::array(
      {viewport_x_, viewport_y_, viewport_width_, viewport_height_});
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

void GlesCaptureState::record_draw_arrays(const char* name, uint32_t mode,
                                          int32_t first, int32_t count,
                                          int32_t instance_count,
                                          bool instanced) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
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
  (void)start_event_locked("draw", name == nullptr ? "glDrawArrays" : name,
                           std::move(details));
}

void GlesCaptureState::record_draw_elements(const char* name, uint32_t mode,
                                            int32_t count, uint32_t type,
                                            uint64_t indices,
                                            int32_t instance_count,
                                            bool instanced) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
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
  details["instance_count"] = instance_count;
  details["indices"] = indices;
  (void)start_event_locked("draw", name == nullptr ? "glDrawElements" : name,
                           std::move(details));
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
