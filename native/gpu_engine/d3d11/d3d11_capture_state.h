#ifndef PERFCATTLE_GPU_D3D11_D3D11_CAPTURE_STATE_H
#define PERFCATTLE_GPU_D3D11_D3D11_CAPTURE_STATE_H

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

/* A vertex-buffer binding tracked by the context hooks. */
struct D3D11VertexBufferBinding {
  uint32_t slot = 0;
  uint32_t id = 0;
  uint32_t stride = 0;
  uint32_t offset = 0;
};

/* Thread-safe, GPU-independent recorder for a D3D11 capture session.
 *
 * The D3D11 hook DLL is the only production caller, but every record method
 * takes plain IDs/values so the state machine is unit-testable without
 * creating a D3D11 device. Locking covers both the render thread (device and
 * context hooks) and the control-pipe thread (Trigger/Stop).
 *
 * Resources are registered by a caller-supplied 64-bit key (normally the COM
 * object pointer). Registration is idempotent per key and IDs are stable for
 * the lifetime of the state. Resources registered before a trigger are
 * flushed into the capture when it opens, so objects created during startup
 * appear in the capture even though the capture is armed later.
 *
 * Events are only recorded while a capture is armed/active. A frame starts at
 * the first recorded event after the trigger and ends at Present; the writer
 * is finalized with complete=true once the requested number of frames has
 * been captured. */
class D3D11CaptureState {
 public:
  D3D11CaptureState();
  ~D3D11CaptureState();

  D3D11CaptureState(const D3D11CaptureState&) = delete;
  D3D11CaptureState& operator=(const D3D11CaptureState&) = delete;

  /* Capture output directory (PERFCATTLE_GPU_CAPTURE). */
  void set_capture_directory(const std::filesystem::path& directory);
  std::filesystem::path capture_directory() const;

  /* Adapter metadata (filled from DXGI adapter when the device is created). */
  void set_adapter(const AdapterInfo& adapter);

  /* Registers a resource under `key` (0 = anonymous, always allocates a new
   * ID). If `key` is already known the existing ID is returned and `record`
   * is ignored. Returns the stable non-zero resource ID. */
  uint32_t register_resource(uint64_t key, const ResourceRecord& record);
  uint32_t find_resource(uint64_t key) const;

  /* Arms a capture for the next `frames` frames and opens the writer.
   * Rejects frames == 0, an already active capture, a second capture after a
   * previous capture in this process has completed or been stopped, and an
   * unset/invalid directory. */
  bool begin_capture(uint32_t frames);
  /* If a capture is active, finalizes it with complete=false (with a
   * warning) and disarms. A capture with no completed Present gets a specific
   * "no Present" warning. Always clears tracked resources/bind state, even
   * when no capture was active (teardown relies on this). */
  void stop_capture();

  /* Clears resource IDs, metadata and tracked bound state. Internal to
   * capture end/stop: stop_capture() clears state even when no capture was
   * active, so teardown needs only a single call. During a long capture
   * pointer reuse is still a limitation because keys are raw object
   * addresses. */
  bool capture_active() const;
  /* True when the most recent capture finished all requested frames. */
  bool capture_complete() const;
  /* True once any capture has completed (complete or incomplete) or been
   * stopped. The recorder clears its resource/bind maps at capture end, so
   * only one capture is supported per target process in this slice;
   * begin_capture() rejects subsequent attempts once this is true. */
  bool capture_finished() const;
  uint32_t remaining_frames() const;
  uint32_t current_frame_index() const;
  /* Returns the last error message (copy, safe across threads). */
  std::string last_error() const;

  /* Test seam: makes the next writer operation fail with `message` without
   * touching the output file. Used to exercise sticky write-failure
   * handling. */
  void inject_writer_failure_for_testing(const std::string& message);

  /* Pipeline state tracking. Bound state is updated regardless of whether a
   * capture is currently active, because applications bind state before the
   * controller triggers the capture. */
  void bind_render_targets(const std::vector<uint32_t>& rtvs, uint32_t dsv_id);
  void bind_input_layout(uint32_t id);
  void bind_vertex_buffers(uint32_t start_slot,
                           const std::vector<D3D11VertexBufferBinding>& bindings);
  void bind_index_buffer(uint32_t id, uint32_t format_code, uint32_t offset);
  void bind_vertex_shader(uint32_t id);
  void bind_pixel_shader(uint32_t id);
  void bind_compute_shader(uint32_t id);
  void bind_primitive_topology(uint32_t topology_code);
  void bind_ps_shader_resources(uint32_t start_slot,
                                const std::vector<uint32_t>& ids);
  void bind_cs_shader_resources(uint32_t start_slot,
                                const std::vector<uint32_t>& ids);

  /* Event recording (no-ops unless a capture is active). */
  void record_clear_rtv(uint32_t rtv_id, const float color[4]);
  void record_clear_dsv(uint32_t dsv_id, uint32_t flags, float depth,
                        uint8_t stencil);
  void record_draw(const std::string& name, uint32_t vertex_count,
                   uint32_t index_count, uint32_t start_vertex,
                   uint32_t start_index, int32_t base_vertex,
                   uint32_t instance_count, uint32_t start_instance = 0);
  void record_dispatch(const std::string& name, uint32_t x, uint32_t y,
                       uint32_t z);
  void record_present(uint32_t swapchain_id, uint32_t sync_interval,
                      uint32_t flags);

  /* True when an active capture will be completed by the next Present (the
   * last requested frame) and no thumbnail has been stored yet. */
  bool thumbnail_due() const;
  /* Stores the backbuffer thumbnail (top-down RGBA8) for the frame that the
   * next Present will complete. Only the first call per capture records one;
   * thumbnail failures are warnings and never fail the capture. */
  bool record_thumbnail_rgba(uint32_t width, uint32_t height,
                             const std::vector<uint8_t>& rgba);
  /* Marks the thumbnail as unavailable for this capture and records a warning
   * (without failing the capture). Only the first call is recorded. */
  void note_thumbnail_unavailable(const std::string& reason);

 private:
  uint64_t start_event_locked(const std::string& kind, const std::string& name,
                              nlohmann::json details);
  void set_error_locked(const std::string& message);
  void set_write_failure_locked(const std::string& message);
  bool take_injected_failure_locked(std::string& message);
  void clear_capture_state_locked();
  nlohmann::json draw_details_locked() const;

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
  bool thumbnail_recorded_ = false;
  std::string injected_write_failure_;

  std::vector<uint32_t> render_targets_;
  uint32_t depth_stencil_ = 0;
  uint32_t input_layout_ = 0;
  std::map<uint32_t, D3D11VertexBufferBinding> vertex_buffers_;
  uint32_t index_buffer_ = 0;
  uint32_t index_format_ = 0;
  uint32_t index_offset_ = 0;
  uint32_t vertex_shader_ = 0;
  uint32_t pixel_shader_ = 0;
  uint32_t compute_shader_ = 0;
  uint32_t topology_ = 0;
  std::map<uint32_t, uint32_t> ps_shader_resources_;
  std::map<uint32_t, uint32_t> cs_shader_resources_;

  std::string last_error_;
};

const char* d3d11_topology_name(uint32_t topology_code) noexcept;
const char* d3d11_index_format_name(uint32_t format_code) noexcept;

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_D3D11_D3D11_CAPTURE_STATE_H
