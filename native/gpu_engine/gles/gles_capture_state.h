#ifndef PERFCATTLE_GPU_GLES_GLES_CAPTURE_STATE_H
#define PERFCATTLE_GPU_GLES_GLES_CAPTURE_STATE_H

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
  uint32_t find_resource(uint64_t key) const;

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
   * Limitation: this is a single global binding state per process (mirroring
   * the layer's single set of per-function next pointers). Binding a different
   * context resets it, so alternating or concurrent contexts can lose
   * bindings for calls made on the other context. */
  void bind_context(uint64_t context_id);
  void bind_program(uint32_t program_id);
  void bind_buffer(uint32_t target, uint32_t buffer_id);
  void bind_framebuffer(uint32_t target, uint32_t framebuffer_id);
  void set_viewport(int32_t x, int32_t y, int32_t width, int32_t height);
  void set_clear_color(float r, float g, float b, float a);
  void set_clear_depth(float depth);
  void set_clear_stencil(int32_t stencil);

  /* Event recording (no-ops unless a capture is active). */
  void record_clear(uint32_t mask);
  void record_draw_arrays(const char* name, uint32_t mode, int32_t first,
                          int32_t count, int32_t instance_count,
                          bool instanced);
  void record_draw_elements(const char* name, uint32_t mode, int32_t count,
                            uint32_t type, uint64_t indices,
                            int32_t instance_count, bool instanced);
  void record_present(const char* name, uint32_t surface_id,
                      uint32_t damage_rect_count);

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
  uint64_t start_event_locked(const std::string& kind, const std::string& name,
                              nlohmann::json details);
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
  uint32_t array_buffer_ = 0;
  uint32_t element_array_buffer_ = 0;
  std::map<uint32_t, uint32_t> bound_buffers_;
  uint32_t read_framebuffer_ = 0;
  uint32_t draw_framebuffer_ = 0;
  int32_t viewport_x_ = 0;
  int32_t viewport_y_ = 0;
  int32_t viewport_width_ = 0;
  int32_t viewport_height_ = 0;
  float clear_color_[4] = {0.0f, 0.0f, 0.0f, 0.0f};
  float clear_depth_ = 1.0f;
  int32_t clear_stencil_ = 0;

  std::string last_error_;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_GLES_GLES_CAPTURE_STATE_H
