#ifndef PERFCATTLE_GPU_GLES_GLES_CAPTURE_STATE_H
#define PERFCATTLE_GPU_GLES_GLES_CAPTURE_STATE_H

#include "capture_schema.h"
#include "capture_writer.h"

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <map>
#include <utility>
#include <thread>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

namespace perfcattle {

/* Thread-safe, GLES/EGL-independent recorder for a GLES capture session.
 *
 * The Android GLES layer (gles/egl_hook.cpp) is the only production caller,
 * but every method takes plain IDs/values so the state machine is unit
 * testable without EGL, GLES or an Android runtime.
 *
 * Semantics intentionally mirror VulkanCaptureState / D3D11CaptureState:
 *  - resources are registered by a caller-supplied 64-bit key (normally a
 *    tagged EGL/GL handle). Registration is idempotent per key and IDs are
 *    stable for the lifetime of the state. Resources registered before
 *    begin_capture() are flushed into the capture when it opens.
 *  - events are only recorded while a capture is armed/active.
 *  - a frame begins at the first recorded event and ends at Present; after the
 *    requested number of presents the writer is finalized with complete=true.
 *  - one capture per process; stop_capture() finalizes an active capture with
 *    complete=false and a warning. */
class GlesCaptureState {
 public:
  GlesCaptureState();
  ~GlesCaptureState();

  GlesCaptureState(const GlesCaptureState&) = delete;
  GlesCaptureState& operator=(const GlesCaptureState&) = delete;

  /* Capture output directory (debug.perfcattle.capture_dir). */
  void set_capture_directory(const std::filesystem::path& directory);
  std::filesystem::path capture_directory() const;

  /* Adapter metadata (filled from GL_VENDOR / GL_RENDERER / GL_VERSION). */
  void set_adapter(const AdapterInfo& adapter);

  /* Registers a resource under `key` (0 = anonymous, always allocates a new
   * ID). If `key` is already known the existing ID is returned and `record`
   * is ignored. Returns the stable non-zero resource ID. */
  uint32_t register_resource(uint64_t key, const ResourceRecord& record);
  /* Registers a resource or updates its metadata when the capture is not
   * currently writing (shader sources / linked program metadata arrive in
   * separate GL calls; program details need the final attached shader list). */
  uint32_t register_or_update_resource(uint64_t key,
                                       const ResourceRecord& record);
  uint32_t find_resource(uint64_t key) const;
  /* Removes a tracked resource and its key mapping. GL names can be reused
   * after deletion, so the next registration receives fresh metadata/identity. */
  void delete_resource(uint64_t key);

  /* Arms a capture for the next `frames` frames and opens the writer.
   * Rejects frames == 0, an already active capture, a second capture after a
   * previous capture in this process has completed or been stopped, and an
   * unset/invalid directory. When `require_frame_work_for_first_present` is
   * true (wait-trigger boundary start), a Present that arrives before any
   * non-Present frame event has been recorded is ignored: another in-process
   * context (e.g. a second EGL context) may present first, and its empty
   * Present must not complete the capture as a frame without work. */
  bool begin_capture(uint32_t frames,
                     bool require_frame_work_for_first_present = false);
  /* Finalizes an active capture with complete=false (with a warning) and
   * disarms. A capture with no completed Present gets a specific "no Present"
   * warning. Always clears tracked resource/bind state. */
  void stop_capture();
  /* Cancels this capture session (remote debug.perfcattle.cancel). An active
   * capture is finalized incomplete with the deterministic warning
   * "capture cancelled by user"; a capture that was never started is marked
   * finished so begin_capture() rejects any later start in this process. */
  void cancel_capture();

  bool capture_active() const;
  bool capture_complete() const;
  bool capture_finished() const;
  uint32_t remaining_frames() const;
  uint32_t current_frame_index() const;
  std::string last_error() const;

  /* Test seam: makes the next writer operation fail with `message` without
   * touching the output file. */
  void inject_writer_failure_for_testing(const std::string& message);

  /* GLES binding state. Updated regardless of whether a capture is active,
   * because applications bind state before/around the capture window. IDs are
   * stable resource IDs returned by register_resource(); 0 means "unbound".
   * Input bindings are context-local; element buffers follow the VAO. */
  struct Attribute {
    uint32_t buffer = 0, type = 0, components = 0, stride = 0, divisor = 0;
    uint64_t offset = 0;
    bool enabled = false, normalized = false, integer = false, constant = false;
  };
  struct VertexArray {
    uint32_t element = 0;
    std::map<uint32_t, Attribute> attributes;
  };
  void bind_vertex_array(uint32_t name);
  void delete_vertex_array(uint32_t name);
  enum class Field { Layout, Enabled, Divisor };
  void update_attribute(uint32_t slot, Attribute a, Field field);
  VertexArray vertex_array() const;
  uint32_t bound_buffer(uint32_t target) const;
  void set_buffer_length(uint32_t id, uint64_t length);
  bool read_snapshot(uint32_t id, uint64_t offset, size_t bytes, void* out) const;
  void set_draw_geometry(nlohmann::json geometry, uint32_t position);
  void bind_context(uint64_t context_id);
  void bind_program(uint32_t program_id);
  void bind_buffer(uint32_t target, uint32_t buffer_id);
  void bind_framebuffer(uint32_t target, uint32_t framebuffer_id);
  void set_viewport(int32_t x, int32_t y, int32_t width, int32_t height);
  void set_clear_color(float r, float g, float b, float a);
  void set_clear_depth(float depth);
  void set_clear_stencil(int32_t stencil);

  /* GLES render state captured on each draw/clear event. Kept as plain GL
   * enum values so this class stays independent from GLES headers. */
  void set_capability(uint32_t capability, bool enabled);
  void set_blend_func(uint32_t src_rgb, uint32_t dst_rgb,
                      uint32_t src_alpha, uint32_t dst_alpha);
  void set_blend_equation(uint32_t mode_rgb, uint32_t mode_alpha);
  void set_depth_mask(bool enabled);
  void set_depth_func(uint32_t func);
  void set_cull_face(uint32_t mode);
  void set_front_face(uint32_t mode);
  void set_color_mask(bool red, bool green, bool blue, bool alpha);
  void set_stencil_func(uint32_t face, uint32_t func, int32_t ref,
                        uint32_t mask);
  void set_stencil_op(uint32_t face, uint32_t fail, uint32_t zfail,
                      uint32_t zpass);
  void set_stencil_mask(uint32_t face, uint32_t mask);
  void set_scissor(int32_t x, int32_t y, int32_t width, int32_t height);
  void set_polygon_offset(float factor, float units);

  /* Snapshot of the currently bound GL_DRAW_INDIRECT_BUFFER contents, capped
   * to a bounded size, used to decode glDraw*Indirect arguments. */
  void record_buffer_data(uint32_t target, const void* data, size_t size,
                          uint64_t offset, bool replace);
  void copy_buffer_data(uint32_t read_target, uint32_t write_target,
                        uint64_t read_offset, uint64_t write_offset,
                        size_t size);
  bool has_indirect_buffer_snapshot() const;

  /* Event recording (no-ops unless a capture is active). The draw recorders
   * return the recorded event index (or -1 when nothing was recorded) so the
   * layer can attach per-draw GPU timing results later. */
  void record_clear(uint32_t mask);
  int32_t record_draw_arrays(const char* name, uint32_t mode, int32_t first,
                             int32_t count, int32_t instance_count,
                             bool instanced);
  int32_t record_draw_elements(const char* name, uint32_t mode, int32_t count,
                               uint32_t type, uint64_t indices,
                               int32_t instance_count, bool instanced,
                               int32_t base_vertex = 0);
  int32_t record_draw_arrays_indirect(const char* name, uint32_t mode,
                                      uint64_t offset);
  int32_t record_draw_elements_indirect(const char* name, uint32_t mode,
                                        uint32_t type, uint64_t offset);
  void record_present(const char* name, uint32_t surface_id,
                      uint32_t damage_rect_count);
  /* Writes one "gpu_timings" event holding per-draw GPU execution times
   * collected via GL_EXT_disjoint_timer_query. ``results`` maps draw event
   * indices to their GPU time in nanoseconds; ``frame_gpu_time_ns`` is the
   * sum over the frame (0 = unknown). No-op unless a capture is active. */
  void record_timings(uint32_t frame_index, uint64_t frame_gpu_time_ns,
                      const std::vector<std::pair<uint32_t, uint64_t>>& results);

  /* True when an active capture would record the next Present: a writer is
   * open and, after a boundary start, at least one non-Present frame event has
   * been recorded since capture began. */
  bool present_recordable() const;
  /* True when an active capture will be completed by the next swap and no
   * thumbnail has been stored yet. */
  bool thumbnail_due() const;
  /* Stores the backbuffer thumbnail (top-down RGBA8) for the frame that the
   * next swap will complete. Only the first call per capture records one;
   * thumbnail failures are warnings and never fail the capture. */
  bool record_thumbnail_rgba(uint32_t width, uint32_t height,
                             const std::vector<uint8_t>& rgba);
  /* Marks the thumbnail as unavailable for this capture and records a warning
   * (without failing the capture). Only the first call is recorded. */
  void note_thumbnail_unavailable(const std::string& reason);

 private:
  void reset_bindings_locked();
  void reset_render_state_locked();
  nlohmann::json render_state_json_locked() const;
  /* Writes one event; returns its timestamp and (via the out-param) the
   * assigned event index. */
  uint64_t start_event_locked(const std::string& kind, const std::string& name,
                              nlohmann::json details,
                              uint32_t* event_index_out = nullptr);
  void set_error_locked(const std::string& message);
  void set_write_failure_locked(const std::string& message);
  bool take_injected_failure_locked(std::string& message);
  bool present_recordable_locked() const;
  void clear_capture_state_locked();
  void finish_incomplete_locked(const std::string& warning);
  nlohmann::json binding_details_locked() const;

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
  bool require_frame_work_for_first_present_ = false;
  uint64_t frame_begin_ns_ = 0;
  uint32_t event_index_ = 0;
  uint64_t last_timestamp_ns_ = 0;
  bool any_present_ = false;
  bool write_failed_ = false;
  bool thumbnail_recorded_ = false;
  std::string injected_write_failure_;

  uint64_t context_id_ = 0;
  uint32_t program_id_ = 0;
  struct Inputs {
    uint32_t vao = 0, position = 0;
    std::map<uint32_t, VertexArray> arrays;
    std::map<uint32_t, uint32_t> buffers;
    nlohmann::json geometry;
  };
  mutable std::map<std::thread::id, uint64_t> current_;
  mutable std::map<uint64_t, Inputs> inputs_;
  Inputs& inputs() const { return inputs_[current_[std::this_thread::get_id()]]; }
  void flush_buffers_locked();
  uint32_t read_framebuffer_ = 0;
  uint32_t draw_framebuffer_ = 0;
  size_t snapshot_bytes_ = 0;
  int32_t viewport_x_ = 0;
  int32_t viewport_y_ = 0;
  int32_t viewport_width_ = 0;
  int32_t viewport_height_ = 0;
  float clear_color_[4] = {0.0f, 0.0f, 0.0f, 0.0f};
  float clear_depth_ = 1.0f;
  int32_t clear_stencil_ = 0;

  bool blend_enabled_ = false;
  uint32_t blend_src_rgb_ = 1u;
  uint32_t blend_dst_rgb_ = 0u;
  uint32_t blend_src_alpha_ = 1u;
  uint32_t blend_dst_alpha_ = 0u;
  uint32_t blend_equation_rgb_ = 0x8006u;
  uint32_t blend_equation_alpha_ = 0x8006u;
  bool depth_test_ = false;
  bool depth_mask_ = true;
  uint32_t depth_func_ = 0x0201u;
  bool cull_face_enabled_ = false;
  uint32_t cull_face_mode_ = 0x0405u;
  uint32_t front_face_ = 0x0901u;
  bool color_mask_[4] = {true, true, true, true};
  bool stencil_test_ = false;
  uint32_t stencil_func_front_ = 0x0207u;
  uint32_t stencil_func_back_ = 0x0207u;
  int32_t stencil_ref_front_ = 0;
  int32_t stencil_ref_back_ = 0;
  uint32_t stencil_value_mask_front_ = 0xFFFFFFFFu;
  uint32_t stencil_value_mask_back_ = 0xFFFFFFFFu;
  uint32_t stencil_fail_front_ = 0x1E00u;
  uint32_t stencil_zfail_front_ = 0x1E00u;
  uint32_t stencil_zpass_front_ = 0x1E00u;
  uint32_t stencil_fail_back_ = 0x1E00u;
  uint32_t stencil_zfail_back_ = 0x1E00u;
  uint32_t stencil_zpass_back_ = 0x1E00u;
  uint32_t stencil_write_mask_front_ = 0xFFFFFFFFu;
  uint32_t stencil_write_mask_back_ = 0xFFFFFFFFu;
  bool scissor_test_ = false;
  int32_t scissor_box_[4] = {0, 0, 0, 0};
  bool polygon_offset_fill_ = false;
  float polygon_offset_factor_ = 0.0f;
  float polygon_offset_units_ = 0.0f;
  bool dither_ = true;
  bool sample_alpha_to_coverage_ = false;
  bool sample_coverage_ = false;
  bool rasterizer_discard_ = false;

  std::unordered_map<uint32_t, std::vector<uint8_t>> indirect_buffers_;

  std::string last_error_;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_GLES_GLES_CAPTURE_STATE_H
