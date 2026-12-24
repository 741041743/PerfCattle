#include "d3d12_capture_state.h"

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

const char* d3d12_topology_name(uint32_t topology_code) noexcept {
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

D3D12CaptureState::D3D12CaptureState() = default;
D3D12CaptureState::~D3D12CaptureState() = default;

void D3D12CaptureState::set_error_locked(const std::string& message) {
  last_error_ = message.empty() ? "unknown error" : message;
}

void D3D12CaptureState::set_write_failure_locked(const std::string& message) {
  write_failed_ = true;
  // Keep the first recorded failure; never let a later success clear it.
  if (last_error_.empty()) {
    set_error_locked(message);
  }
}

bool D3D12CaptureState::take_injected_failure_locked(std::string& message) {
  if (injected_write_failure_.empty()) {
    return false;
  }
  message = injected_write_failure_;
  injected_write_failure_.clear();
  return true;
}

void D3D12CaptureState::clear_capture_state_locked() {
  key_to_id_.clear();
  resources_.clear();
  next_resource_id_ = 1;
  command_lists_.clear();
  injected_write_failure_.clear();
}

void D3D12CaptureState::inject_writer_failure_for_testing(
    const std::string& message) {
  std::lock_guard<std::mutex> lock(mutex_);
  injected_write_failure_ =
      message.empty() ? "injected write failure" : message;
}

void D3D12CaptureState::set_capture_directory(
    const std::filesystem::path& directory) {
  std::lock_guard<std::mutex> lock(mutex_);
  directory_ = directory;
}

std::filesystem::path D3D12CaptureState::capture_directory() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return directory_;
}

void D3D12CaptureState::set_adapter(const AdapterInfo& adapter) {
  std::lock_guard<std::mutex> lock(mutex_);
  adapter_ = adapter;
  have_adapter_ = true;
  if (active_ && writer_) {
    writer_->set_adapter(adapter);
  }
}

uint32_t D3D12CaptureState::register_resource(uint64_t key,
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

uint32_t D3D12CaptureState::find_resource(uint64_t key) const {
  if (key == 0u) {
    return 0u;
  }
  std::lock_guard<std::mutex> lock(mutex_);
  const auto it = key_to_id_.find(key);
  return it == key_to_id_.end() ? 0u : it->second;
}

uint32_t D3D12CaptureState::resource_id_for_key_locked(uint64_t key) const {
  if (key == 0u) {
    return 0u;
  }
  const auto it = key_to_id_.find(key);
  return it == key_to_id_.end() ? 0u : it->second;
}

bool D3D12CaptureState::begin_capture(uint32_t frames) {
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
    set_error_locked("only one capture can be triggered per target process");
    return false;
  }
  if (directory_.empty()) {
    set_error_locked("capture directory is not configured");
    return false;
  }

  std::unique_ptr<CaptureWriter> writer(new CaptureWriter());
  if (!writer->open(directory_, Api::D3D12)) {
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
  injected_write_failure_.clear();
  last_error_.clear();
  return true;
}

void D3D12CaptureState::stop_capture() {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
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

bool D3D12CaptureState::capture_active() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return active_;
}

bool D3D12CaptureState::capture_complete() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return finished_complete_;
}

bool D3D12CaptureState::capture_finished() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return capture_finished_;
}

bool D3D12CaptureState::frame_complete() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return finished_complete_;
}

uint32_t D3D12CaptureState::remaining_frames() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return remaining_frames_;
}

uint32_t D3D12CaptureState::current_frame_index() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return frame_index_;
}

std::string D3D12CaptureState::last_error() const {
  std::lock_guard<std::mutex> lock(mutex_);
  return last_error_;
}

void D3D12CaptureState::bind_pipeline_state(uint64_t command_list,
                                            uint32_t id) {
  std::lock_guard<std::mutex> lock(mutex_);
  command_lists_[command_list].pipeline_state = id;
}

void D3D12CaptureState::bind_graphics_root_signature(uint64_t command_list,
                                                     uint32_t id) {
  std::lock_guard<std::mutex> lock(mutex_);
  command_lists_[command_list].graphics_root_signature = id;
}

void D3D12CaptureState::bind_compute_root_signature(uint64_t command_list,
                                                    uint32_t id) {
  std::lock_guard<std::mutex> lock(mutex_);
  command_lists_[command_list].compute_root_signature = id;
}

void D3D12CaptureState::bind_render_targets(
    uint64_t command_list, const std::vector<uint32_t>& rtvs, uint32_t dsv_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  CommandListState& state = command_lists_[command_list];
  state.render_targets = rtvs;
  state.depth_stencil = dsv_id;
}

void D3D12CaptureState::bind_descriptor_heaps(
    uint64_t command_list, const std::vector<uint32_t>& heap_ids) {
  std::lock_guard<std::mutex> lock(mutex_);
  command_lists_[command_list].descriptor_heaps = heap_ids;
}

void D3D12CaptureState::bind_primitive_topology(uint64_t command_list,
                                                uint32_t topology_code) {
  std::lock_guard<std::mutex> lock(mutex_);
  command_lists_[command_list].topology = topology_code;
}

void D3D12CaptureState::reset_command_list_state(uint64_t command_list) {
  std::lock_guard<std::mutex> lock(mutex_);
  command_lists_.erase(command_list);
}

D3D12CaptureState::CommandListState
D3D12CaptureState::bindings_for_locked(uint64_t command_list) const {
  const auto it = command_lists_.find(command_list);
  if (it == command_lists_.end()) {
    return CommandListState{};
  }
  return it->second;
}

uint64_t D3D12CaptureState::start_event_locked(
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

void D3D12CaptureState::record_clear_rtv(uint64_t command_list, uint32_t rtv_id,
                                         const float color[4],
                                         uint32_t num_rects) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["command_list"] = resource_id_for_key_locked(command_list);
  details["rtv"] = rtv_id;
  nlohmann::json color_array = nlohmann::json::array();
  for (int i = 0; i < 4; ++i) {
    color_array.push_back(color != nullptr ? color[i] : 0.0f);
  }
  details["color"] = std::move(color_array);
  details["num_rects"] = num_rects;
  (void)start_event_locked("clear", "ClearRenderTargetView",
                           std::move(details));
}

void D3D12CaptureState::record_clear_dsv(uint64_t command_list,
                                         uint32_t dsv_id, uint32_t flags,
                                         float depth, uint8_t stencil) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["command_list"] = resource_id_for_key_locked(command_list);
  details["dsv"] = dsv_id;
  details["flags"] = flags;
  details["depth"] = depth;
  details["stencil"] = static_cast<uint32_t>(stencil);
  (void)start_event_locked("clear", "ClearDepthStencilView",
                           std::move(details));
}

nlohmann::json D3D12CaptureState::draw_details_locked(
    uint64_t command_list) const {
  const CommandListState state = bindings_for_locked(command_list);
  nlohmann::json details = nlohmann::json::object();
  details["command_list"] = resource_id_for_key_locked(command_list);
  details["pipeline_state"] = state.pipeline_state;
  details["root_signature"] = state.graphics_root_signature;
  nlohmann::json rtvs = nlohmann::json::array();
  for (uint32_t id : state.render_targets) {
    rtvs.push_back(id);
  }
  details["render_targets"] = std::move(rtvs);
  details["depth_stencil"] = state.depth_stencil;
  nlohmann::json heaps = nlohmann::json::array();
  for (uint32_t id : state.descriptor_heaps) {
    heaps.push_back(id);
  }
  details["descriptor_heaps"] = std::move(heaps);
  details["topology"] = d3d12_topology_name(state.topology);
  return details;
}

void D3D12CaptureState::record_draw(uint64_t command_list,
                                    const std::string& name,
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
  nlohmann::json details = draw_details_locked(command_list);
  details["vertex_count"] = vertex_count;
  details["index_count"] = index_count;
  details["start_vertex"] = start_vertex;
  details["start_index"] = start_index;
  details["base_vertex"] = base_vertex;
  details["instance_count"] = instance_count;
  details["start_instance"] = start_instance;
  (void)start_event_locked("draw", name, std::move(details));
}

void D3D12CaptureState::record_dispatch(uint64_t command_list, uint32_t x,
                                        uint32_t y, uint32_t z) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  const CommandListState state = bindings_for_locked(command_list);
  nlohmann::json details = nlohmann::json::object();
  details["command_list"] = resource_id_for_key_locked(command_list);
  details["thread_group_count_x"] = x;
  details["thread_group_count_y"] = y;
  details["thread_group_count_z"] = z;
  details["pipeline_state"] = state.pipeline_state;
  details["root_signature"] = state.compute_root_signature;
  nlohmann::json heaps = nlohmann::json::array();
  for (uint32_t id : state.descriptor_heaps) {
    heaps.push_back(id);
  }
  details["descriptor_heaps"] = std::move(heaps);
  (void)start_event_locked("dispatch", "Dispatch", std::move(details));
}

void D3D12CaptureState::record_resource_barrier(
    uint64_t command_list, const std::vector<D3D12BarrierRecord>& barriers) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["command_list"] = resource_id_for_key_locked(command_list);
  details["barrier_count"] = static_cast<uint32_t>(barriers.size());
  nlohmann::json array = nlohmann::json::array();
  for (const D3D12BarrierRecord& barrier : barriers) {
    nlohmann::json entry = nlohmann::json::object();
    entry["type"] = barrier.type;
    entry["flags"] = barrier.flags;
    entry["resource"] = barrier.resource_id;
    entry["subresource"] = barrier.subresource;
    entry["state_before"] = barrier.state_before;
    entry["state_after"] = barrier.state_after;
    array.push_back(std::move(entry));
  }
  details["barriers"] = std::move(array);
  (void)start_event_locked("barrier", "ResourceBarrier", std::move(details));
}

void D3D12CaptureState::record_execute_command_lists(
    uint64_t queue_key, const std::vector<uint32_t>& command_list_ids) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["queue"] = resource_id_for_key_locked(queue_key);
  details["command_list_count"] =
      static_cast<uint32_t>(command_list_ids.size());
  nlohmann::json lists = nlohmann::json::array();
  for (uint32_t id : command_list_ids) {
    lists.push_back(id);
  }
  details["command_lists"] = std::move(lists);
  (void)start_event_locked("execute_command_lists", "ExecuteCommandLists",
                           std::move(details));
}

void D3D12CaptureState::record_render_pass(uint64_t command_list,
                                           const std::string& name,
                                           uint32_t render_target_count) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!active_ || !writer_) {
    return;
  }
  nlohmann::json details = nlohmann::json::object();
  details["command_list"] = resource_id_for_key_locked(command_list);
  details["render_target_count"] = render_target_count;
  (void)start_event_locked("render_pass", name, std::move(details));
}

void D3D12CaptureState::record_present(uint32_t swapchain_id,
                                       uint32_t sync_interval, uint32_t flags,
                                       const std::string& name) {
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
      start_event_locked("present", name, std::move(details));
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
