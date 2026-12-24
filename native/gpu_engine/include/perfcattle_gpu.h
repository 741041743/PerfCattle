#ifndef PERFCATTLE_GPU_H
#define PERFCATTLE_GPU_H

#include <stdint.h>

/* Stable C ABI for the PerfCattle native GPU capture/replay engine. */

#if defined(_WIN32) || defined(__CYGWIN__)
#  if defined(PC_GPU_BUILDING)
#    define PC_EXPORT __declspec(dllexport)
#  else
#    define PC_EXPORT __declspec(dllimport)
#  endif
#elif defined(__GNUC__) || defined(__clang__)
#  define PC_EXPORT __attribute__((visibility("default")))
#else
#  define PC_EXPORT
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* ABI and schema versions are part of the binary interface contract. */
#define PC_GPU_ABI_VERSION 1u
#define PC_GPU_SCHEMA_VERSION 1u

typedef enum PcGpuResult {
  PC_OK = 0,
  PC_ERR_INVALID_ARGUMENT = 1,
  PC_ERR_NOT_FOUND = 2,
  PC_ERR_NOT_IMPLEMENTED = 3,
  PC_ERR_IO = 4,
  PC_ERR_UNAVAILABLE = 5,
  PC_ERR_INTERNAL = 6
} PcGpuResult;

PC_EXPORT uint32_t pc_gpu_engine_version(void);

/* Returns the calling thread's last error message as a null-terminated string
 * (never NULL; an empty string means no error is set).
 *
 * Ownership and lifetime: the returned buffer is owned by the library and
 * must not be freed or modified by the caller. The pointer remains valid only
 * until the next PerfCattle GPU API call on the same thread, which may replace
 * or clear the message.
 *
 * Thread affinity: error state is thread-local. Each thread observes only
 * errors produced by its own API calls. */
PC_EXPORT const char* pc_gpu_last_error(void);
PC_EXPORT int pc_gpu_probe_d3d11(void);
PC_EXPORT int pc_gpu_probe_d3d12(void);
PC_EXPORT int pc_gpu_start_capture(const char* target_exe, const char* target_args,
                                   const char* output_path, const char* options_json,
                                   uint32_t* session_id);
PC_EXPORT int pc_gpu_trigger_capture(uint32_t session_id, uint32_t frame_count);
PC_EXPORT int pc_gpu_stop_capture(uint32_t session_id);
PC_EXPORT int pc_gpu_replay_to_json(const char* capture_path, const char* json_path,
                                    const char* options_json);
PC_EXPORT int pc_gpu_shutdown(void);

#ifdef __cplusplus
}
#endif

#endif /* PERFCATTLE_GPU_H */
