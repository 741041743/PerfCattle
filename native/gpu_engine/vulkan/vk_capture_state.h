#ifndef PERFCATTLE_GPU_VULKAN_VK_CAPTURE_STATE_H
#define PERFCATTLE_GPU_VULKAN_VK_CAPTURE_STATE_H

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

/* Thread-safe, Vulkan-independent recorder for a Vulkan capture session.
 *
 * The Android Vulkan layer (vk_layer.cpp) is the only production caller, but
 * every method takes plain IDs/values so the state machine is unit-testable
 * without a Vulkan instance, device or Android runtime.
 *
 * Semantics intentionally mirror D3D11CaptureState:
 *  - resources are registered by a caller-supplied 64-bit key (normally the
 *    Vulkan handle value). Registration is idempotent per key and IDs are
 *    stable for the lifetime of the state. Resources registered before
 *    begin_capture() are flushed into the capture when it opens.
 *  - events are only recorded while a capture is armed/active.
 *  - a frame begins at the first recorded event and ends at Present; after the
 *    requested number of presents the writer is finalized with complete=true.
 *  - one capture per process; stop_capture() finalizes an active capture with
 *    complete=false and a warning. */
class VulkanCaptureState {
 public:
  VulkanCaptureState();
  ~VulkanCaptureState();

  VulkanCaptureState(const VulkanCaptureState&) = delete;
  VulkanCaptureState& operator=(const VulkanCaptureState&) = delete;

  /* Capture output directory (debug.perfcattle.capture_dir). */
  void set_capture_directory(const std::filesystem::path& directory);
  std::filesystem::path capture_directory() const;

  /* Adapter metadata (filled from VkPhysicalDeviceProperties). */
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
   * context (e.g. HWUI) may present first, and its empty Present must not
   * complete the capture as a frame without work. */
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

  /* Command-buffer binding state. Updated regardless of whether a capture is
   * active, because applications record commands before/around the capture
   * window. */
  void bind_pipeline(uint64_t command_buffer, uint32_t pipeline_id);
  void bind_render_pass(uint64_t command_buffer, uint32_t render_pass_id,
                        uint32_t framebuffer_id, uint32_t width,
                        uint32_t height);
  void clear_command_buffer(uint64_t command_buffer);

  /* Event recording (no-ops unless a capture is active). */
  void record_acquire_next_image(uint32_t swapchain_id, uint32_t image_index);
  void record_render_pass_begin(uint64_t command_buffer,
                                uint32_t render_pass_id,
                                uint32_t framebuffer_id, uint32_t width,
                                uint32_t height);
  void record_render_pass_end(uint64_t command_buffer,
                              uint32_t render_pass_id);
  void record_draw(uint64_t command_buffer, uint32_t vertex_count,
                   uint32_t instance_count, uint32_t first_vertex,
                   uint32_t first_instance);
  void record_draw_indexed(uint64_t command_buffer, uint32_t index_count,
                           uint32_t instance_count, uint32_t first_index,
                           int32_t vertex_offset,
                           uint32_t first_instance);
  void record_dispatch(uint64_t command_buffer, uint32_t x, uint32_t y,
                       uint32_t z);
  void record_queue_submit(uint64_t queue_key, uint32_t submit_count);
  void record_present(uint32_t swapchain_id, uint32_t image_index);

 private:
  struct RenderPassBinding {
    uint32_t render_pass_id = 0;
    uint32_t framebuffer_id = 0;
    uint32_t width = 0;
    uint32_t height = 0;
  };

  uint64_t start_event_locked(const std::string& kind, const std::string& name,
                              nlohmann::json details);
  void set_error_locked(const std::string& message);
  void set_write_failure_locked(const std::string& message);
  bool take_injected_failure_locked(std::string& message);
  void clear_capture_state_locked();
  void finish_incomplete_locked(const std::string& warning);
  nlohmann::json pipeline_details_locked(uint64_t command_buffer) const;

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
  std::string injected_write_failure_;

  std::unordered_map<uint64_t, uint32_t> cb_pipeline_;
  std::unordered_map<uint64_t, RenderPassBinding> cb_render_pass_;
  uint32_t current_swapchain_ = 0;
  uint32_t current_swapchain_image_ = 0;
  bool have_swapchain_image_ = false;

  std::string last_error_;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_VULKAN_VK_CAPTURE_STATE_H
