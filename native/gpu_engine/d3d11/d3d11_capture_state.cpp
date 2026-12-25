#include "d3d11_capture_state.h"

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

template <typename Map>
void bind_slots(Map& slots, uint32_t start_slot,
                const std::vector<std::pair<uint32_t, uint32_t>>& values) {
  const uint32_t end_slot = start_slot + static_cast<uint32_t>(values.size());
  for (auto it = slots.begin(); it != slots.end();) {
    if (it->first >= start_slot && it->first < end_slot) {
      it = slots.erase(it);
    } else {
      ++it;
    }
  }
  for (const auto& entry : values) {
    if (entry.second != 0u) {
      slots[entry.first] = entry.second;
    }
  }
}

}  // namespace

const char* d3d11_topology_name(uint32_t topology_code) noexcept {
  switch (topology_code) {
    case 0u:
      return "undefined";
    case 1u:
      return "pointlist";
    case 2u:
      return "linelist";
    case 3u:
      return "linestrip";
    case 4u:
      return "trianglelist";
    case 5u:
      return "trianglestrip";
    case 10u:
      return "linelist_adj";
    case 11u:
      return "linestrip_adj";
    case 12u:
      return "trianglelist_adj";
    case 13u:
      return "trianglestrip_adj";
    default:
      return "unknown";
  }
}

const char* d3d11_index_format_name(uint32_t format_code) noexcept {
  switch (format_code) {
    case 57u:
      return "R16_UINT";
    case 42u:
      return "R32_UINT";
    default:
      return "unknown";
  }
}

D3D11CaptureState::D3D11CaptureState() = default;
D3D11CaptureState::~D3D11CaptureState() = default;

void D3D11CaptureState::set_error_locked(const std::string& message) {
  last_error_ = message.empty() ? "unknown error" : message;
}

void D3D11CaptureState::set_write_failure_locked(const std::string& message) {
  write_failed_ = true;
  // Keep the first recorded failure; never let a later success clear it.
  if (last_error_.empty()) {
    set_error_locked(message);
  }
}

bool D3D11CaptureState::take_injected_failure_locked(std::string& message) {
  if (injected_write_failure_.empty()) {
    return false;
  }
  message = injected_write_failure_;
  injected_write_failure_.clear();
  return true;
}

void D3D11CaptureState::clear_capture_state_locked() {
  key_to_id_.clear();
  resources_.clear();
  next_resource_id_ = 1;
  render_targets_.clear();
  depth_stencil_ = 0;
  input_layout_ = 0;
  vertex_buffers_.clear();
  index_buffer_ = 0;
  index_format_ = 0;
  index_offset_ = 0;
  vertex_shader_ = 0;
  pixel_shader_ = 0;
  compute_shader_ = 0;
  topology_ = 0;
  ps_shader_resources_.clear();
  cs_shader_resources_.clear();
  thumbnail_recorded_ = false;
  injected_write_failure_.clear();
}

void D3D11CaptureState::inject_writer_failure_for_testing(
    const std::string& message) {
  std::lock_guard<std::mutex> lock(mutex_);
  injected_write_failure_ = message.empty() ? "injected write failure" : message;
}

void D3D11CaptureState::set_capture_directory(
    const std::filesystem::path& directory) {
  std::lock_guard<std::mutex> lock(mutex_);
  directory_ = directory;
}

std::filesystem::path D3D11CaptureState::capture_directory() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return directory_;
}

void D3D11CaptureState::set_adapter(const AdapterInfo& adapter) {
  std::lock_guard<std::mutex> lock(mutex_);
  adapter_ = adapter;
  have_adapter_ = true;
  if (active_ && writer_) {
    writer_->set_adapter(adapter);
  }
}

uint32_t D3D11CaptureState::register_resource(uint64_t key,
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

uint32_t D3D11CaptureState::find_resource(uint64_t key) const {
  if (key == 0u) {
    return 0u;
  }
  std::lock_guard<std::mutex> lock(mutex_);
  const auto it = key_to_id_.find(key);
  return it == key_to_id_.end() ? 0u : it->second;
}

bool D3D11CaptureState::begin_capture(uint32_t frames) {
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
  if (!writer->open(directory_, Api::D3D11)) {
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

void D3D11CaptureState::stop_capture() {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    // Still clear tracked state so teardown leaves no stale pointer keys.
    clear_capture_state_locked();
    return;
  }
  const std::string warning =
      any_present_
          ? "capture stopped before all requested frames completed"
          : "capture armed but no Present was observed before stop; no frame "
            "completed";
  std::string injected;
  if (take_injected_failure_locked(injected)) {
    set_write_failure_locked(injected);
  } else if (!writer_->write_warning(warning)) {
    set_write_failure_locked(writer_->last_error());
  }
  if (frame_started_) {
    // Leave the incomplete frame's end at the current monotonic time so the
    // sidecar still has a consistent (non-decreasing) frame record.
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
  active_ = false;
  finished_complete_ = false;
  capture_finished_ = true;
  any_present_ = false;
  clear_capture_state_locked();
}

bool D3D11CaptureState::capture_active() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return active_;
}

bool D3D11CaptureState::capture_complete() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return finished_complete_;
}

bool D3D11CaptureState::capture_finished() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return capture_finished_;
}

uint32_t D3D11CaptureState::remaining_frames() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return remaining_frames_;
}

uint32_t D3D11CaptureState::current_frame_index() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return frame_index_;
}

std::string D3D11CaptureState::last_error() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return last_error_;
}

void D3D11CaptureState::bind_render_targets(
    const std::vector<uint32_t>& rtvs, uint32_t dsv_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  render_targets_ = rtvs;
  depth_stencil_ = dsv_id;
}

void D3D11CaptureState::bind_input_layout(uint32_t id) {
  std::lock_guard<std::mutex> lock(mutex_);
  input_layout_ = id;
}

void D3D11CaptureState::bind_vertex_buffers(
    uint32_t start_slot, const std::vector<D3D11VertexBufferBinding>& bindings) {
  std::lock_guard<std::mutex> lock(mutex_);
  const uint32_t end_slot = start_slot + static_cast<uint32_t>(bindings.size());
  for (auto it = vertex_buffers_.begin(); it != vertex_buffers_.end();) {
    if (it->first >= start_slot && it->first < end_slot) {
      it = vertex_buffers_.erase(it);
    } else {
      ++it;
    }
  }
  for (const D3D11VertexBufferBinding& binding : bindings) {
    if (binding.id != 0u) {
      vertex_buffers_[binding.slot] = binding;
    }
  }
}

void D3D11CaptureState::bind_index_buffer(uint32_t id, uint32_t format_code,
                                          uint32_t offset) {
  std::lock_guard<std::mutex> lock(mutex_);
  index_buffer_ = id;
  index_format_ = format_code;
  index_offset_ = offset;
}

void D3D11CaptureState::bind_vertex_shader(uint32_t id) {
  std::lock_guard<std::mutex> lock(mutex_);
  vertex_shader_ = id;
}

void D3D11CaptureState::bind_pixel_shader(uint32_t id) {
  std::lock_guard<std::mutex> lock(mutex_);
  pixel_shader_ = id;
}

void D3D11CaptureState::bind_compute_shader(uint32_t id) {
  std::lock_guard<std::mutex> lock(mutex_);
  compute_shader_ = id;
}

void D3D11CaptureState::bind_primitive_topology(uint32_t topology_code) {
  std::lock_guard<std::mutex> lock(mutex_);
  topology_ = topology_code;
}

void D3D11CaptureState::bind_ps_shader_resources(
    uint32_t start_slot, const std::vector<uint32_t>& ids) {
  std::lock_guard<std::mutex> lock(mutex_);
  std::vector<std::pair<uint32_t, uint32_t>> values;
  values.reserve(ids.size());
  for (size_t i = 0; i < ids.size(); ++i) {
    values.emplace_back(start_slot + static_cast<uint32_t>(i), ids[i]);
  }
  bind_slots(ps_shader_resources_, start_slot, values);
}

void D3D11CaptureState::bind_cs_shader_resources(
    uint32_t start_slot, const std::vector<uint32_t>& ids) {
  std::lock_guard<std::mutex> lock(mutex_);
  std::vector<std::pair<uint32_t, uint32_t>> values;
  values.reserve(ids.size());
  for (size_t i = 0; i < ids.size(); ++i) {
    values.emplace_back(start_slot + static_cast<uint32_t>(i), ids[i]);
  }
  bind_slots(cs_shader_resources_, start_slot, values);
}

uint64_t D3D11CaptureState::start_event_locked(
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

void D3D11CaptureState::record_clear_rtv(uint32_t rtv_id,
                                         const float color[4]) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["rtv"] = rtv_id;
  nlohmann::json color_array = nlohmann::json::array();
  for (int i = 0; i < 4; ++i) {
    color_array.push_back(color != nullptr ? color[i] : 0.0f);
  }
  details["color"] = std::move(color_array);
  (void)start_event_locked("clear", "ClearRenderTargetView",
                           std::move(details));
}

void D3D11CaptureState::record_clear_dsv(uint32_t dsv_id, uint32_t flags,
                                         float depth, uint8_t stencil) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["dsv"] = dsv_id;
  details["flags"] = flags;
  details["depth"] = depth;
  details["stencil"] = static_cast<uint32_t>(stencil);
  (void)start_event_locked("clear", "ClearDepthStencilView",
                           std::move(details));
}

nlohmann::json D3D11CaptureState::draw_details_locked() const {
  nlohmann::json details = nlohmann::json::object();

  nlohmann::json rtvs = nlohmann::json::array();
  for (uint32_t id : render_targets_) {
    rtvs.push_back(id);
  }
  details["render_targets"] = std::move(rtvs);
  details["depth_stencil"] = depth_stencil_;

  nlohmann::json vertex_buffers = nlohmann::json::array();
  nlohmann::json vertex_buffer_strides = nlohmann::json::array();
  nlohmann::json vertex_buffer_offsets = nlohmann::json::array();
  for (const auto& entry : vertex_buffers_) {
    vertex_buffers.push_back(entry.second.id);
    vertex_buffer_strides.push_back(entry.second.stride);
    vertex_buffer_offsets.push_back(entry.second.offset);
  }
  details["vertex_buffers"] = std::move(vertex_buffers);
  details["vertex_buffer_strides"] = std::move(vertex_buffer_strides);
  details["vertex_buffer_offsets"] = std::move(vertex_buffer_offsets);

  details["index_buffer"] = index_buffer_;
  details["index_format"] = d3d11_index_format_name(index_format_);
  details["index_offset"] = index_offset_;
  details["input_layout"] = input_layout_;
  details["vertex_shader"] = vertex_shader_;
  details["pixel_shader"] = pixel_shader_;
  details["compute_shader"] = compute_shader_;
  details["topology"] = d3d11_topology_name(topology_);

  nlohmann::json shader_resources = nlohmann::json::array();
  for (const auto& entry : ps_shader_resources_) {
    shader_resources.push_back(entry.second);
  }
  details["shader_resources"] = std::move(shader_resources);
  return details;
}

void D3D11CaptureState::record_draw(const std::string& name,
                                    uint32_t vertex_count,
                                    uint32_t index_count,
                                    uint32_t start_vertex,
                                    uint32_t start_index, int32_t base_vertex,
                                    uint32_t instance_count,
                                    uint32_t start_instance) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = draw_details_locked();
  details["vertex_count"] = vertex_count;
  details["index_count"] = index_count;
  details["start_vertex"] = start_vertex;
  details["start_index"] = start_index;
  details["base_vertex"] = base_vertex;
  details["instance_count"] = instance_count;
  details["start_instance"] = start_instance;
  (void)start_event_locked("draw", name, std::move(details));
}

void D3D11CaptureState::record_dispatch(const std::string& name, uint32_t x,
                                        uint32_t y, uint32_t z) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["thread_group_count_x"] = x;
  details["thread_group_count_y"] = y;
  details["thread_group_count_z"] = z;
  details["compute_shader"] = compute_shader_;
  nlohmann::json shader_resources = nlohmann::json::array();
  for (const auto& entry : cs_shader_resources_) {
    shader_resources.push_back(entry.second);
  }
  details["shader_resources"] = std::move(shader_resources);
  (void)start_event_locked("dispatch", name, std::move(details));
}

void D3D11CaptureState::record_present(uint32_t swapchain_id,
                                       uint32_t sync_interval,
                                       uint32_t flags) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  any_present_ = true;
  nlohmann::json details = nlohmann::json::object();
  details["swapchain"] = swapchain_id;
  details["sync_interval"] = sync_interval;
  details["flags"] = flags;
  const uint64_t ts =
      start_event_locked("present", "Present", std::move(details));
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

bool D3D11CaptureState::thumbnail_due() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return active_ && writer_ && !thumbnail_recorded_ && remaining_frames_ == 1u;
}

bool D3D11CaptureState::record_thumbnail_rgba(
    uint32_t width, uint32_t height, const std::vector<uint8_t>& rgba) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_ || thumbnail_recorded_) {
    return false;
  }
  thumbnail_recorded_ = true;
  // Thumbnail is optional: a write failure records a warning in the capture
  // but must not mark the capture itself as failed/incomplete.
  return writer_->write_thumbnail_rgba(width, height, rgba);
}

void D3D11CaptureState::note_thumbnail_unavailable(const std::string& reason) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_ || thumbnail_recorded_) {
    return;
  }
  thumbnail_recorded_ = true;
  const std::string message =
      "thumbnail unavailable: " + (reason.empty() ? "unknown reason" : reason);
  (void)writer_->write_warning(message);
}

}  // namespace perfcattle
