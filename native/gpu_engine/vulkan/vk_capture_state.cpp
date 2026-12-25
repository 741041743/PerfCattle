#include "vk_capture_state.h"

#include <chrono>
#include <utility>

namespace perfcattle {
namespace {

uint64_t monotonic_now_ns() {
  return static_cast<uint64_t>(
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::steady_clock::now().time_since_epoch())
          .count());
}

}  // namespace

VulkanCaptureState::VulkanCaptureState() = default;
VulkanCaptureState::~VulkanCaptureState() = default;

void VulkanCaptureState::set_error_locked(const std::string& message) {
  last_error_ = message.empty() ? "unknown error" : message;
}

void VulkanCaptureState::set_write_failure_locked(const std::string& message) {
  write_failed_ = true;
  // Keep the first recorded failure; never let a later success clear it.
  if (last_error_.empty()) {
    set_error_locked(message);
  }
}

bool VulkanCaptureState::take_injected_failure_locked(std::string& message) {
  if (injected_write_failure_.empty()) {
    return false;
  }
  message = injected_write_failure_;
  injected_write_failure_.clear();
  return true;
}

void VulkanCaptureState::clear_capture_state_locked() {
  key_to_id_.clear();
  resources_.clear();
  next_resource_id_ = 1;
  cb_pipeline_.clear();
  cb_render_pass_.clear();
  current_swapchain_ = 0;
  current_swapchain_image_ = 0;
  have_swapchain_image_ = false;
  require_frame_work_for_first_present_ = false;
  injected_write_failure_.clear();
}

void VulkanCaptureState::inject_writer_failure_for_testing(
    const std::string& message) {
  std::lock_guard<std::mutex> lock(mutex_);
  injected_write_failure_ = message.empty() ? "injected write failure" : message;
}

void VulkanCaptureState::set_capture_directory(
    const std::filesystem::path& directory) {
  std::lock_guard<std::mutex> lock(mutex_);
  directory_ = directory;
}

std::filesystem::path VulkanCaptureState::capture_directory() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return directory_;
}

void VulkanCaptureState::set_adapter(const AdapterInfo& adapter) {
  std::lock_guard<std::mutex> lock(mutex_);
  adapter_ = adapter;
  have_adapter_ = true;
  if (active_ && writer_) {
    writer_->set_adapter(adapter);
  }
}

uint32_t VulkanCaptureState::register_resource(uint64_t key,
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

uint32_t VulkanCaptureState::find_resource(uint64_t key) const {
  if (key == 0u) {
    return 0u;
  }
  std::lock_guard<std::mutex> lock(mutex_);
  const auto it = key_to_id_.find(key);
  return it == key_to_id_.end() ? 0u : it->second;
}

bool VulkanCaptureState::begin_capture(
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
  if (!writer->open(directory_, Api::Vulkan)) {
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
  injected_write_failure_.clear();
  last_error_.clear();
  return true;
}

void VulkanCaptureState::finish_incomplete_locked(const std::string& warning) {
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

void VulkanCaptureState::stop_capture() {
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

void VulkanCaptureState::cancel_capture() {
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

bool VulkanCaptureState::capture_active() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return active_;
}

bool VulkanCaptureState::capture_complete() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return finished_complete_;
}

bool VulkanCaptureState::capture_finished() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return capture_finished_;
}

uint32_t VulkanCaptureState::remaining_frames() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return remaining_frames_;
}

uint32_t VulkanCaptureState::current_frame_index() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return frame_index_;
}

std::string VulkanCaptureState::last_error() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return last_error_;
}

void VulkanCaptureState::bind_pipeline(uint64_t command_buffer,
                                       uint32_t pipeline_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (pipeline_id == 0u) {
    cb_pipeline_.erase(command_buffer);
  } else {
    cb_pipeline_[command_buffer] = pipeline_id;
  }
}

void VulkanCaptureState::bind_render_pass(uint64_t command_buffer,
                                          uint32_t render_pass_id,
                                          uint32_t framebuffer_id,
                                          uint32_t width, uint32_t height) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (render_pass_id == 0u) {
    cb_render_pass_.erase(command_buffer);
    return;
  }
  RenderPassBinding binding;
  binding.render_pass_id = render_pass_id;
  binding.framebuffer_id = framebuffer_id;
  binding.width = width;
  binding.height = height;
  cb_render_pass_[command_buffer] = binding;
}

void VulkanCaptureState::clear_command_buffer(uint64_t command_buffer) {
  std::lock_guard<std::mutex> lock(mutex_);
  cb_pipeline_.erase(command_buffer);
  cb_render_pass_.erase(command_buffer);
}

uint64_t VulkanCaptureState::start_event_locked(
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

nlohmann::json VulkanCaptureState::pipeline_details_locked(
    uint64_t command_buffer) const {
  nlohmann::json details = nlohmann::json::object();
  details["command_buffer"] = command_buffer;
  const auto pipeline_it = cb_pipeline_.find(command_buffer);
  details["pipeline"] = pipeline_it == cb_pipeline_.end() ? 0u : pipeline_it->second;
  const auto pass_it = cb_render_pass_.find(command_buffer);
  if (pass_it != cb_render_pass_.end()) {
    details["render_pass"] = pass_it->second.render_pass_id;
    details["framebuffer"] = pass_it->second.framebuffer_id;
    details["render_pass_width"] = pass_it->second.width;
    details["render_pass_height"] = pass_it->second.height;
  } else {
    details["render_pass"] = 0u;
    details["framebuffer"] = 0u;
  }
  if (have_swapchain_image_) {
    details["swapchain"] = current_swapchain_;
    details["swapchain_image_index"] = current_swapchain_image_;
  }
  return details;
}

void VulkanCaptureState::record_acquire_next_image(uint32_t swapchain_id,
                                                   uint32_t image_index) {
  std::lock_guard<std::mutex> lock(mutex_);
  current_swapchain_ = swapchain_id;
  current_swapchain_image_ = image_index;
  have_swapchain_image_ = true;
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["swapchain"] = swapchain_id;
  details["image_index"] = image_index;
  (void)start_event_locked("acquire", "AcquireNextImageKHR",
                           std::move(details));
}

void VulkanCaptureState::record_render_pass_begin(
    uint64_t command_buffer, uint32_t render_pass_id, uint32_t framebuffer_id,
    uint32_t width, uint32_t height) {
  std::lock_guard<std::mutex> lock(mutex_);
  RenderPassBinding binding;
  binding.render_pass_id = render_pass_id;
  binding.framebuffer_id = framebuffer_id;
  binding.width = width;
  binding.height = height;
  cb_render_pass_[command_buffer] = binding;
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["command_buffer"] = command_buffer;
  details["render_pass"] = render_pass_id;
  details["framebuffer"] = framebuffer_id;
  details["width"] = width;
  details["height"] = height;
  if (have_swapchain_image_) {
    details["swapchain"] = current_swapchain_;
    details["swapchain_image_index"] = current_swapchain_image_;
  }
  (void)start_event_locked("render_pass", "BeginRenderPass",
                           std::move(details));
}

void VulkanCaptureState::record_render_pass_end(uint64_t command_buffer,
                                                uint32_t render_pass_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  uint32_t effective_id = render_pass_id;
  const auto binding_it = cb_render_pass_.find(command_buffer);
  if (effective_id == 0u && binding_it != cb_render_pass_.end()) {
    effective_id = binding_it->second.render_pass_id;
  }
  cb_render_pass_.erase(command_buffer);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["command_buffer"] = command_buffer;
  details["render_pass"] = effective_id;
  (void)start_event_locked("render_pass", "EndRenderPass",
                           std::move(details));
}

void VulkanCaptureState::record_draw(uint64_t command_buffer,
                                     uint32_t vertex_count,
                                     uint32_t instance_count,
                                     uint32_t first_vertex,
                                     uint32_t first_instance) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = pipeline_details_locked(command_buffer);
  details["kind"] = "draw";
  details["vertex_count"] = vertex_count;
  details["instance_count"] = instance_count;
  details["first_vertex"] = first_vertex;
  details["first_instance"] = first_instance;
  details["index_count"] = 0u;
  details["start_vertex"] = first_vertex;
  details["start_instance"] = first_instance;
  (void)start_event_locked("draw", "Draw", std::move(details));
}

void VulkanCaptureState::record_draw_indexed(uint64_t command_buffer,
                                             uint32_t index_count,
                                             uint32_t instance_count,
                                             uint32_t first_index,
                                             int32_t vertex_offset,
                                             uint32_t first_instance) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = pipeline_details_locked(command_buffer);
  details["kind"] = "draw_indexed";
  details["index_count"] = index_count;
  details["instance_count"] = instance_count;
  details["first_index"] = first_index;
  details["start_index"] = first_index;
  details["vertex_offset"] = vertex_offset;
  details["base_vertex"] = vertex_offset;
  details["first_instance"] = first_instance;
  details["start_instance"] = first_instance;
  details["vertex_count"] = 0u;
  (void)start_event_locked("draw", "DrawIndexed", std::move(details));
}

void VulkanCaptureState::record_dispatch(uint64_t command_buffer, uint32_t x,
                                         uint32_t y, uint32_t z) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = pipeline_details_locked(command_buffer);
  details["group_count_x"] = x;
  details["group_count_y"] = y;
  details["group_count_z"] = z;
  // Parallel naming with D3D11 dispatch records.
  details["thread_group_count_x"] = x;
  details["thread_group_count_y"] = y;
  details["thread_group_count_z"] = z;
  details["compute_shader"] = details.value("pipeline", 0u);
  (void)start_event_locked("dispatch", "Dispatch", std::move(details));
}

void VulkanCaptureState::record_queue_submit(uint64_t queue_key,
                                             uint32_t submit_count) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["queue"] = queue_key;
  details["submit_count"] = submit_count;
  (void)start_event_locked("submit", "QueueSubmit", std::move(details));
}

void VulkanCaptureState::record_present(uint32_t swapchain_id,
                                        uint32_t image_index) {
  std::lock_guard<std::mutex> lock(mutex_);
  current_swapchain_ = swapchain_id;
  current_swapchain_image_ = image_index;
  have_swapchain_image_ = true;
  if (!active_ || !writer_) {
    return;
  }
  if (require_frame_work_for_first_present_ && !frame_started_) {
    // No non-Present frame event has been recorded since the capture began at
    // the trigger boundary: this Present comes from another in-process context
    // (e.g. HWUI). Ignore it so the target's next full frame is recorded.
    return;
  }
  require_frame_work_for_first_present_ = false;
  any_present_ = true;
  nlohmann::json details = nlohmann::json::object();
  details["swapchain"] = swapchain_id;
  details["image_index"] = image_index;
  const uint64_t ts =
      start_event_locked("present", "QueuePresentKHR", std::move(details));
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

}  // namespace perfcattle
