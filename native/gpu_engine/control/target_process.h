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
  /* Desktop capture backend ("d3d11" or "d3d12"). Written into the target
   * environment as PERFCATTLE_GPU_API; defaults to "d3d11" for backward
   * compatibility. Unsupported values are rejected with an explicit error. */
  std::string api = "d3d11";
  /* When non-empty, the DLL is injected into the suspended target with
   * LoadLibraryW before the main thread is resumed. The target's hook worker
   * must send Ready on the control pipe before the main thread starts. An
   * empty path keeps the Task 4 behavior (no injection). */
  std::filesystem::path hook_dll;
};

inline constexpr uint32_t kDefaultTriggerTimeoutMs = 5000;

bool target_session_active(const TargetSession& session) noexcept;

/* Launches `exe` with `args` suspended, injects PERFCATTLE_GPU_PIPE and
 * PERFCATTLE_GPU_CAPTURE into its environment, creates a unique named pipe
 * (\\.\pipe\perfcattle_gpu_<controller_pid>_<counter>), and waits for the
 * target to connect and send Ready.
 *
 * If options.hook_dll is non-empty the DLL is injected (VirtualAllocEx +
 * WriteProcessMemory + CreateRemoteThread(LoadLibraryW)) while the main thread
 * is still suspended, and the main thread is only resumed after the injected
 * hook worker completes the Ready handshake. Otherwise the main thread is
 * resumed immediately, matching the Task 4 behavior without injection.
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
