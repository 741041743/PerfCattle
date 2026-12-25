/* PerfCattle Android GLES/EGL capture layer (observation only).
 *
 * Layer library: libGLESLayer_perfcattle_capture.so
 *
 * Loaded by the platform libEGL through the Android GLES layer ABI
 * (frameworks/native/opengl/libs/EGL/egl_layers.h):
 *
 *   typedef void* (*PFNEGLGETNEXTLAYERPROCADDRESSPROC)(void* layer_id,
 *                                                      const char* name);
 *   typedef EGLFuncPointer (*layer_init_func)(
 *       const void* layer_id,
 *       PFNEGLGETNEXTLAYERPROCADDRESSPROC get_next_layer_proc_address);
 *   typedef EGLFuncPointer (*layer_setup_func)(const char* name,
 *                                              EGLFuncPointer next);
 *
 * The loader discovers the library via the global settings
 * `enable_gpu_debug_layers=1`, `gpu_debug_app=<target package>`,
 * `gpu_debug_layer_app=<layer APK package>` and the colon-separated library
 * file list `gpu_debug_layers_gles=libGLESLayer_perfcattle_capture.so` (or the
 * fallback system property `debug.gles.layers`). It then calls
 * AndroidGLESLayer_Initialize once per connection and
 * AndroidGLESLayer_GetProcAddress(name, next) for every entry point in the
 * platform/EGL/GLES dispatch tables; `next` is the next layer or driver entry
 * point and is returned unchanged for functions we do not intercept.
 *
 * Control properties (capture_dir/frames/wait_trigger read once, lazily, on
 * first EGL call; trigger/cancel polled periodically with a short throttle and
 * always at Present boundaries):
 *   debug.perfcattle.capture_dir  capture output directory (empty = disabled)
 *   debug.perfcattle.frames       number of presents to capture (default 1)
 *   debug.perfcattle.wait_trigger truthy = wait for trigger before capturing
 *   debug.perfcattle.trigger      truthy = start capture at next Present
 *                                 boundary (wait_trigger mode only)
 *   debug.perfcattle.cancel       truthy = cancel active capture (incomplete
 *                                 with warning "capture cancelled by user") or
 *                                 abort waiting; no capture starts afterwards
 *
 * Wait-mode semantics: before the trigger no events are recorded, but
 * resources/bind state are tracked and flushed when the capture opens. When a
 * trigger is observed the layer marks start_pending and begins recording only
 * after the NEXT successful Present boundary, skipping that Present so the
 * captured frames are complete. Cancel while waiting writes no capture files.
 *
 * When capture_dir is empty/absent every AndroidGLESLayer_GetProcAddress call
 * returns `next` directly, so the layer adds no per-call overhead and does
 * not alter the target in any way.
 *
 * Failure policy: capture is strictly best-effort. Every wrapper forwards the
 * call unchanged and swallows capture/writer errors (logging to logcat tag
 * PerfCattleGlesLayer) so the target application keeps running.
 */

#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES2/gl2.h>
#include <GLES3/gl3.h>

#include <android/log.h>
#include <sys/system_properties.h>

#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <limits>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

#include "capture_schema.h"
#include "gles_capture_state.h"

namespace {

constexpr const char* kLogTag = "PerfCattleGlesLayer";

void log_info(const char* message) noexcept {
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "%s",
                      message == nullptr ? "" : message);
}

void log_info(const std::string& message) noexcept {
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "%s", message.c_str());
}

void log_error(const char* message) noexcept {
  __android_log_print(ANDROID_LOG_ERROR, kLogTag, "%s",
                      message == nullptr ? "" : message);
}

void log_error(const std::string& message) noexcept {
  __android_log_print(ANDROID_LOG_ERROR, kLogTag, "%s", message.c_str());
}

/* ---------------------------------------------------------- function types */

typedef const GLubyte* (*PFN_glGetString)(GLenum);
typedef void (*PFN_glClear)(GLbitfield);
typedef void (*PFN_glClearColor)(GLfloat, GLfloat, GLfloat, GLfloat);
typedef void (*PFN_glClearDepthf)(GLfloat);
typedef void (*PFN_glClearStencil)(GLint);
typedef void (*PFN_glViewport)(GLint, GLint, GLsizei, GLsizei);
typedef void (*PFN_glUseProgram)(GLuint);
typedef void (*PFN_glBindBuffer)(GLenum, GLuint);
typedef void (*PFN_glBindFramebuffer)(GLenum, GLuint);
typedef void (*PFN_glDrawArrays)(GLenum, GLint, GLsizei);
typedef void (*PFN_glDrawElements)(GLenum, GLsizei, GLenum, const void*);
typedef void (*PFN_glDrawArraysInstanced)(GLenum, GLint, GLsizei, GLsizei);
typedef void (*PFN_glDrawElementsInstanced)(GLenum, GLsizei, GLenum,
                                            const void*, GLsizei);
typedef EGLBoolean (*PFN_eglQuerySurface)(EGLDisplay, EGLSurface, EGLint,
                                          EGLint*);
typedef EGLContext (*PFN_eglGetCurrentContext)(void);
typedef void (*PFN_glReadPixels)(GLint, GLint, GLsizei, GLsizei, GLenum,
                                 GLenum, void*);
typedef void (*PFN_glGetIntegerv)(GLenum, GLint*);
typedef GLenum (*PFN_glGetError)(void);
typedef void (*PFN_glPixelStorei)(GLenum, GLint);
typedef EGLSurface (*PFN_eglCreateWindowSurface)(EGLDisplay, EGLConfig,
                                                 EGLNativeWindowType,
                                                 const EGLint*);
typedef EGLContext (*PFN_eglCreateContext)(EGLDisplay, EGLConfig, EGLContext,
                                           const EGLint*);
typedef EGLBoolean (*PFN_eglMakeCurrent)(EGLDisplay, EGLSurface, EGLSurface,
                                         EGLContext);
typedef EGLBoolean (*PFN_eglSwapBuffers)(EGLDisplay, EGLSurface);
typedef EGLBoolean (*PFN_eglSwapBuffersWithDamageKHR)(EGLDisplay, EGLSurface,
                                                      const EGLint*, EGLint);

/* ---------------------------------------------------------- global state */

std::mutex g_mutex;
bool g_configured = false;
bool g_enabled = false;
std::string g_capture_dir;
uint32_t g_requested_frames = 1;
bool g_capture_started = false;
bool g_capture_start_failed = false;
bool g_adapter_queried = false;
bool g_adapter_querying = false;
bool g_finished_logged = false;
/* Remote control state (debug.perfcattle.wait_trigger/trigger/cancel). */
bool g_wait_trigger = false;
bool g_wait_logged = false;
bool g_trigger_seen = false;
bool g_start_pending = false;
bool g_cancelled = false;
std::chrono::steady_clock::time_point g_last_control_poll{};
constexpr std::chrono::milliseconds kControlPollInterval{25};

const void* g_layer_id = nullptr;
void* (*g_next_layer_proc)(void*, const char*) = nullptr;

std::atomic<PFN_glGetString> g_next_glGetString{nullptr};
std::atomic<PFN_eglQuerySurface> g_next_eglQuerySurface{nullptr};
std::atomic<PFN_eglGetCurrentContext> g_next_eglGetCurrentContext{nullptr};
std::atomic<PFN_glReadPixels> g_next_glReadPixels{nullptr};
std::atomic<PFN_glGetIntegerv> g_next_glGetIntegerv{nullptr};
std::atomic<PFN_glGetError> g_next_glGetError{nullptr};
std::atomic<PFN_glPixelStorei> g_next_glPixelStorei{nullptr};
thread_local bool g_thumbnail_readback_in_progress = false;
std::atomic<PFN_glClear> g_next_glClear{nullptr};
std::atomic<PFN_glClearColor> g_next_glClearColor{nullptr};
std::atomic<PFN_glClearDepthf> g_next_glClearDepthf{nullptr};
std::atomic<PFN_glClearStencil> g_next_glClearStencil{nullptr};
std::atomic<PFN_glViewport> g_next_glViewport{nullptr};
std::atomic<PFN_glUseProgram> g_next_glUseProgram{nullptr};
std::atomic<PFN_glBindBuffer> g_next_glBindBuffer{nullptr};
std::atomic<PFN_glBindFramebuffer> g_next_glBindFramebuffer{nullptr};
std::atomic<PFN_glDrawArrays> g_next_glDrawArrays{nullptr};
std::atomic<PFN_glDrawElements> g_next_glDrawElements{nullptr};
std::atomic<PFN_glDrawArraysInstanced> g_next_glDrawArraysInstanced{nullptr};
std::atomic<PFN_glDrawElementsInstanced> g_next_glDrawElementsInstanced{nullptr};
std::atomic<PFN_eglCreateWindowSurface> g_next_eglCreateWindowSurface{nullptr};
std::atomic<PFN_eglCreateContext> g_next_eglCreateContext{nullptr};
std::atomic<PFN_eglMakeCurrent> g_next_eglMakeCurrent{nullptr};
std::atomic<PFN_eglSwapBuffers> g_next_eglSwapBuffers{nullptr};
std::atomic<PFN_eglSwapBuffersWithDamageKHR>
    g_next_eglSwapBuffersWithDamageKHR{nullptr};

/* Heap-allocated and intentionally leaked in production so teardown/destructors
 * can never observe an already-destroyed static state object. The host test
 * build resets the slot between tests. */
perfcattle::GlesCaptureState*& state_slot() {
  static perfcattle::GlesCaptureState* instance =
      new perfcattle::GlesCaptureState();
  return instance;
}

perfcattle::GlesCaptureState& state() { return *state_slot(); }

std::string read_android_property(const char* name) {
  char buffer[PROP_VALUE_MAX] = {};
  const int length = __system_property_get(name, buffer);
  if (length <= 0) {
    return std::string();
  }
  if (length > PROP_VALUE_MAX) {
    return std::string(buffer, PROP_VALUE_MAX);
  }
  return std::string(buffer, static_cast<size_t>(length));
}

uint32_t parse_frames(const std::string& value) {
  if (value.empty()) {
    return 1u;
  }
  const char* text = value.c_str();
  while (*text != '\0' && std::isspace(static_cast<unsigned char>(*text))) {
    ++text;
  }
  if (*text == '\0' || *text == '-') {
    return 1u;
  }
  char* end = nullptr;
  const unsigned long parsed = std::strtoul(text, &end, 10);
  if (end == text || parsed == 0ul) {
    return 1u;
  }
  if (parsed > 1000ul) {
    return 1000u;
  }
  return static_cast<uint32_t>(parsed);
}

/* Parses a boolean-like system property: truthy when non-empty and not one of
 * "0", "false", "no", "off" (case-insensitive, surrounding whitespace ignored).
 */
bool parse_truthy_property(const std::string& value) {
  size_t begin = 0;
  size_t end = value.size();
  while (begin < end &&
         std::isspace(static_cast<unsigned char>(value[begin])) != 0) {
    ++begin;
  }
  while (end > begin &&
         std::isspace(static_cast<unsigned char>(value[end - 1])) != 0) {
    --end;
  }
  if (begin == end) {
    return false;
  }
  std::string lowered;
  lowered.reserve(end - begin);
  for (size_t i = begin; i < end; ++i) {
    lowered.push_back(static_cast<char>(
        std::tolower(static_cast<unsigned char>(value[i]))));
  }
  return !(lowered == "0" || lowered == "false" || lowered == "no" ||
           lowered == "off");
}

/* Polls debug.perfcattle.trigger/cancel at a bounded rate. Must be called with
 * g_mutex held. A cancel observed while a capture is active finalizes it
 * incomplete with the "capture cancelled by user" warning; cancel while
 * waiting/not started disables any future start for this process. */
void poll_control_properties_locked(bool force) {
  if (!g_enabled) {
    return;
  }
  const auto now = std::chrono::steady_clock::now();
  if (!force && now - g_last_control_poll < kControlPollInterval) {
    return;
  }
  g_last_control_poll = now;
  if (!g_cancelled &&
      parse_truthy_property(read_android_property("debug.perfcattle.cancel"))) {
    g_cancelled = true;
    g_start_pending = false;
    if (state().capture_active()) {
      state().cancel_capture();
      log_info(
          "PerfCattle GLES layer capture cancelled by user (incomplete)");
    } else {
      log_info(
          "PerfCattle GLES layer cancel observed; capture disabled for this "
          "process");
    }
    return;
  }
  if (!g_cancelled && g_wait_trigger && !g_trigger_seen &&
      !g_capture_start_failed &&
      parse_truthy_property(read_android_property("debug.perfcattle.trigger"))) {
    g_trigger_seen = true;
    g_start_pending = true;
    log_info(
        "PerfCattle GLES layer trigger observed; capture will start at next "
        "Present boundary");
  }
}

/* Reads the capture control properties once. Never throws. */
void ensure_configured() {
  std::lock_guard<std::mutex> lock(g_mutex);
  if (g_configured) {
    return;
  }
  g_configured = true;
  try {
    g_capture_dir = read_android_property("debug.perfcattle.capture_dir");
    g_requested_frames =
        parse_frames(read_android_property("debug.perfcattle.frames"));
    g_wait_trigger =
        parse_truthy_property(read_android_property("debug.perfcattle.wait_trigger"));
    g_enabled = !g_capture_dir.empty();
    if (g_enabled) {
      state().set_capture_directory(g_capture_dir);
      log_info(std::string("PerfCattle GLES layer enabled: dir=") +
               g_capture_dir + " frames=" +
               std::to_string(g_requested_frames) +
               " wait_trigger=" + (g_wait_trigger ? "1" : "0"));
    }
  } catch (...) {
    g_enabled = false;
    g_capture_dir.clear();
  }
}

bool layer_enabled() {
  std::lock_guard<std::mutex> lock(g_mutex);
  return g_enabled;
}

/* Latches a capture failure and logs it without ever throwing or allocating in
 * the caller. Used by the C ABI wrappers (present boundary, tracking) so no
 * exception can escape into libEGL. */
void latch_capture_failure(const char* message) noexcept {
  try {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_capture_start_failed = true;
    g_start_pending = false;
    g_capture_started = false;
  } catch (...) {
  }
  log_error(message == nullptr ? "" : message);
}

void latch_capture_failure(const std::string& message) noexcept {
  latch_capture_failure(message.c_str());
}

/* True while resources/commands should be recorded: enabled, capture not
 * failed to start, and either armed or not yet finished. Lock order is always
 * g_mutex -> gles state mutex. Short-circuits once cancelled/finished so no
 * property reads happen after the capture window closes. */
bool tracking_enabled() {
  try {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (!g_enabled || g_capture_start_failed || g_cancelled) {
      return false;
    }
    if (state().capture_finished()) {
      return false;
    }
    poll_control_properties_locked(false);
    if (g_cancelled) {
      return false;
    }
    return state().capture_active() || !state().capture_finished();
  } catch (const std::exception& error) {
    try {
      latch_capture_failure(
          std::string(
              "PerfCattle GLES layer tracking check failed (exception): ") +
          error.what());
    } catch (...) {
      latch_capture_failure(
          "PerfCattle GLES layer tracking check failed (exception)");
    }
    return false;
  } catch (...) {
    latch_capture_failure(
        "PerfCattle GLES layer tracking check failed (exception)");
    return false;
  }
}

void* resolve_next_proc(const char* name) {
  // Copy the chain context under the lock, then invoke the external loader
  // callback without holding g_mutex so it can safely call back into
  // AndroidGLESLayer_GetProcAddress / Initialize on any thread.
  const void* layer_id = nullptr;
  void* (*next_layer_proc)(void*, const char*) = nullptr;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    layer_id = g_layer_id;
    next_layer_proc = g_next_layer_proc;
  }
  if (next_layer_proc == nullptr || layer_id == nullptr) {
    return nullptr;
  }
  return next_layer_proc(const_cast<void*>(layer_id), name);
}

std::string gl_string(PFN_glGetString fn, GLenum name) {
  if (fn == nullptr) {
    return std::string();
  }
  const GLubyte* value = fn(name);
  if (value == nullptr) {
    return std::string();
  }
  return std::string(reinterpret_cast<const char*>(value));
}

/* Queries GL_VENDOR / GL_RENDERER / GL_VERSION. Only safe while a GL context is
 * current; callers must not request it for eglMakeCurrent(EGL_NO_CONTEXT).
 * g_adapter_queried is latched only once a non-empty description was produced,
 * so an attempt without a usable context (or a failed glGetString) is retried
 * on a later call. Never throws. */
void query_adapter() {
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (g_adapter_queried || g_adapter_querying) {
      return;
    }
    g_adapter_querying = true;
  }
  bool success = false;
  try {
    PFN_glGetString fn = g_next_glGetString.load(std::memory_order_acquire);
    if (fn == nullptr) {
      const void* resolved = resolve_next_proc("glGetString");
      fn = reinterpret_cast<PFN_glGetString>(const_cast<void*>(resolved));
      if (fn != nullptr) {
        g_next_glGetString.store(fn, std::memory_order_release);
      }
    }
    const std::string vendor = gl_string(fn, GL_VENDOR);
    const std::string renderer = gl_string(fn, GL_RENDERER);
    const std::string version = gl_string(fn, GL_VERSION);
    std::string description;
    for (const std::string* part : {&vendor, &renderer, &version}) {
      if (part->empty()) {
        continue;
      }
      if (!description.empty()) {
        description += " | ";
      }
      description += *part;
    }
    if (!description.empty()) {
      perfcattle::AdapterInfo adapter;
      adapter.vendor_id = 0u;
      adapter.device_id = 0u;
      adapter.description = description;
      state().set_adapter(adapter);
      success = true;
    }
  } catch (...) {
    log_error("failed to query GL adapter description");
  }
  std::lock_guard<std::mutex> lock(g_mutex);
  g_adapter_querying = false;
  if (success) {
    g_adapter_queried = true;
  }
}

/* Starts the capture on the first intercepted call (unless wait_trigger is
 * enabled, in which case it only records the adapter and waits for a trigger).
 * The check-and-begin is done atomically under g_mutex so concurrent first
 * calls cannot both attempt to open the capture (or latch
 * g_capture_start_failed). When `query_adapter` is true a GL context is
 * expected to be current so GL_* strings can be read; the adapter is queried
 * after the lock is released. */
void ensure_capture_started(bool query_adapter_requested) {
  bool started_now = false;
  bool failed_now = false;
  bool waiting_now = false;
  std::string failure;
  try {
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      if (!g_enabled || g_capture_start_failed || g_cancelled ||
          state().capture_finished()) {
        return;
      }
      poll_control_properties_locked(false);
      if (g_cancelled) {
        return;
      }
      if (g_wait_trigger) {
        if (!g_wait_logged) {
          g_wait_logged = true;
          waiting_now = true;
        }
      } else if (!g_capture_started) {
        g_capture_started = true;
        if (!state().capture_active() && !state().capture_finished()) {
          if (state().begin_capture(g_requested_frames)) {
            started_now = true;
          } else if (!state().capture_active() &&
                     !state().capture_finished()) {
            g_capture_start_failed = true;
            failed_now = true;
            failure = state().last_error();
          }
          // A failed begin while the state is already active/finished is a
          // benign race (another path won); never latch failure for it.
        }
      }
    }
    if (failed_now) {
      log_error("PerfCattle GLES layer failed to open capture: " + failure);
      return;
    }
    if (started_now) {
      log_info("PerfCattle GLES layer capture started");
    }
    if (waiting_now) {
      log_info("PerfCattle GLES layer waiting for trigger");
    }
    if (query_adapter_requested) {
      query_adapter();
    }
  } catch (const std::exception& error) {
    try {
      std::lock_guard<std::mutex> lock(g_mutex);
      g_capture_start_failed = true;
      g_start_pending = false;
      g_capture_started = false;
    } catch (...) {
    }
    try {
      log_error(
          std::string(
              "PerfCattle GLES layer failed to start capture (exception): ") +
          error.what());
    } catch (...) {
    }
  } catch (...) {
    try {
      std::lock_guard<std::mutex> lock(g_mutex);
      g_capture_start_failed = true;
      g_start_pending = false;
      g_capture_started = false;
    } catch (...) {
    }
    try {
      log_error("PerfCattle GLES layer failed to start capture (exception)");
    } catch (...) {
    }
  }
}

enum class BoundaryAction { kContinue, kStartedCapture, kCancelled };

/* Runs at a successful Present boundary (after the real swap). Polls trigger/
 * cancel without throttling; in wait_trigger mode begins recording after the
 * boundary when a trigger was observed (the caller must not record this
 * Present). */
BoundaryAction handle_present_boundary() {
  try {
    bool need_adapter = false;
    bool log_waiting = false;
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      if (!g_enabled || g_capture_start_failed) {
        return BoundaryAction::kContinue;
      }
      if (g_cancelled) {
        return BoundaryAction::kCancelled;
      }
      if (state().capture_finished()) {
        return BoundaryAction::kContinue;
      }
      poll_control_properties_locked(true);
      if (g_cancelled) {
        return BoundaryAction::kCancelled;
      }
      if (!g_wait_trigger) {
        return BoundaryAction::kContinue;
      }
      if (!g_wait_logged) {
        // The first intercepted call may be a swap: still record the wait
        // phase in logs before the capture can start at this boundary.
        g_wait_logged = true;
        log_waiting = true;
      }
      if (!g_start_pending || g_capture_started) {
        if (log_waiting) {
          log_info("PerfCattle GLES layer waiting for trigger");
        }
        return BoundaryAction::kContinue;
      }
      need_adapter = !g_adapter_queried && !g_adapter_querying;
    }
    if (log_waiting) {
      log_info("PerfCattle GLES layer waiting for trigger");
    }
    if (need_adapter) {
      // A successful swap just occurred, so a GL context is normally current.
      // Querying outside g_mutex avoids calling GL under the layer lock.
      query_adapter();
    }
    std::lock_guard<std::mutex> lock(g_mutex);
    if (!g_enabled || g_capture_start_failed) {
      return BoundaryAction::kContinue;
    }
    if (g_cancelled) {
      return BoundaryAction::kCancelled;
    }
    if (state().capture_finished()) {
      return BoundaryAction::kContinue;
    }
    if (!g_wait_trigger || !g_start_pending || g_capture_started) {
      return BoundaryAction::kContinue;
    }
    g_start_pending = false;
    g_capture_started = true;
    if (state().capture_active() || state().capture_finished()) {
      return BoundaryAction::kContinue;  // benign race
    }
    try {
      if (state().begin_capture(g_requested_frames, true)) {
        log_info("PerfCattle GLES layer capture started at trigger boundary");
        return BoundaryAction::kStartedCapture;
      }
      const std::string failure = state().last_error();
      g_capture_start_failed = true;
      g_capture_started = false;
      log_error("PerfCattle GLES layer failed to open capture: " + failure);
      return BoundaryAction::kContinue;
    } catch (const std::exception& error) {
      g_capture_start_failed = true;
      g_capture_started = false;
      try {
        log_error(
            std::string(
                "PerfCattle GLES layer failed to open capture (exception): ") +
            error.what());
      } catch (...) {
      }
      return BoundaryAction::kContinue;
    } catch (...) {
      g_capture_start_failed = true;
      g_capture_started = false;
      try {
        log_error("PerfCattle GLES layer failed to open capture (exception)");
      } catch (...) {
      }
      return BoundaryAction::kContinue;
    }
  } catch (const std::exception& error) {
    try {
      latch_capture_failure(
          std::string(
              "PerfCattle GLES layer present boundary failed (exception): ") +
          error.what());
    } catch (...) {
    }
    return BoundaryAction::kContinue;
  } catch (...) {
    latch_capture_failure(
        "PerfCattle GLES layer present boundary failed (exception)");
    return BoundaryAction::kContinue;
  }
}

/* ---------------------------------------------------------- resource keys */

constexpr uint64_t kTagDisplay = 0x1000000000000000ull;
constexpr uint64_t kTagContext = 0x2000000000000000ull;
constexpr uint64_t kTagSurface = 0x3000000000000000ull;
constexpr uint64_t kTagProgram = 0x4000000000000000ull;
constexpr uint64_t kTagBuffer = 0x5000000000000000ull;
constexpr uint64_t kTagFramebuffer = 0x6000000000000000ull;

uint64_t handle_key(const void* handle) {
  // Strip TBI/PAC top-byte bits from Android pointers before applying our
  // resource-namespace tag bits, so keys from different handle types can never
  // collide.
  return static_cast<uint64_t>(reinterpret_cast<uintptr_t>(handle)) &
         0x0000FFFFFFFFFFFFull;
}

uint32_t register_display(EGLDisplay display) {
  if (display == EGL_NO_DISPLAY) {
    return 0u;
  }
  const uint64_t key = kTagDisplay | handle_key(display);
  const uint32_t existing = state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  perfcattle::ResourceRecord record;
  record.kind = "egl_display";
  record.name = "egl_display";
  record.details = {{"handle", handle_key(display)}};
  return state().register_resource(key, record);
}

uint32_t register_surface(EGLDisplay display, EGLSurface surface) {
  if (surface == EGL_NO_SURFACE) {
    return 0u;
  }
  const uint64_t key = kTagSurface | handle_key(surface);
  const uint32_t existing = state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  perfcattle::ResourceRecord record;
  record.kind = "egl_surface";
  record.name = "egl_surface";
  record.details = {{"handle", handle_key(surface)}};
  try {
    if (display != EGL_NO_DISPLAY) {
      PFN_eglQuerySurface query =
          g_next_eglQuerySurface.load(std::memory_order_acquire);
      if (query == nullptr) {
        query = reinterpret_cast<PFN_eglQuerySurface>(
            const_cast<void*>(resolve_next_proc("eglQuerySurface")));
        if (query != nullptr) {
          g_next_eglQuerySurface.store(query, std::memory_order_release);
        }
      }
      if (query != nullptr) {
        EGLint width = 0;
        EGLint height = 0;
        if (query(display, surface, EGL_WIDTH, &width) == EGL_TRUE &&
            query(display, surface, EGL_HEIGHT, &height) == EGL_TRUE &&
            width > 0 && height > 0) {
          record.width = static_cast<uint32_t>(width);
          record.height = static_cast<uint32_t>(height);
        }
      }
    }
  } catch (...) {
    // Dimensions are optional metadata.
  }
  return state().register_resource(key, record);
}

uint32_t register_context(EGLContext context) {
  if (context == EGL_NO_CONTEXT) {
    return 0u;
  }
  const uint64_t key = kTagContext | handle_key(context);
  const uint32_t existing = state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  perfcattle::ResourceRecord record;
  record.kind = "egl_context";
  record.name = "egl_context";
  record.details = {{"handle", handle_key(context)}};
  return state().register_resource(key, record);
}

uint32_t register_program(GLuint program) {
  if (program == 0u) {
    return 0u;
  }
  const uint64_t key = kTagProgram | static_cast<uint64_t>(program);
  const uint32_t existing = state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  perfcattle::ResourceRecord record;
  record.kind = "program";
  record.name = "program_" + std::to_string(program);
  record.details = {{"gl_name", program}};
  return state().register_resource(key, record);
}

uint32_t register_buffer(GLuint buffer) {
  if (buffer == 0u) {
    return 0u;
  }
  const uint64_t key = kTagBuffer | static_cast<uint64_t>(buffer);
  const uint32_t existing = state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  perfcattle::ResourceRecord record;
  record.kind = "buffer";
  record.name = "buffer_" + std::to_string(buffer);
  record.details = {{"gl_name", buffer}};
  return state().register_resource(key, record);
}

uint32_t register_framebuffer(GLuint framebuffer) {
  if (framebuffer == 0u) {
    return 0u;
  }
  const uint64_t key = kTagFramebuffer | static_cast<uint64_t>(framebuffer);
  const uint32_t existing = state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  perfcattle::ResourceRecord record;
  record.kind = "framebuffer";
  record.name = "framebuffer_" + std::to_string(framebuffer);
  record.details = {{"gl_name", framebuffer}};
  return state().register_resource(key, record);
}

void log_if_finished() {
  bool finished = false;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (!g_finished_logged && state().capture_complete()) {
      g_finished_logged = true;
      finished = true;
    }
  }
  if (finished) {
    log_info("PerfCattle GLES layer capture finished complete=true");
  }
}

/* --------------------------------------------------------------- wrappers */

void Wrapper_glClear(GLbitfield mask) {
  PFN_glClear next = g_next_glClear.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(mask);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().record_clear(static_cast<uint32_t>(mask));
    }
  } catch (...) {
    log_error("glClear recording failed");
  }
}

void Wrapper_glClearColor(GLfloat red, GLfloat green, GLfloat blue,
                          GLfloat alpha) {
  PFN_glClearColor next = g_next_glClearColor.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(red, green, blue, alpha);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_clear_color(red, green, blue, alpha);
    }
  } catch (...) {
    log_error("glClearColor recording failed");
  }
}

void Wrapper_glClearDepthf(GLfloat depth) {
  PFN_glClearDepthf next = g_next_glClearDepthf.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(depth);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_clear_depth(depth);
    }
  } catch (...) {
    log_error("glClearDepthf recording failed");
  }
}

void Wrapper_glClearStencil(GLint stencil) {
  PFN_glClearStencil next =
      g_next_glClearStencil.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(stencil);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_clear_stencil(static_cast<int32_t>(stencil));
    }
  } catch (...) {
    log_error("glClearStencil recording failed");
  }
}

void Wrapper_glViewport(GLint x, GLint y, GLsizei width, GLsizei height) {
  PFN_glViewport next = g_next_glViewport.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(x, y, width, height);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_viewport(static_cast<int32_t>(x), static_cast<int32_t>(y),
                           static_cast<int32_t>(width),
                           static_cast<int32_t>(height));
    }
  } catch (...) {
    log_error("glViewport recording failed");
  }
}

void Wrapper_glUseProgram(GLuint program) {
  PFN_glUseProgram next = g_next_glUseProgram.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(program);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().bind_program(program == 0u ? 0u : register_program(program));
    }
  } catch (...) {
    log_error("glUseProgram recording failed");
  }
}

void Wrapper_glBindBuffer(GLenum target, GLuint buffer) {
  PFN_glBindBuffer next = g_next_glBindBuffer.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(target, buffer);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().bind_buffer(static_cast<uint32_t>(target),
                          buffer == 0u ? 0u : register_buffer(buffer));
    }
  } catch (...) {
    log_error("glBindBuffer recording failed");
  }
}

void Wrapper_glBindFramebuffer(GLenum target, GLuint framebuffer) {
  PFN_glBindFramebuffer next =
      g_next_glBindFramebuffer.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(target, framebuffer);
  }
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().bind_framebuffer(
          static_cast<uint32_t>(target),
          framebuffer == 0u ? 0u : register_framebuffer(framebuffer));
    }
  } catch (...) {
    log_error("glBindFramebuffer recording failed");
  }
}

void record_draw_arrays_guarded(const char* name, GLenum mode, GLint first,
                                GLsizei count, GLsizei instance_count,
                                bool instanced) {
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().record_draw_arrays(
          name, static_cast<uint32_t>(mode), static_cast<int32_t>(first),
          static_cast<int32_t>(count), static_cast<int32_t>(instance_count),
          instanced);
    }
  } catch (...) {
    log_error("draw array recording failed");
  }
}

void record_draw_elements_guarded(const char* name, GLenum mode, GLsizei count,
                                  GLenum type, const void* indices,
                                  GLsizei instance_count, bool instanced) {
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().record_draw_elements(
          name, static_cast<uint32_t>(mode), static_cast<int32_t>(count),
          static_cast<uint32_t>(type),
          static_cast<uint64_t>(reinterpret_cast<uintptr_t>(indices)),
          static_cast<int32_t>(instance_count), instanced);
    }
  } catch (...) {
    log_error("draw element recording failed");
  }
}

void Wrapper_glDrawArrays(GLenum mode, GLint first, GLsizei count) {
  PFN_glDrawArrays next = g_next_glDrawArrays.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(mode, first, count);
  }
  record_draw_arrays_guarded("glDrawArrays", mode, first, count, 1, false);
}

void Wrapper_glDrawElements(GLenum mode, GLsizei count, GLenum type,
                            const void* indices) {
  PFN_glDrawElements next =
      g_next_glDrawElements.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(mode, count, type, indices);
  }
  record_draw_elements_guarded("glDrawElements", mode, count, type, indices, 1,
                               false);
}

void Wrapper_glDrawArraysInstanced(GLenum mode, GLint first, GLsizei count,
                                   GLsizei instance_count) {
  PFN_glDrawArraysInstanced next =
      g_next_glDrawArraysInstanced.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(mode, first, count, instance_count);
  }
  record_draw_arrays_guarded("glDrawArraysInstanced", mode, first, count,
                             instance_count, true);
}

void Wrapper_glDrawElementsInstanced(GLenum mode, GLsizei count, GLenum type,
                                     const void* indices,
                                     GLsizei instance_count) {
  PFN_glDrawElementsInstanced next =
      g_next_glDrawElementsInstanced.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(mode, count, type, indices, instance_count);
  }
  record_draw_elements_guarded("glDrawElementsInstanced", mode, count, type,
                               indices, instance_count, true);
}

EGLSurface Wrapper_eglCreateWindowSurface(EGLDisplay display, EGLConfig config,
                                          EGLNativeWindowType window,
                                          const EGLint* attrib_list) {
  PFN_eglCreateWindowSurface next =
      g_next_eglCreateWindowSurface.load(std::memory_order_acquire);
  EGLSurface surface =
      next != nullptr ? next(display, config, window, attrib_list)
                      : EGL_NO_SURFACE;
  try {
    if (surface != EGL_NO_SURFACE) {
      ensure_capture_started(false);
      if (tracking_enabled()) {
        register_display(display);
        register_surface(display, surface);
      }
    }
  } catch (...) {
    log_error("eglCreateWindowSurface recording failed");
  }
  return surface;
}

EGLContext Wrapper_eglCreateContext(EGLDisplay display, EGLConfig config,
                                    EGLContext share_context,
                                    const EGLint* attrib_list) {
  PFN_eglCreateContext next =
      g_next_eglCreateContext.load(std::memory_order_acquire);
  EGLContext context = next != nullptr
                           ? next(display, config, share_context, attrib_list)
                           : EGL_NO_CONTEXT;
  try {
    if (context != EGL_NO_CONTEXT) {
      ensure_capture_started(false);
      if (tracking_enabled()) {
        register_display(display);
        register_context(context);
      }
    }
  } catch (...) {
    log_error("eglCreateContext recording failed");
  }
  return context;
}

EGLBoolean Wrapper_eglMakeCurrent(EGLDisplay display, EGLSurface draw,
                                  EGLSurface read, EGLContext context) {
  PFN_eglMakeCurrent next =
      g_next_eglMakeCurrent.load(std::memory_order_acquire);
  EGLBoolean result = next != nullptr ? next(display, draw, read, context)
                                      : EGL_FALSE;
  try {
    if (result == EGL_TRUE) {
      // Only a context-binding make-current has GL state to query.
      ensure_capture_started(context != EGL_NO_CONTEXT);
      if (tracking_enabled()) {
        register_display(display);
        uint32_t context_id = 0u;
        if (context != EGL_NO_CONTEXT) {
          context_id = register_context(context);
        }
        state().bind_context(context_id);
        if (draw != EGL_NO_SURFACE) {
          register_surface(display, draw);
        }
        if (read != EGL_NO_SURFACE && read != draw) {
          register_surface(display, read);
        }
      }
    }
  } catch (...) {
    log_error("eglMakeCurrent recording failed");
  }
  return result;
}

void record_present_guarded(const char* name, EGLDisplay display,
                            EGLSurface surface, uint32_t damage_rect_count) {
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      register_display(display);
      const uint32_t surface_id = register_surface(display, surface);
      state().record_present(name, surface_id, damage_rect_count);
      log_if_finished();
    }
  } catch (...) {
    log_error("present recording failed");
  }
}

template <typename Fn>
Fn load_or_resolve_proc(std::atomic<Fn>& slot, const char* name) {
  Fn fn = slot.load(std::memory_order_acquire);
  if (fn == nullptr) {
    fn = reinterpret_cast<Fn>(const_cast<void*>(resolve_next_proc(name)));
    if (fn != nullptr) {
      slot.store(fn, std::memory_order_release);
    }
  }
  return fn;
}

PFN_eglQuerySurface resolve_egl_query_surface() {
  PFN_eglQuerySurface query =
      g_next_eglQuerySurface.load(std::memory_order_acquire);
  if (query == nullptr) {
    query = reinterpret_cast<PFN_eglQuerySurface>(
        const_cast<void*>(resolve_next_proc("eglQuerySurface")));
    if (query != nullptr) {
      g_next_eglQuerySurface.store(query, std::memory_order_release);
    }
  }
  return query;
}

PFN_eglGetCurrentContext resolve_egl_get_current_context() {
  PFN_eglGetCurrentContext current =
      g_next_eglGetCurrentContext.load(std::memory_order_acquire);
  if (current == nullptr) {
    current = reinterpret_cast<PFN_eglGetCurrentContext>(
        const_cast<void*>(resolve_next_proc("eglGetCurrentContext")));
    if (current != nullptr) {
      g_next_eglGetCurrentContext.store(current, std::memory_order_release);
    }
  }
  return current;
}

PFN_glReadPixels resolve_gl_read_pixels() {
  PFN_glReadPixels read = g_next_glReadPixels.load(std::memory_order_acquire);
  if (read == nullptr) {
    read = reinterpret_cast<PFN_glReadPixels>(
        const_cast<void*>(resolve_next_proc("glReadPixels")));
    if (read != nullptr) {
      g_next_glReadPixels.store(read, std::memory_order_release);
    }
  }
  return read;
}

PFN_glGetIntegerv resolve_gl_get_integerv() {
  return load_or_resolve_proc(g_next_glGetIntegerv, "glGetIntegerv");
}

PFN_glGetError resolve_gl_get_error() {
  return load_or_resolve_proc(g_next_glGetError, "glGetError");
}

PFN_glPixelStorei resolve_gl_pixel_storei() {
  return load_or_resolve_proc(g_next_glPixelStorei, "glPixelStorei");
}

struct ThumbnailAttempt {
  enum class State { None, Captured, Unavailable };
  State state = State::None;
  uint32_t width = 0;
  uint32_t height = 0;
  std::vector<uint8_t> rgba;
  std::string reason;
};

ThumbnailAttempt unavailable_attempt(const std::string& reason) {
  ThumbnailAttempt attempt;
  attempt.state = ThumbnailAttempt::State::Unavailable;
  attempt.reason = reason;
  return attempt;
}

/* Captures the default-framebuffer backbuffer as a top-down RGBA8 thumbnail
 * immediately before the real swap call. The result is only committed after
 * the swap succeeds, so a failed swap neither latches the thumbnail nor loses
 * the next swap's preview.
 *
 * Readback is strictly best-effort but never trusts default GL state:
 *  - the app's read framebuffer, pixel pack buffer and pack layout are saved,
 *    replaced with the defaults required for a tight readback, and restored
 *    exactly (including on every error path);
 *  - GL errors generated by the state setup or the read are detected and the
 *    thumbnail is skipped with a warning instead of storing a zeroed buffer;
 *  - missing/unresolvable state functions or a non-GLES3 context that fails
 *    the fallback probes also skip the thumbnail.
 * Rendering continues unchanged. */
ThumbnailAttempt capture_swap_thumbnail_guarded(EGLDisplay display,
                                                EGLSurface surface) {
  try {
    if (!layer_enabled() || !state().present_recordable() ||
        !state().thumbnail_due()) {
      return ThumbnailAttempt{};
    }
    if (g_thumbnail_readback_in_progress) {
      return ThumbnailAttempt{};
    }
    g_thumbnail_readback_in_progress = true;
    struct ReadbackReset {
      ~ReadbackReset() { g_thumbnail_readback_in_progress = false; }
    } reset;
    if (display == EGL_NO_DISPLAY || surface == EGL_NO_SURFACE) {
      return unavailable_attempt("invalid display or surface");
    }
    PFN_eglGetCurrentContext current = resolve_egl_get_current_context();
    if (current == nullptr) {
      return unavailable_attempt("eglGetCurrentContext is unavailable");
    }
    if (current() == EGL_NO_CONTEXT) {
      return unavailable_attempt("no current GL context at swap");
    }
    PFN_eglQuerySurface query = resolve_egl_query_surface();
    if (query == nullptr) {
      return unavailable_attempt("eglQuerySurface is unavailable");
    }
    EGLint width = 0;
    EGLint height = 0;
    if (query(display, surface, EGL_WIDTH, &width) != EGL_TRUE ||
        query(display, surface, EGL_HEIGHT, &height) != EGL_TRUE ||
        width <= 0 || height <= 0) {
      return unavailable_attempt("surface dimensions are unavailable");
    }
    const uint64_t pixel_bytes = static_cast<uint64_t>(width) *
                                 static_cast<uint64_t>(height) * 4u;
    if (pixel_bytes > static_cast<uint64_t>(
                          std::numeric_limits<size_t>::max())) {
      return unavailable_attempt("surface is too large for a thumbnail");
    }
    PFN_glReadPixels read = resolve_gl_read_pixels();
    if (read == nullptr) {
      return unavailable_attempt("glReadPixels is unavailable");
    }
    PFN_glGetIntegerv get_integerv = resolve_gl_get_integerv();
    if (get_integerv == nullptr) {
      return unavailable_attempt("glGetIntegerv is unavailable");
    }
    PFN_glGetError get_error = resolve_gl_get_error();
    if (get_error == nullptr) {
      return unavailable_attempt("glGetError is unavailable");
    }
    PFN_glPixelStorei pixel_store = resolve_gl_pixel_storei();
    if (pixel_store == nullptr) {
      return unavailable_attempt("glPixelStorei is unavailable");
    }
    PFN_glBindFramebuffer bind_framebuffer =
        load_or_resolve_proc(g_next_glBindFramebuffer, "glBindFramebuffer");
    if (bind_framebuffer == nullptr) {
      return unavailable_attempt("glBindFramebuffer is unavailable");
    }
    PFN_glBindBuffer bind_buffer =
        load_or_resolve_proc(g_next_glBindBuffer, "glBindBuffer");
    if (bind_buffer == nullptr) {
      return unavailable_attempt("glBindBuffer is unavailable");
    }

    // Allocate before touching app GL state so no allocation can throw while
    // the state is temporarily modified.
    std::vector<unsigned char> bottom_up(static_cast<size_t>(pixel_bytes), 0);
    std::vector<uint8_t> top_down(static_cast<size_t>(pixel_bytes), 0);

    auto take_any_error = [&]() -> GLenum {
      GLenum first = GL_NO_ERROR;
      for (int i = 0; i < 16; ++i) {
        const GLenum error = get_error();
        if (error == GL_NO_ERROR) {
          break;
        }
        if (first == GL_NO_ERROR) {
          first = error;
        }
      }
      return first;
    };
    auto drain_errors = [&]() { (void)take_any_error(); };

    // Discard pre-existing app errors so they cannot be attributed to our
    // readback; a failure to query state itself is still detected below.
    drain_errors();

    GLint saved_read_fbo = 0;
    get_integerv(GL_READ_FRAMEBUFFER_BINDING, &saved_read_fbo);
    const GLenum probe_error = get_error();
    bool gles3 = true;
    if (probe_error == GL_INVALID_ENUM) {
      // GLES2 context: no read-framebuffer binding / PBO / pack row-length
      // state. GL_FRAMEBUFFER_BINDING applies to both read and draw.
      gles3 = false;
      drain_errors();
      get_integerv(GL_FRAMEBUFFER_BINDING, &saved_read_fbo);
      if (get_error() != GL_NO_ERROR) {
        drain_errors();
        return unavailable_attempt(
            "failed to query the bound GL framebuffer");
      }
    } else if (probe_error != GL_NO_ERROR) {
      drain_errors();
      return unavailable_attempt(
          "failed to query the GL read framebuffer binding");
    }

    GLint saved_pack_alignment = 4;
    get_integerv(GL_PACK_ALIGNMENT, &saved_pack_alignment);
    if (get_error() != GL_NO_ERROR) {
      drain_errors();
      return unavailable_attempt("failed to query GL_PACK_ALIGNMENT");
    }
    GLint saved_pbo = 0;
    GLint saved_row_length = 0;
    GLint saved_skip_rows = 0;
    GLint saved_skip_pixels = 0;
    if (gles3) {
      get_integerv(GL_PIXEL_PACK_BUFFER_BINDING, &saved_pbo);
      if (get_error() != GL_NO_ERROR) {
        drain_errors();
        return unavailable_attempt(
            "failed to query GL_PIXEL_PACK_BUFFER_BINDING");
      }
      get_integerv(GL_PACK_ROW_LENGTH, &saved_row_length);
      if (get_error() != GL_NO_ERROR) {
        drain_errors();
        return unavailable_attempt("failed to query GL_PACK_ROW_LENGTH");
      }
      get_integerv(GL_PACK_SKIP_ROWS, &saved_skip_rows);
      if (get_error() != GL_NO_ERROR) {
        drain_errors();
        return unavailable_attempt("failed to query GL_PACK_SKIP_ROWS");
      }
      get_integerv(GL_PACK_SKIP_PIXELS, &saved_skip_pixels);
      if (get_error() != GL_NO_ERROR) {
        drain_errors();
        return unavailable_attempt("failed to query GL_PACK_SKIP_PIXELS");
      }
    }

    // Bind the default read framebuffer, detach any pixel pack buffer and use
    // tightly packed rows (width * 4 is 4-byte aligned).
    bind_framebuffer(gles3 ? GL_READ_FRAMEBUFFER : GL_FRAMEBUFFER, 0u);
    if (gles3) {
      bind_buffer(GL_PIXEL_PACK_BUFFER, 0u);
    }
    pixel_store(GL_PACK_ALIGNMENT, 1);
    if (gles3) {
      pixel_store(GL_PACK_ROW_LENGTH, 0);
      pixel_store(GL_PACK_SKIP_ROWS, 0);
      pixel_store(GL_PACK_SKIP_PIXELS, 0);
    }

    const GLenum setup_error = take_any_error();
    auto restore_state = [&]() {
      pixel_store(GL_PACK_ALIGNMENT, saved_pack_alignment);
      if (gles3) {
        pixel_store(GL_PACK_ROW_LENGTH, saved_row_length);
        pixel_store(GL_PACK_SKIP_ROWS, saved_skip_rows);
        pixel_store(GL_PACK_SKIP_PIXELS, saved_skip_pixels);
        bind_buffer(GL_PIXEL_PACK_BUFFER, static_cast<GLuint>(saved_pbo));
      }
      bind_framebuffer(gles3 ? GL_READ_FRAMEBUFFER : GL_FRAMEBUFFER,
                       static_cast<GLuint>(saved_read_fbo));
    };
    if (setup_error != GL_NO_ERROR) {
      restore_state();
      drain_errors();
      return unavailable_attempt(
          "failed to configure GL readback state (GL error " +
          std::to_string(static_cast<unsigned int>(setup_error)) + ")");
    }

    read(0, 0, width, height, GL_RGBA, GL_UNSIGNED_BYTE, bottom_up.data());
    const GLenum read_error = take_any_error();
    restore_state();
    const GLenum restore_error = take_any_error();
    if (read_error != GL_NO_ERROR) {
      return unavailable_attempt(
          "glReadPixels failed with GL error " +
          std::to_string(static_cast<unsigned int>(read_error)));
    }
    if (restore_error != GL_NO_ERROR) {
      return unavailable_attempt(
          "failed to restore GL state after readback (GL error " +
          std::to_string(static_cast<unsigned int>(restore_error)) + ")");
    }

    // glReadPixels returns bottom-up rows; the capture schema stores top-down
    // RGBA8 rows.
    const size_t row_bytes = static_cast<size_t>(width) * 4u;
    for (EGLint y = 0; y < height; ++y) {
      const unsigned char* src =
          bottom_up.data() +
          static_cast<size_t>(height - 1 - y) * row_bytes;
      unsigned char* dst =
          top_down.data() + static_cast<size_t>(y) * row_bytes;
      std::memcpy(dst, src, row_bytes);
    }
    ThumbnailAttempt attempt;
    attempt.state = ThumbnailAttempt::State::Captured;
    attempt.width = static_cast<uint32_t>(width);
    attempt.height = static_cast<uint32_t>(height);
    attempt.rgba = std::move(top_down);
    return attempt;
  } catch (...) {
    return unavailable_attempt("thumbnail readback failed");
  }
}

/* Commits a pre-swap thumbnail attempt once the swap succeeded. Never throws
 * across the EGL C ABI boundary. */
void commit_thumbnail_attempt(ThumbnailAttempt&& attempt) {
  try {
    if (attempt.state == ThumbnailAttempt::State::None) {
      return;
    }
    // A Present that will be skipped (no frame work after a boundary start)
    // must not commit a foreign thumbnail or an "unavailable" warning.
    if (!state().present_recordable()) {
      return;
    }
    if (attempt.state == ThumbnailAttempt::State::Unavailable) {
      state().note_thumbnail_unavailable(attempt.reason);
      log_error("thumbnail readback skipped: " + attempt.reason);
      return;
    }
    if (!state().record_thumbnail_rgba(attempt.width, attempt.height,
                                       attempt.rgba)) {
      log_error("thumbnail write failed");
    }
  } catch (...) {
    try {
      log_error("thumbnail commit failed (exception)");
    } catch (...) {
    }
  }
}

EGLBoolean Wrapper_eglSwapBuffers(EGLDisplay display, EGLSurface surface) {
  PFN_eglSwapBuffers next =
      g_next_eglSwapBuffers.load(std::memory_order_acquire);
  ThumbnailAttempt attempt;
  if (next != nullptr) {
    attempt = capture_swap_thumbnail_guarded(display, surface);
  }
  EGLBoolean result =
      next != nullptr ? next(display, surface) : static_cast<EGLBoolean>(0);
  if (next != nullptr && result == EGL_TRUE) {
    // The Present boundary handles wait_trigger start and cancel. When the
    // capture starts here (or a cancel was observed), this Present is not
    // recorded and any pre-swap thumbnail attempt is dropped.
    if (handle_present_boundary() == BoundaryAction::kContinue) {
      commit_thumbnail_attempt(std::move(attempt));
      record_present_guarded("eglSwapBuffers", display, surface, 0u);
    }
  }
  return result;
}

EGLBoolean Wrapper_eglSwapBuffersWithDamageKHR(EGLDisplay display,
                                               EGLSurface surface,
                                               const EGLint* rects,
                                               EGLint n_rects) {
  PFN_eglSwapBuffersWithDamageKHR next =
      g_next_eglSwapBuffersWithDamageKHR.load(std::memory_order_acquire);
  ThumbnailAttempt attempt;
  if (next != nullptr) {
    attempt = capture_swap_thumbnail_guarded(display, surface);
  }
  EGLBoolean result =
      next != nullptr ? next(display, surface, rects, n_rects)
                      : static_cast<EGLBoolean>(0);
  if (next != nullptr && result == EGL_TRUE) {
    if (handle_present_boundary() == BoundaryAction::kContinue) {
      commit_thumbnail_attempt(std::move(attempt));
      const uint32_t rect_count =
          n_rects > 0 ? static_cast<uint32_t>(n_rects) : 0u;
      record_present_guarded("eglSwapBuffersWithDamageKHR", display, surface,
                             rect_count);
    }
  }
  return result;
}

}  // namespace

/* ================================================= Android GLES layer ABI */

#if defined(__ANDROID__)
#define PERFCATTLE_GLES_EXPORT __attribute__((visibility("default")))
#else
#define PERFCATTLE_GLES_EXPORT
#endif

extern "C" PERFCATTLE_GLES_EXPORT void*
AndroidGLESLayer_Initialize(
    const void* layer_id,
    void* (*get_next_layer_proc_address)(void*, const char*)) {
  try {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_layer_id = layer_id;
    g_next_layer_proc = get_next_layer_proc_address;
  } catch (...) {
    // Layer initialization must never fail the target.
  }
  ensure_configured();
  return nullptr;
}

extern "C" PERFCATTLE_GLES_EXPORT void* AndroidGLESLayer_GetProcAddress(
    const char* name, void* next) {
  if (name == nullptr) {
    return next;
  }
  try {
    ensure_configured();
    if (!layer_enabled()) {
      return next;
    }
    if (std::strcmp(name, "glGetString") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glGetString.store(reinterpret_cast<PFN_glGetString>(next),
                               std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "eglQuerySurface") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_eglQuerySurface.store(reinterpret_cast<PFN_eglQuerySurface>(next),
                                   std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "eglGetCurrentContext") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_eglGetCurrentContext.store(
          reinterpret_cast<PFN_eglGetCurrentContext>(next),
          std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "glReadPixels") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glReadPixels.store(reinterpret_cast<PFN_glReadPixels>(next),
                                std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "glGetIntegerv") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glGetIntegerv.store(reinterpret_cast<PFN_glGetIntegerv>(next),
                                 std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "glGetError") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glGetError.store(reinterpret_cast<PFN_glGetError>(next),
                              std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "glPixelStorei") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glPixelStorei.store(reinterpret_cast<PFN_glPixelStorei>(next),
                                 std::memory_order_release);
      return next;
    }
#define PERFCATTLE_GLES_INTERCEPT(NAME, TYPE, SLOT, WRAPPER)              \
  if (std::strcmp(name, #NAME) == 0) {                                   \
    if (next == nullptr) {                                               \
      return nullptr;                                                    \
    }                                                                    \
    SLOT.store(reinterpret_cast<TYPE>(next), std::memory_order_release); \
    return reinterpret_cast<void*>(&WRAPPER);                            \
  }
    PERFCATTLE_GLES_INTERCEPT(glClear, PFN_glClear, g_next_glClear,
                              Wrapper_glClear)
    PERFCATTLE_GLES_INTERCEPT(glClearColor, PFN_glClearColor,
                              g_next_glClearColor, Wrapper_glClearColor)
    PERFCATTLE_GLES_INTERCEPT(glClearDepthf, PFN_glClearDepthf,
                              g_next_glClearDepthf, Wrapper_glClearDepthf)
    PERFCATTLE_GLES_INTERCEPT(glClearStencil, PFN_glClearStencil,
                              g_next_glClearStencil, Wrapper_glClearStencil)
    PERFCATTLE_GLES_INTERCEPT(glViewport, PFN_glViewport, g_next_glViewport,
                              Wrapper_glViewport)
    PERFCATTLE_GLES_INTERCEPT(glUseProgram, PFN_glUseProgram,
                              g_next_glUseProgram, Wrapper_glUseProgram)
    PERFCATTLE_GLES_INTERCEPT(glBindBuffer, PFN_glBindBuffer,
                              g_next_glBindBuffer, Wrapper_glBindBuffer)
    PERFCATTLE_GLES_INTERCEPT(glBindFramebuffer, PFN_glBindFramebuffer,
                              g_next_glBindFramebuffer,
                              Wrapper_glBindFramebuffer)
    PERFCATTLE_GLES_INTERCEPT(glDrawArrays, PFN_glDrawArrays,
                              g_next_glDrawArrays, Wrapper_glDrawArrays)
    PERFCATTLE_GLES_INTERCEPT(glDrawElements, PFN_glDrawElements,
                              g_next_glDrawElements, Wrapper_glDrawElements)
    PERFCATTLE_GLES_INTERCEPT(glDrawArraysInstanced, PFN_glDrawArraysInstanced,
                              g_next_glDrawArraysInstanced,
                              Wrapper_glDrawArraysInstanced)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsInstanced,
                              PFN_glDrawElementsInstanced,
                              g_next_glDrawElementsInstanced,
                              Wrapper_glDrawElementsInstanced)
#undef PERFCATTLE_GLES_INTERCEPT
    if (std::strcmp(name, "eglCreateWindowSurface") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_eglCreateWindowSurface.store(
          reinterpret_cast<PFN_eglCreateWindowSurface>(next),
          std::memory_order_release);
      return reinterpret_cast<void*>(&Wrapper_eglCreateWindowSurface);
    }
    if (std::strcmp(name, "eglCreateContext") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_eglCreateContext.store(
          reinterpret_cast<PFN_eglCreateContext>(next),
          std::memory_order_release);
      return reinterpret_cast<void*>(&Wrapper_eglCreateContext);
    }
    if (std::strcmp(name, "eglMakeCurrent") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_eglMakeCurrent.store(reinterpret_cast<PFN_eglMakeCurrent>(next),
                                  std::memory_order_release);
      return reinterpret_cast<void*>(&Wrapper_eglMakeCurrent);
    }
    if (std::strcmp(name, "eglSwapBuffers") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_eglSwapBuffers.store(reinterpret_cast<PFN_eglSwapBuffers>(next),
                                  std::memory_order_release);
      return reinterpret_cast<void*>(&Wrapper_eglSwapBuffers);
    }
    if (std::strcmp(name, "eglSwapBuffersWithDamageKHR") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_eglSwapBuffersWithDamageKHR.store(
          reinterpret_cast<PFN_eglSwapBuffersWithDamageKHR>(next),
          std::memory_order_release);
      return reinterpret_cast<void*>(&Wrapper_eglSwapBuffersWithDamageKHR);
    }
  } catch (...) {
    // Never break layer setup.
  }
  return next;
}

#ifndef PERFCATTLE_GLES_LAYER_TESTING
__attribute__((destructor)) static void perfcattle_gles_layer_fini() {
  try {
    if (state().capture_active()) {
      state().stop_capture();
      log_info(
          "PerfCattle GLES layer capture finalized incomplete on teardown");
    }
  } catch (...) {
  }
}
#endif

#ifdef PERFCATTLE_GLES_LAYER_TESTING
/* Host-test-only seam: resets all layer globals and the capture state. */
extern "C" void PerfCattleGlesLayer_ResetForTesting() {
  std::lock_guard<std::mutex> lock(g_mutex);
  g_configured = false;
  g_enabled = false;
  g_capture_dir.clear();
  g_requested_frames = 1u;
  g_capture_started = false;
  g_capture_start_failed = false;
  g_adapter_queried = false;
  g_adapter_querying = false;
  g_finished_logged = false;
  g_wait_trigger = false;
  g_wait_logged = false;
  g_trigger_seen = false;
  g_start_pending = false;
  g_cancelled = false;
  g_last_control_poll = std::chrono::steady_clock::time_point();
  g_layer_id = nullptr;
  g_next_layer_proc = nullptr;
  g_next_glGetString.store(nullptr, std::memory_order_release);
  g_next_eglQuerySurface.store(nullptr, std::memory_order_release);
  g_next_eglGetCurrentContext.store(nullptr, std::memory_order_release);
  g_next_glReadPixels.store(nullptr, std::memory_order_release);
  g_next_glGetIntegerv.store(nullptr, std::memory_order_release);
  g_next_glGetError.store(nullptr, std::memory_order_release);
  g_next_glPixelStorei.store(nullptr, std::memory_order_release);
  g_thumbnail_readback_in_progress = false;
  g_next_glClear.store(nullptr, std::memory_order_release);
  g_next_glClearColor.store(nullptr, std::memory_order_release);
  g_next_glClearDepthf.store(nullptr, std::memory_order_release);
  g_next_glClearStencil.store(nullptr, std::memory_order_release);
  g_next_glViewport.store(nullptr, std::memory_order_release);
  g_next_glUseProgram.store(nullptr, std::memory_order_release);
  g_next_glBindBuffer.store(nullptr, std::memory_order_release);
  g_next_glBindFramebuffer.store(nullptr, std::memory_order_release);
  g_next_glDrawArrays.store(nullptr, std::memory_order_release);
  g_next_glDrawElements.store(nullptr, std::memory_order_release);
  g_next_glDrawArraysInstanced.store(nullptr, std::memory_order_release);
  g_next_glDrawElementsInstanced.store(nullptr, std::memory_order_release);
  g_next_eglCreateWindowSurface.store(nullptr, std::memory_order_release);
  g_next_eglCreateContext.store(nullptr, std::memory_order_release);
  g_next_eglMakeCurrent.store(nullptr, std::memory_order_release);
  g_next_eglSwapBuffers.store(nullptr, std::memory_order_release);
  g_next_eglSwapBuffersWithDamageKHR.store(nullptr,
                                           std::memory_order_release);
  delete state_slot();
  state_slot() = new perfcattle::GlesCaptureState();
}
#endif
