#ifndef PERFCATTLE_GPU_D3D12_D3D12_CAPTURE_STATE_H
#define PERFCATTLE_GPU_D3D12_D3D12_CAPTURE_STATE_H

#include "capture_schema.h"
#include "capture_writer.h"

#include <cstdint>
#include <filesystem>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

namespace perfcattle {

/* One resource barrier recorded by the command-list hooks. */
struct D3D12BarrierRecord {
  uint32_t type = 0;
  uint32_t flags = 0;
  uint32_t resource_id = 0;
  uint32_t subresource = 0;
  uint32_t state_before = 0;
  uint32_t state_after = 0;
};

/* Thread-safe, GPU-independent recorder for a D3D12 capture session.
 *
 * The D3D12 hook DLL is the only production caller, but every record method
 * takes plain IDs/values (command-list keys, resource IDs, counts) so the
 * state machine is unit-testable without creating a D3D12 device. Locking
 * covers both render/list threads and the control-pipe thread (Trigger/Stop).
 *
 * Semantics intentionally mirror D3D11CaptureState:
 *  - resources are registered by a caller-supplied 64-bit key (normally the COM
 *    object pointer or descriptor handle) and flushed into the capture when
 *    begin_capture() opens the writer;
 *  - bindings are tracked per command-list key regardless of capture state,
 *    because applications bind state before the controller triggers;
 *  - events are only recorded while a capture is armed/active;
 *  - a frame starts at the first recorded event after the trigger and ends at
 *    Present; the writer is finalized complete=true once the requested number
 *    of presents has been captured;
 *  - one capture per process; stop_capture() finalizes an active capture with
 *    complete=false and a warning, and always clears tracked state. */
class D3D12CaptureState {
 public:
  D3D12CaptureState();
  ~D3D12CaptureState();

  D3D12CaptureState(const D3D12CaptureState&) = delete;
  D3D12CaptureState& operator=(const D3D12CaptureState&) = delete;

  void set_capture_directory(const std::filesystem::path& directory);
  std::filesystem::path capture_directory() const;

  void set_adapter(const AdapterInfo& adapter);

  uint32_t register_resource(uint64_t key, const ResourceRecord& record);
  uint32_t find_resource(uint64_t key) const;

  bool begin_capture(uint32_t frames);
  void stop_capture();

  bool capture_active() const;
  bool capture_complete() const;
  bool capture_finished() const;
  uint32_t remaining_frames() const;
  uint32_t current_frame_index() const;
  std::string last_error() const;

  /* Test seam: makes the next writer operation fail with `message`. */
  void inject_writer_failure_for_testing(const std::string& message);

  /* Command-list binding state. Updated regardless of whether a capture is
   * active. `command_list` is a caller-supplied key (normally the command list
   * COM pointer; 0 is a valid "default list" key for tests). */
  void bind_pipeline_state(uint64_t command_list, uint32_t id);
  void bind_graphics_root_signature(uint64_t command_list, uint32_t id);
  void bind_compute_root_signature(uint64_t command_list, uint32_t id);
  void bind_render_targets(uint64_t command_list,
                           const std::vector<uint32_t>& rtvs, uint32_t dsv_id);
  void bind_descriptor_heaps(uint64_t command_list,
                             const std::vector<uint32_t>& heap_ids);
  void bind_primitive_topology(uint64_t command_list, uint32_t topology_code);
  void reset_command_list_state(uint64_t command_list);

  /* Event recording (no-ops unless a capture is active). */
  void record_clear_rtv(uint64_t command_list, uint32_t rtv_id,
                        const float color[4], uint32_t num_rects = 0);
  void record_clear_dsv(uint64_t command_list, uint32_t dsv_id, uint32_t flags,
                        float depth, uint8_t stencil);
  void record_draw(uint64_t command_list, const std::string& name,
                   uint32_t vertex_count, uint32_t index_count,
                   uint32_t start_vertex, uint32_t start_index,
                   int32_t base_vertex, uint32_t instance_count,
                   uint32_t start_instance = 0);
  void record_dispatch(uint64_t command_list, uint32_t x, uint32_t y,
                       uint32_t z);
  void record_resource_barrier(
      uint64_t command_list, const std::vector<D3D12BarrierRecord>& barriers);
  void record_execute_command_lists(
      uint64_t queue_key, const std::vector<uint32_t>& command_list_ids);
  void record_render_pass(uint64_t command_list, const std::string& name,
                          uint32_t render_target_count);
  void record_present(uint32_t swapchain_id, uint32_t sync_interval,
                      uint32_t flags, const std::string& name = "Present");

  /* True once the most recent capture wrote a complete frame set. */
  bool frame_complete() const;

 private:
  struct CommandListState {
    uint32_t pipeline_state = 0;
    uint32_t graphics_root_signature = 0;
    uint32_t compute_root_signature = 0;
    std::vector<uint32_t> render_targets;
    uint32_t depth_stencil = 0;
    std::vector<uint32_t> descriptor_heaps;
    uint32_t topology = 0;
  };

  uint64_t start_event_locked(const std::string& kind, const std::string& name,
                              nlohmann::json details);
  uint32_t resource_id_for_key_locked(uint64_t key) const;
  CommandListState bindings_for_locked(uint64_t command_list) const;
  void set_error_locked(const std::string& message);
  void set_write_failure_locked(const std::string& message);
  bool take_injected_failure_locked(std::string& message);
  void clear_capture_state_locked();
  nlohmann::json draw_details_locked(uint64_t command_list) const;

  mutable std::mutex mutex_;

  std::filesystem::path directory_;
  AdapterInfo adapter_;
  bool have_adapter_ = false;

  std::unordered_map<uint64_t, uint32_t> key_to_id_;
  std::map<uint32_t, ResourceRecord> resources_;
  uint32_t next_resource_id_ = 1;

  std::unique_ptr<CaptureWriter> writer_;
  bool active_ = false;
  bool finished_complete_ = false;
  bool capture_finished_ = false;
  uint32_t remaining_frames_ = 0;
  uint32_t frame_index_ = 0;
  bool frame_started_ = false;
  uint64_t frame_begin_ns_ = 0;
  uint32_t event_index_ = 0;
  uint64_t last_timestamp_ns_ = 0;
  bool any_present_ = false;
  bool write_failed_ = false;
  std::string injected_write_failure_;

  std::map<uint64_t, CommandListState> command_lists_;

  std::string last_error_;
};

const char* d3d12_topology_name(uint32_t topology_code) noexcept;

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D12_D3D12_CAPTURE_STATE_H
