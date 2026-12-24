#ifndef PERFCATTLE_GPU_CONTROL_TARGET_PROCESS_H
#define PERFCATTLE_GPU_CONTROL_TARGET_PROCESS_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <cstdint>
#include <filesystem>
#include <string>

namespace perfcattle {

/* Live handle pair for a launched target process and its control pipe.
 * Handles are owned by the controller; stop_target()/close_target_session()
 * close them and null them out so repeated cleanup is safe. */
struct TargetSession {
  uint32_t id = 0;
  uint32_t pid = 0;
  HANDLE process = nullptr;
  HANDLE control_pipe = nullptr;
};

struct TargetLaunchOptions {
  uint32_t handshake_timeout_ms = 5000;
};

inline constexpr uint32_t kDefaultTriggerTimeoutMs = 5000;

bool target_session_active(const TargetSession& session) noexcept;

/* Launches `exe` with `args` suspended, injects PERFCATTLE_GPU_PIPE and
 * PERFCATTLE_GPU_CAPTURE into its environment, resumes it, creates a unique
 * named pipe (\\.\pipe\perfcattle_gpu_<controller_pid>_<counter>) and waits for
 * the target to connect and send Ready. No DLL injection is performed here.
 *
 * On any failure the process is terminated, all handles are closed, `*out`
 * is reset, and the last-error slot has a descriptive message. Returns one of
 * the PcGpuResult codes. */
int launch_d3d11_target(const std::wstring& exe, const std::wstring& args,
                        const std::filesystem::path& capture_path,
                        TargetSession* out,
                        const TargetLaunchOptions& options = TargetLaunchOptions());

/* Alias matching the design-doc spelling. */
inline int launch_target_d3d11(const std::wstring& exe, const std::wstring& args,
                               const std::filesystem::path& capture_path,
                               TargetSession* out,
                               const TargetLaunchOptions& options = TargetLaunchOptions()) {
  return launch_d3d11_target(exe, args, capture_path, out, options);
}

/* Sends Trigger{frame_count} and waits for Ack. frame_count must be non-zero
 * and the session must be active. */
int trigger_target(TargetSession& session, uint32_t frames,
                   uint32_t timeout_ms = kDefaultTriggerTimeoutMs);

/* Sends Stop, waits briefly for Ack/pipe close, waits up to a short timeout
 * for the process to exit, then terminates it if needed. Closes and nulls all
 * handles. Safe to call on an already-stopped session (returns PC_OK). */
int stop_target(TargetSession& session);

/* Immediately terminates the process if alive and closes/null all handles
 * without attempting the Stop handshake. Idempotent. */
void close_target_session(TargetSession& session) noexcept;

/* RAII helper that stops a session on scope exit unless released. */
class TargetSessionGuard {
 public:
  explicit TargetSessionGuard(TargetSession& session) noexcept
      : session_(&session) {}
  ~TargetSessionGuard() {
    if (session_ != nullptr && target_session_active(*session_)) {
      stop_target(*session_);
    }
  }
  TargetSessionGuard(const TargetSessionGuard&) = delete;
  TargetSessionGuard& operator=(const TargetSessionGuard&) = delete;

  void release() noexcept { session_ = nullptr; }

 private:
  TargetSession* session_;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_CONTROL_TARGET_PROCESS_H
