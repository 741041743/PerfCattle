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

#include <algorithm>
#include <cmath>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <exception>
#include <limits>
#include <map>
#include <mutex>
#include <thread>
#include <set>
#include <string>
#include <unordered_map>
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
typedef void (*PFN_glDrawRangeElements)(GLenum, GLuint, GLuint, GLsizei,
                                        GLenum, const void*);
typedef void (*PFN_glDrawArraysInstanced)(GLenum, GLint, GLsizei, GLsizei);
typedef void (*PFN_glDrawElementsInstanced)(GLenum, GLsizei, GLenum,
                                            const void*, GLsizei);
typedef void (*PFN_glDrawElementsBaseVertex)(GLenum, GLsizei, GLenum,
                                             const void*, GLint);
typedef void (*PFN_glDrawElementsInstancedBaseVertex)(GLenum, GLsizei, GLenum,
                                                      const void*, GLsizei,
                                                      GLint);
typedef void (*PFN_glDrawArraysIndirect)(GLenum, const void*);
typedef void (*PFN_glDrawElementsIndirect)(GLenum, GLenum, const void*);
typedef void (*PFN_glEnable)(GLenum);
typedef void (*PFN_glDisable)(GLenum);
typedef void (*PFN_glBlendFunc)(GLenum, GLenum);
typedef void (*PFN_glBlendFuncSeparate)(GLenum, GLenum, GLenum, GLenum);
typedef void (*PFN_glBlendEquation)(GLenum);
typedef void (*PFN_glBlendEquationSeparate)(GLenum, GLenum);
typedef void (*PFN_glDepthMask)(GLboolean);
typedef void (*PFN_glDepthFunc)(GLenum);
typedef void (*PFN_glCullFace)(GLenum);
typedef void (*PFN_glFrontFace)(GLenum);
typedef void (*PFN_glColorMask)(GLboolean, GLboolean, GLboolean, GLboolean);
typedef void (*PFN_glStencilFunc)(GLenum, GLint, GLuint);
typedef void (*PFN_glStencilFuncSeparate)(GLenum, GLenum, GLint, GLuint);
typedef void (*PFN_glStencilOp)(GLenum, GLenum, GLenum);
typedef void (*PFN_glStencilOpSeparate)(GLenum, GLenum, GLenum, GLenum);
typedef void (*PFN_glStencilMask)(GLuint);
typedef void (*PFN_glStencilMaskSeparate)(GLenum, GLuint);
typedef void (*PFN_glScissor)(GLint, GLint, GLsizei, GLsizei);
typedef void (*PFN_glPolygonOffset)(GLfloat, GLfloat);
typedef GLuint (*PFN_glCreateShader)(GLenum);
typedef void (*PFN_glShaderSource)(GLuint, GLsizei, const GLchar* const*,
                                   const GLint*);
typedef void (*PFN_glAttachShader)(GLuint, GLuint);
typedef void (*PFN_glDetachShader)(GLuint, GLuint);
typedef void (*PFN_glLinkProgram)(GLuint);
typedef void (*PFN_glProgramBinaryOES)(GLuint, GLenum, const void*, GLint);
typedef void (*PFN_glProgramBinary)(GLuint, GLenum, const void*, GLsizei);
typedef void* (*PFN_glMapBufferRange)(GLenum, GLintptr, GLsizeiptr, GLbitfield);
typedef GLboolean (*PFN_glUnmapBuffer)(GLenum);
typedef void (*PFN_glCopyBufferSubData)(GLenum, GLenum, GLintptr, GLintptr,
                                        GLsizeiptr);
typedef void (*PFN_glGetBufferParameteriv)(GLenum, GLenum, GLint*);
typedef void (*PFN_glGenQueries)(GLsizei, GLuint*);
typedef void (*PFN_glDeleteQueries)(GLsizei, const GLuint*);
typedef void (*PFN_glBeginQuery)(GLenum, GLuint);
typedef void (*PFN_glEndQuery)(GLenum);
typedef void (*PFN_glGetQueryObjectuiv)(GLuint, GLenum, GLuint*);

#ifndef GL_EXT_DISJOINT_TIMER_QUERY_NAME
#define GL_EXT_DISJOINT_TIMER_QUERY_NAME "GL_EXT_disjoint_timer_query"
#endif
#ifndef GL_TIME_ELAPSED
#define GL_TIME_ELAPSED 0x88BF
#endif
#ifndef GL_QUERY_RESULT
#define GL_QUERY_RESULT 0x8866
#endif
#ifndef GL_QUERY_RESULT_AVAILABLE
#define GL_QUERY_RESULT_AVAILABLE 0x8867
#endif
typedef void (*PFN_glBufferData)(GLenum, GLsizeiptr, const void*, GLenum);
typedef void (*PFN_glBufferSubData)(GLenum, GLintptr, GLsizeiptr,
                                    const void*);
typedef void (*PFN_glDeleteBuffers)(GLsizei, const GLuint*);
typedef void (*PFN_glGenBuffers)(GLsizei, GLuint*);
typedef void (*PFN_glDeleteVertexArrays)(GLsizei, const GLuint*);
typedef void (*PFN_glBindVertexArray)(GLuint);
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
std::atomic<PFN_glDrawRangeElements> g_next_glDrawRangeElements{nullptr};
std::atomic<PFN_glDrawArraysInstanced> g_next_glDrawArraysInstanced{nullptr};
std::atomic<PFN_glDrawElementsInstanced> g_next_glDrawElementsInstanced{nullptr};
std::atomic<PFN_glDrawElementsBaseVertex> g_next_glDrawElementsBaseVertex{nullptr};
std::atomic<PFN_glDrawElementsBaseVertex> g_next_glDrawElementsBaseVertexEXT{nullptr};
std::atomic<PFN_glDrawElementsBaseVertex> g_next_glDrawElementsBaseVertexOES{nullptr};
std::atomic<PFN_glDrawElementsInstancedBaseVertex>
    g_next_glDrawElementsInstancedBaseVertex{nullptr};
std::atomic<PFN_glDrawElementsInstancedBaseVertex>
    g_next_glDrawElementsInstancedBaseVertexEXT{nullptr};
std::atomic<PFN_glDrawElementsInstancedBaseVertex>
    g_next_glDrawElementsInstancedBaseVertexOES{nullptr};
std::atomic<PFN_glDrawArraysIndirect> g_next_glDrawArraysIndirect{nullptr};
std::atomic<PFN_glDrawElementsIndirect> g_next_glDrawElementsIndirect{nullptr};
std::atomic<PFN_glEnable> g_next_glEnable{nullptr};
std::atomic<PFN_glDisable> g_next_glDisable{nullptr};
std::atomic<PFN_glBlendFunc> g_next_glBlendFunc{nullptr};
std::atomic<PFN_glBlendFuncSeparate> g_next_glBlendFuncSeparate{nullptr};
std::atomic<PFN_glBlendEquation> g_next_glBlendEquation{nullptr};
std::atomic<PFN_glBlendEquationSeparate> g_next_glBlendEquationSeparate{nullptr};
std::atomic<PFN_glDepthMask> g_next_glDepthMask{nullptr};
std::atomic<PFN_glDepthFunc> g_next_glDepthFunc{nullptr};
std::atomic<PFN_glCullFace> g_next_glCullFace{nullptr};
std::atomic<PFN_glFrontFace> g_next_glFrontFace{nullptr};
std::atomic<PFN_glColorMask> g_next_glColorMask{nullptr};
std::atomic<PFN_glStencilFunc> g_next_glStencilFunc{nullptr};
std::atomic<PFN_glStencilFuncSeparate> g_next_glStencilFuncSeparate{nullptr};
std::atomic<PFN_glStencilOp> g_next_glStencilOp{nullptr};
std::atomic<PFN_glStencilOpSeparate> g_next_glStencilOpSeparate{nullptr};
std::atomic<PFN_glStencilMask> g_next_glStencilMask{nullptr};
std::atomic<PFN_glStencilMaskSeparate> g_next_glStencilMaskSeparate{nullptr};
std::atomic<PFN_glScissor> g_next_glScissor{nullptr};
std::atomic<PFN_glPolygonOffset> g_next_glPolygonOffset{nullptr};
std::atomic<PFN_glCreateShader> g_next_glCreateShader{nullptr};
std::atomic<PFN_glShaderSource> g_next_glShaderSource{nullptr};
std::atomic<PFN_glAttachShader> g_next_glAttachShader{nullptr};
std::atomic<PFN_glDetachShader> g_next_glDetachShader{nullptr};
std::atomic<PFN_glLinkProgram> g_next_glLinkProgram{nullptr};
std::atomic<PFN_glProgramBinaryOES> g_next_glProgramBinaryOES{nullptr};
std::atomic<PFN_glProgramBinary> g_next_glProgramBinary{nullptr};
std::atomic<PFN_glMapBufferRange> g_next_glMapBufferRange{nullptr};
std::atomic<PFN_glUnmapBuffer> g_next_glUnmapBuffer{nullptr};
std::atomic<PFN_glCopyBufferSubData> g_next_glCopyBufferSubData{nullptr};
std::atomic<PFN_glGenQueries> g_next_glGenQueries{nullptr};
std::atomic<PFN_glDeleteQueries> g_next_glDeleteQueries{nullptr};
std::atomic<PFN_glBeginQuery> g_next_glBeginQuery{nullptr};
std::atomic<PFN_glEndQuery> g_next_glEndQuery{nullptr};
std::atomic<PFN_glGetQueryObjectuiv> g_next_glGetQueryObjectuiv{nullptr};
std::atomic<PFN_glBufferData> g_next_glBufferData{nullptr};
std::atomic<PFN_glBufferSubData> g_next_glBufferSubData{nullptr};
std::atomic<PFN_glDeleteBuffers> g_next_glDeleteBuffers{nullptr};
std::atomic<PFN_glGenBuffers> g_next_glGenBuffers{nullptr};
std::atomic<PFN_glDeleteVertexArrays> g_next_glDeleteVertexArrays{nullptr};
std::atomic<PFN_glBindVertexArray> g_next_glBindVertexArray{nullptr};
std::unordered_map<GLuint, GLenum> g_shader_types;
std::unordered_map<GLuint, std::set<GLuint>> g_program_shaders;

std::atomic<PFN_glGetBufferParameteriv> g_next_glGetBufferParameteriv{nullptr};
using PFN_glGetVertexAttribiv = void (*)(GLuint, GLenum, GLint*);
std::atomic<PFN_glGetVertexAttribiv> g_next_glGetVertexAttribiv{nullptr};
using PFN_glGetVertexAttribPointerv = void (*)(GLuint, GLenum, void**);
std::atomic<PFN_glGetVertexAttribPointerv> g_next_glGetVertexAttribPointerv{nullptr};
using PFN_glVertexAttribPointer = void (*)(GLuint, GLint, GLenum, GLboolean, GLsizei, const void*);
std::atomic<PFN_glVertexAttribPointer> g_next_glVertexAttribPointer{nullptr};
using PFN_glVertexAttribIPointer = void (*)(GLuint, GLint, GLenum, GLsizei, const void*);
std::atomic<PFN_glVertexAttribIPointer> g_next_glVertexAttribIPointer{nullptr};
using PFN_glVertexAttribDivisor = void (*)(GLuint, GLuint);
std::atomic<PFN_glVertexAttribDivisor> g_next_glVertexAttribDivisor{nullptr};
using PFN_glEnableVertexAttribArray = void (*)(GLuint);
std::atomic<PFN_glEnableVertexAttribArray> g_next_glEnableVertexAttribArray{nullptr};
using PFN_glDisableVertexAttribArray = void (*)(GLuint);
std::atomic<PFN_glDisableVertexAttribArray> g_next_glDisableVertexAttribArray{nullptr};
using PFN_eglDestroyContext = EGLBoolean (*)(EGLDisplay, EGLContext);
std::atomic<PFN_eglDestroyContext> g_next_eglDestroyContext{nullptr};
using PFN_glGetIntegeri_v = void (*)(GLenum, GLuint, GLint*);
std::atomic<PFN_glGetIntegeri_v> g_next_glGetIntegeri_v{nullptr};
using PFN_glGetInteger64i_v = void (*)(GLenum, GLuint, int64_t*);
std::atomic<PFN_glGetInteger64i_v> g_next_glGetInteger64i_v{nullptr};
using PFN_glGetProgramiv = void (*)(GLuint, GLenum, GLint*);
std::atomic<PFN_glGetProgramiv> g_next_glGetProgramiv{nullptr};
using PFN_glGetActiveAttrib = void (*)(GLuint, GLuint, GLsizei, GLsizei*, GLint*, GLenum*, GLchar*);
std::atomic<PFN_glGetActiveAttrib> g_next_glGetActiveAttrib{nullptr};
using PFN_glGetAttribLocation = GLint (*)(GLuint, const GLchar*);
std::atomic<PFN_glGetAttribLocation> g_next_glGetAttribLocation{nullptr};
using Recorder = perfcattle::GlesCaptureState;
// GL buffer names belong to an EGL share group; VAOs belong to one context.
thread_local uint32_t g_buffer_group = 0;
std::map<uint32_t, uint32_t> g_share_groups;
uint64_t buffer_key(GLuint name) {
  return 0x5000000000000000ull | (uint64_t(g_buffer_group) << 32) | name;
}
std::atomic<size_t> g_preview_count{0};
std::atomic<size_t> g_preview_bytes{0};

/* -------- GL_EXT_disjoint_timer_query per-draw GPU timing (optional) -----
 * Enabled with debug.perfcattle.gpu_timing. The layer opens one timer query
 * around every draw it records while a capture is active, recycles the
 * results asynchronously at swap time (results are typically available one
 * frame later) and writes them as "gpu_timings" events whose results map draw
 * event indices to GPU execution times in nanoseconds. Queries are skipped
 * while the app has its own TIME_ELAPSED query open (same target cannot
 * nest), and everything is best-effort: any failure disables timing for the
 * process without disturbing the target. */
bool g_gpu_timing_enabled = false;   /* debug.perfcattle.gpu_timing */
bool g_timer_extension_ok = false;   /* extension seen on the driver */
bool g_app_timer_active = false;     /* app's own TIME_ELAPSED query open */
std::vector<GLuint> g_timing_query_pool;
size_t g_timing_query_next = 0;
struct PendingTiming {
  GLuint query;
  uint32_t event_index;
  uint32_t frame;
};
std::deque<PendingTiming> g_pending_timings;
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
    g_gpu_timing_enabled =
        parse_truthy_property(read_android_property("debug.perfcattle.gpu_timing"));
    g_enabled = !g_capture_dir.empty();
    if (g_enabled) {
      state().set_capture_directory(g_capture_dir);
      log_info(std::string("PerfCattle GLES layer enabled: dir=") +
               g_capture_dir + " frames=" +
               std::to_string(g_requested_frames) +
               " wait_trigger=" + (g_wait_trigger ? "1" : "0") +
               " gpu_timing=" + (g_gpu_timing_enabled ? "1" : "0"));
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

template <typename Fn>
Fn load_or_resolve_proc(std::atomic<Fn>& slot, const char* name);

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
      const std::string extensions = gl_string(fn, GL_EXTENSIONS);
      if (extensions.find(GL_EXT_DISJOINT_TIMER_QUERY_NAME) !=
          std::string::npos) {
        std::lock_guard<std::mutex> lock(g_mutex);
        g_timer_extension_ok = true;
      }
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
constexpr uint64_t kTagFramebuffer = 0x6000000000000000ull;
constexpr uint64_t kTagShader = 0x7000000000000000ull;
constexpr uint32_t kGlDrawIndirectBuffer = 0x8F3Fu;
constexpr size_t kMaxShaderSourceBytes = 131072u;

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

const char* shader_stage_name(GLenum type) {
  switch (type) {
    case 0x8B31u: return "GL_VERTEX_SHADER";
    case 0x8B30u: return "GL_FRAGMENT_SHADER";
    case 0x8D65u: return "GL_COMPUTE_SHADER";
    case 0x8DD9u: return "GL_GEOMETRY_SHADER";
    case 0x8D66u: return "GL_TESS_CONTROL_SHADER";
    case 0x8D67u: return "GL_TESS_EVALUATION_SHADER";
    default: return "GL_UNKNOWN_SHADER";
  }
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

uint32_t register_program_linked(GLuint program) {
  if (program == 0u) {
    return 0u;
  }
  std::vector<GLuint> shader_names;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    const auto it = g_program_shaders.find(program);
    if (it != g_program_shaders.end()) {
      shader_names.assign(it->second.begin(), it->second.end());
    }
  }
  nlohmann::json shaders = nlohmann::json::array();
  for (GLuint shader : shader_names) {
    const uint64_t shader_key = kTagShader | static_cast<uint64_t>(shader);
    nlohmann::json entry = nlohmann::json::object();
    entry["gl_name"] = shader;
    entry["resource"] = state().find_resource(shader_key);
    GLenum type = 0u;
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      const auto type_it = g_shader_types.find(shader);
      if (type_it != g_shader_types.end()) {
        type = type_it->second;
      }
    }
    entry["stage"] = shader_stage_name(type);
    shaders.push_back(entry);
  }
  perfcattle::ResourceRecord record;
  record.kind = "program";
  record.name = "program_" + std::to_string(program);
  record.details = {{"gl_name", program}, {"shaders", shaders}};
  const uint64_t key = kTagProgram | static_cast<uint64_t>(program);
  return state().register_or_update_resource(key, record);
}

void register_shader_source(GLuint shader, const std::string& source,
                            size_t full_bytes, bool truncated) {
  if (shader == 0u) {
    return;
  }
  GLenum type = 0u;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    const auto it = g_shader_types.find(shader);
    if (it != g_shader_types.end()) {
      type = it->second;
    }
  }
  perfcattle::ResourceRecord record;
  record.kind = "shader";
  record.name = "shader_" + std::to_string(shader);
  record.length = static_cast<uint64_t>(full_bytes);
  record.details = {
      {"gl_name", shader},
      {"stage", shader_stage_name(type)},
      {"source", source},
      {"source_bytes", static_cast<uint64_t>(full_bytes)},
      {"source_truncated", truncated},
  };
  const uint64_t key = kTagShader | static_cast<uint64_t>(shader);
  (void)state().register_or_update_resource(key, record);
}

uint32_t register_buffer(GLuint buffer, GLenum target = 0u) {
  if (buffer == 0u) {
    return 0u;
  }
  const uint64_t key = buffer_key(buffer);
  const uint32_t existing = state().find_resource(key);
  if (existing != 0u) {
    return existing;
  }
  perfcattle::ResourceRecord record;
  record.kind = "buffer";
  record.name = "buffer_" + std::to_string(buffer);
  record.details = {{"gl_name", buffer}, {"target", target}};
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
                          buffer == 0u ? 0u : register_buffer(buffer, target));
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

/* --------------------------------------------------- per-draw GPU timing */

PFN_glGetQueryObjectuiv resolve_gl_get_query_objectuiv() {
  PFN_glGetQueryObjectuiv get =
      g_next_glGetQueryObjectuiv.load(std::memory_order_acquire);
  if (get == nullptr) {
    get = reinterpret_cast<PFN_glGetQueryObjectuiv>(
        const_cast<void*>(resolve_next_proc("glGetQueryObjectuiv")));
    if (get != nullptr) {
      g_next_glGetQueryObjectuiv.store(get, std::memory_order_release);
    }
  }
  return get;
}

/* Opens one TIME_ELAPSED query around the next draw. Returns 0 when timing
 * is disabled, the driver lacks the extension, the app holds its own
 * TIME_ELAPSED query (same target cannot nest) or no capture is active. */
GLuint gpu_timing_begin() {
  if (!g_gpu_timing_enabled || !g_timer_extension_ok) {
    return 0u;
  }
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (g_app_timer_active) {
      return 0u;
    }
  }
  if (!tracking_enabled() || !state().capture_active()) {
    return 0u;
  }
  PFN_glGenQueries gen =
      load_or_resolve_proc(g_next_glGenQueries, "glGenQueries");
  PFN_glBeginQuery begin =
      load_or_resolve_proc(g_next_glBeginQuery, "glBeginQuery");
  if (gen == nullptr || begin == nullptr) {
    return 0u;
  }
  GLuint query = 0u;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (g_timing_query_next >= g_timing_query_pool.size()) {
      const GLsizei batch = 512;
      std::vector<GLuint> ids(static_cast<size_t>(batch), 0u);
      gen(batch, ids.data());
      for (GLuint id : ids) {
        if (id != 0u) {
          g_timing_query_pool.push_back(id);
        }
      }
      if (g_timing_query_pool.empty()) {
        // Driver refuses query allocation: stop trying for this process.
        g_timer_extension_ok = false;
        return 0u;
      }
    }
    query = g_timing_query_pool[g_timing_query_next++];
  }
  begin(GL_TIME_ELAPSED, query);
  return query;
}

void gpu_timing_end(GLuint query) {
  if (query == 0u) {
    return;
  }
  PFN_glEndQuery end = load_or_resolve_proc(g_next_glEndQuery, "glEndQuery");
  if (end != nullptr) {
    end(GL_TIME_ELAPSED);
  }
}

void gpu_timing_attach(GLuint query, int32_t event_index) {
  if (query == 0u || event_index < 0) {
    return;
  }
  const uint32_t frame = state().current_frame_index();
  std::lock_guard<std::mutex> lock(g_mutex);
  g_pending_timings.push_back(
      PendingTiming{query, static_cast<uint32_t>(event_index), frame});
}

/* Drains completed timer queries and writes them as gpu_timings events
 * grouped by frame. Non-blocking during normal swaps; ``wait_ms`` > 0 (used
 * on the capture-completing swap) briefly waits so the final frame's GPU
 * times are not lost. */
void poll_gpu_timings(int wait_ms) {
  if (!g_gpu_timing_enabled || !g_timer_extension_ok) {
    return;
  }
  PFN_glGetQueryObjectuiv get = resolve_gl_get_query_objectuiv();
  if (get == nullptr) {
    return;
  }
  PFN_glDeleteQueries del =
      load_or_resolve_proc(g_next_glDeleteQueries, "glDeleteQueries");
  const auto deadline =
      std::chrono::steady_clock::now() + std::chrono::milliseconds(wait_ms);
  for (;;) {
    std::map<uint32_t, std::vector<std::pair<uint32_t, uint64_t>>>
        results_by_frame;
    bool all_resolved = true;
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      std::deque<PendingTiming> keep;
      for (const PendingTiming& slot : g_pending_timings) {
        GLuint available = 0u;
        get(slot.query, GL_QUERY_RESULT_AVAILABLE, &available);
        if (available != 0u) {
          GLuint value = 0u;
          get(slot.query, GL_QUERY_RESULT, &value);
          results_by_frame[slot.frame].emplace_back(slot.event_index, value);
          if (del != nullptr) {
            del(1, &slot.query);
          }
        } else {
          keep.push_back(slot);
          all_resolved = false;
        }
      }
      g_pending_timings.swap(keep);
    }
    for (const auto& entry : results_by_frame) {
      uint64_t total = 0u;
      for (const auto& row : entry.second) {
        total += row.second;
      }
      try {
        if (state().capture_active()) {
          state().record_timings(entry.first, total, entry.second);
        }
      } catch (...) {
        log_error("gpu timings recording failed");
      }
    }
    if (all_resolved || wait_ms <= 0) {
      break;
    }
    if (std::chrono::steady_clock::now() >= deadline) {
      break;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
  }
}

/* App query tracking: same-target timer queries cannot nest, so when the app
 * opens its own TIME_ELAPSED query our per-draw queries pause until it
 * closes. */
void Wrapper_glBeginQuery(GLenum target, GLuint id) {
  PFN_glBeginQuery next = g_next_glBeginQuery.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(target, id);
  }
  try {
    if (static_cast<uint32_t>(target) == GL_TIME_ELAPSED && id != 0u) {
      std::lock_guard<std::mutex> lock(g_mutex);
      g_app_timer_active = true;
    }
  } catch (...) {
    log_error("glBeginQuery tracking failed");
  }
}

void Wrapper_glEndQuery(GLenum target) {
  if (static_cast<uint32_t>(target) == GL_TIME_ELAPSED) {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_app_timer_active = false;
  }
  PFN_glEndQuery next = g_next_glEndQuery.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(target);
  }
}

#include "draw_geometry.inc"

int32_t record_draw_arrays_guarded(const char* name, GLenum mode, GLint first,
                                   GLsizei count, GLsizei instance_count,
                                   bool instanced) {
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      capture_geometry(count, first, 0, 0, 0);
      return state().record_draw_arrays(
          name, static_cast<uint32_t>(mode), static_cast<int32_t>(first),
          static_cast<int32_t>(count), static_cast<int32_t>(instance_count),
          instanced);
    }
  } catch (...) {
    log_error("draw array recording failed");
  }
  return -1;
}

int32_t record_draw_elements_guarded(const char* name, GLenum mode,
                                     GLsizei count, GLenum type,
                                     const void* indices,
                                     GLsizei instance_count, bool instanced,
                                     GLint base_vertex = 0) {
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      capture_geometry(count, 0, type, reinterpret_cast<uintptr_t>(indices), base_vertex);
      return state().record_draw_elements(
          name, static_cast<uint32_t>(mode), static_cast<int32_t>(count),
          static_cast<uint32_t>(type),
          static_cast<uint64_t>(reinterpret_cast<uintptr_t>(indices)),
          static_cast<int32_t>(instance_count), instanced,
          static_cast<int32_t>(base_vertex));
    }
  } catch (...) {
    log_error("draw element recording failed");
  }
  return -1;
}

void Wrapper_glDrawArrays(GLenum mode, GLint first, GLsizei count) {
  PFN_glDrawArrays next = g_next_glDrawArrays.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, first, count);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index =
      record_draw_arrays_guarded("glDrawArrays", mode, first, count, 1, false);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElements(GLenum mode, GLsizei count, GLenum type,
                            const void* indices) {
  PFN_glDrawElements next =
      g_next_glDrawElements.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElements", mode, count, type, indices, 1, false);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawRangeElements(GLenum mode, GLuint start, GLuint end,
                                 GLsizei count, GLenum type,
                                 const void* indices) {
  PFN_glDrawRangeElements next =
      g_next_glDrawRangeElements.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) next(mode, start, end, count, type, indices);
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawRangeElements", mode, count, type, indices, 1, false);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawArraysInstanced(GLenum mode, GLint first, GLsizei count,
                                   GLsizei instance_count) {
  PFN_glDrawArraysInstanced next =
      g_next_glDrawArraysInstanced.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, first, count, instance_count);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_arrays_guarded(
      "glDrawArraysInstanced", mode, first, count, instance_count, true);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsInstanced(GLenum mode, GLsizei count, GLenum type,
                                     const void* indices,
                                     GLsizei instance_count) {
  PFN_glDrawElementsInstanced next =
      g_next_glDrawElementsInstanced.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices, instance_count);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElementsInstanced", mode, count, type, indices, instance_count,
      true);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsBaseVertex(GLenum mode, GLsizei count, GLenum type,
                                      const void* indices, GLint base_vertex) {
  PFN_glDrawElementsBaseVertex next =
      g_next_glDrawElementsBaseVertex.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices, base_vertex);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElementsBaseVertex", mode, count, type, indices, 1, false,
      base_vertex);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsBaseVertexEXT(GLenum mode, GLsizei count,
                                         GLenum type, const void* indices,
                                         GLint base_vertex) {
  PFN_glDrawElementsBaseVertex next =
      g_next_glDrawElementsBaseVertexEXT.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices, base_vertex);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElementsBaseVertexEXT", mode, count, type, indices, 1, false,
      base_vertex);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsBaseVertexOES(GLenum mode, GLsizei count,
                                         GLenum type, const void* indices,
                                         GLint base_vertex) {
  PFN_glDrawElementsBaseVertex next =
      g_next_glDrawElementsBaseVertexOES.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices, base_vertex);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElementsBaseVertexOES", mode, count, type, indices, 1, false,
      base_vertex);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsInstancedBaseVertex(GLenum mode, GLsizei count,
                                               GLenum type,
                                               const void* indices,
                                               GLsizei instance_count,
                                               GLint base_vertex) {
  PFN_glDrawElementsInstancedBaseVertex next =
      g_next_glDrawElementsInstancedBaseVertex.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices, instance_count, base_vertex);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElementsInstancedBaseVertex", mode, count, type, indices,
      instance_count, true, base_vertex);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsInstancedBaseVertexEXT(GLenum mode, GLsizei count,
                                                  GLenum type,
                                                  const void* indices,
                                                  GLsizei instance_count,
                                                  GLint base_vertex) {
  PFN_glDrawElementsInstancedBaseVertex next =
      g_next_glDrawElementsInstancedBaseVertexEXT.load(
          std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices, instance_count, base_vertex);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElementsInstancedBaseVertexEXT", mode, count, type, indices,
      instance_count, true, base_vertex);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsInstancedBaseVertexOES(GLenum mode, GLsizei count,
                                                  GLenum type,
                                                  const void* indices,
                                                  GLsizei instance_count,
                                                  GLint base_vertex) {
  PFN_glDrawElementsInstancedBaseVertex next =
      g_next_glDrawElementsInstancedBaseVertexOES.load(
          std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) {
    next(mode, count, type, indices, instance_count, base_vertex);
  }
  gpu_timing_end(timing_query);
  const int32_t event_index = record_draw_elements_guarded(
      "glDrawElementsInstancedBaseVertexOES", mode, count, type, indices,
      instance_count, true, base_vertex);
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glEnable(GLenum capability) {
  PFN_glEnable next = g_next_glEnable.load(std::memory_order_acquire);
  if (next != nullptr) next(capability);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_capability(static_cast<uint32_t>(capability), true);
    }
  } catch (...) { log_error("glEnable recording failed"); }
}

void Wrapper_glDisable(GLenum capability) {
  PFN_glDisable next = g_next_glDisable.load(std::memory_order_acquire);
  if (next != nullptr) next(capability);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_capability(static_cast<uint32_t>(capability), false);
    }
  } catch (...) { log_error("glDisable recording failed"); }
}

void Wrapper_glBlendFunc(GLenum source, GLenum destination) {
  PFN_glBlendFunc next = g_next_glBlendFunc.load(std::memory_order_acquire);
  if (next != nullptr) next(source, destination);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_blend_func(static_cast<uint32_t>(source),
                             static_cast<uint32_t>(destination),
                             static_cast<uint32_t>(source),
                             static_cast<uint32_t>(destination));
    }
  } catch (...) { log_error("glBlendFunc recording failed"); }
}

void Wrapper_glBlendFuncSeparate(GLenum src_rgb, GLenum dst_rgb,
                                 GLenum src_alpha, GLenum dst_alpha) {
  PFN_glBlendFuncSeparate next =
      g_next_glBlendFuncSeparate.load(std::memory_order_acquire);
  if (next != nullptr) next(src_rgb, dst_rgb, src_alpha, dst_alpha);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_blend_func(static_cast<uint32_t>(src_rgb),
                             static_cast<uint32_t>(dst_rgb),
                             static_cast<uint32_t>(src_alpha),
                             static_cast<uint32_t>(dst_alpha));
    }
  } catch (...) { log_error("glBlendFuncSeparate recording failed"); }
}

void Wrapper_glBlendEquation(GLenum mode) {
  PFN_glBlendEquation next =
      g_next_glBlendEquation.load(std::memory_order_acquire);
  if (next != nullptr) next(mode);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_blend_equation(static_cast<uint32_t>(mode),
                                 static_cast<uint32_t>(mode));
    }
  } catch (...) { log_error("glBlendEquation recording failed"); }
}

void Wrapper_glBlendEquationSeparate(GLenum mode_rgb, GLenum mode_alpha) {
  PFN_glBlendEquationSeparate next =
      g_next_glBlendEquationSeparate.load(std::memory_order_acquire);
  if (next != nullptr) next(mode_rgb, mode_alpha);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_blend_equation(static_cast<uint32_t>(mode_rgb),
                                 static_cast<uint32_t>(mode_alpha));
    }
  } catch (...) { log_error("glBlendEquationSeparate recording failed"); }
}

void Wrapper_glDepthMask(GLboolean flag) {
  PFN_glDepthMask next = g_next_glDepthMask.load(std::memory_order_acquire);
  if (next != nullptr) next(flag);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) state().set_depth_mask(flag != 0);
  } catch (...) { log_error("glDepthMask recording failed"); }
}

void Wrapper_glDepthFunc(GLenum func) {
  PFN_glDepthFunc next = g_next_glDepthFunc.load(std::memory_order_acquire);
  if (next != nullptr) next(func);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) state().set_depth_func(static_cast<uint32_t>(func));
  } catch (...) { log_error("glDepthFunc recording failed"); }
}

void Wrapper_glCullFace(GLenum mode) {
  PFN_glCullFace next = g_next_glCullFace.load(std::memory_order_acquire);
  if (next != nullptr) next(mode);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) state().set_cull_face(static_cast<uint32_t>(mode));
  } catch (...) { log_error("glCullFace recording failed"); }
}

void Wrapper_glFrontFace(GLenum mode) {
  PFN_glFrontFace next = g_next_glFrontFace.load(std::memory_order_acquire);
  if (next != nullptr) next(mode);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) state().set_front_face(static_cast<uint32_t>(mode));
  } catch (...) { log_error("glFrontFace recording failed"); }
}

void Wrapper_glColorMask(GLboolean red, GLboolean green, GLboolean blue,
                         GLboolean alpha) {
  PFN_glColorMask next = g_next_glColorMask.load(std::memory_order_acquire);
  if (next != nullptr) next(red, green, blue, alpha);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) state().set_color_mask(red != 0, green != 0, blue != 0, alpha != 0);
  } catch (...) { log_error("glColorMask recording failed"); }
}

void Wrapper_glStencilFunc(GLenum func, GLint ref, GLuint mask) {
  PFN_glStencilFunc next = g_next_glStencilFunc.load(std::memory_order_acquire);
  if (next != nullptr) next(func, ref, mask);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_stencil_func(0x0408u, static_cast<uint32_t>(func),
                               static_cast<int32_t>(ref), static_cast<uint32_t>(mask));
    }
  } catch (...) { log_error("glStencilFunc recording failed"); }
}

void Wrapper_glStencilFuncSeparate(GLenum face, GLenum func, GLint ref,
                                   GLuint mask) {
  PFN_glStencilFuncSeparate next =
      g_next_glStencilFuncSeparate.load(std::memory_order_acquire);
  if (next != nullptr) next(face, func, ref, mask);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_stencil_func(static_cast<uint32_t>(face), static_cast<uint32_t>(func),
                               static_cast<int32_t>(ref), static_cast<uint32_t>(mask));
    }
  } catch (...) { log_error("glStencilFuncSeparate recording failed"); }
}

void Wrapper_glStencilOp(GLenum fail, GLenum zfail, GLenum zpass) {
  PFN_glStencilOp next = g_next_glStencilOp.load(std::memory_order_acquire);
  if (next != nullptr) next(fail, zfail, zpass);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_stencil_op(0x0408u, static_cast<uint32_t>(fail),
                             static_cast<uint32_t>(zfail), static_cast<uint32_t>(zpass));
    }
  } catch (...) { log_error("glStencilOp recording failed"); }
}

void Wrapper_glStencilOpSeparate(GLenum face, GLenum fail, GLenum zfail,
                                 GLenum zpass) {
  PFN_glStencilOpSeparate next =
      g_next_glStencilOpSeparate.load(std::memory_order_acquire);
  if (next != nullptr) next(face, fail, zfail, zpass);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_stencil_op(static_cast<uint32_t>(face), static_cast<uint32_t>(fail),
                             static_cast<uint32_t>(zfail), static_cast<uint32_t>(zpass));
    }
  } catch (...) { log_error("glStencilOpSeparate recording failed"); }
}

void Wrapper_glStencilMask(GLuint mask) {
  PFN_glStencilMask next = g_next_glStencilMask.load(std::memory_order_acquire);
  if (next != nullptr) next(mask);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) state().set_stencil_mask(0x0408u, static_cast<uint32_t>(mask));
  } catch (...) { log_error("glStencilMask recording failed"); }
}

void Wrapper_glStencilMaskSeparate(GLenum face, GLuint mask) {
  PFN_glStencilMaskSeparate next =
      g_next_glStencilMaskSeparate.load(std::memory_order_acquire);
  if (next != nullptr) next(face, mask);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_stencil_mask(static_cast<uint32_t>(face), static_cast<uint32_t>(mask));
    }
  } catch (...) { log_error("glStencilMaskSeparate recording failed"); }
}

void Wrapper_glScissor(GLint x, GLint y, GLsizei width, GLsizei height) {
  PFN_glScissor next = g_next_glScissor.load(std::memory_order_acquire);
  if (next != nullptr) next(x, y, width, height);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      state().set_scissor(static_cast<int32_t>(x), static_cast<int32_t>(y),
                          static_cast<int32_t>(width), static_cast<int32_t>(height));
    }
  } catch (...) { log_error("glScissor recording failed"); }
}

void Wrapper_glPolygonOffset(GLfloat factor, GLfloat units) {
  PFN_glPolygonOffset next = g_next_glPolygonOffset.load(std::memory_order_acquire);
  if (next != nullptr) next(factor, units);
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) state().set_polygon_offset(factor, units);
  } catch (...) { log_error("glPolygonOffset recording failed"); }
}

void Wrapper_glDrawArraysIndirect(GLenum mode, const void* indirect) {
  PFN_glDrawArraysIndirect next =
      g_next_glDrawArraysIndirect.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) next(mode, indirect);
  gpu_timing_end(timing_query);
  int32_t event_index = -1;
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      capture_geometry(0, 0, 0, reinterpret_cast<uintptr_t>(indirect), 0, true);
      event_index = state().record_draw_arrays_indirect(
          "glDrawArraysIndirect", static_cast<uint32_t>(mode),
          static_cast<uint64_t>(reinterpret_cast<uintptr_t>(indirect)));
    }
  } catch (...) { log_error("glDrawArraysIndirect recording failed"); }
  gpu_timing_attach(timing_query, event_index);
}

void Wrapper_glDrawElementsIndirect(GLenum mode, GLenum type,
                                    const void* indirect) {
  PFN_glDrawElementsIndirect next =
      g_next_glDrawElementsIndirect.load(std::memory_order_acquire);
  const GLuint timing_query = gpu_timing_begin();
  if (next != nullptr) next(mode, type, indirect);
  gpu_timing_end(timing_query);
  int32_t event_index = -1;
  try {
    ensure_capture_started(true);
    if (tracking_enabled()) {
      capture_geometry(0, 0, type, reinterpret_cast<uintptr_t>(indirect), 0, true);
      event_index = state().record_draw_elements_indirect(
          "glDrawElementsIndirect", static_cast<uint32_t>(mode),
          static_cast<uint32_t>(type),
          static_cast<uint64_t>(reinterpret_cast<uintptr_t>(indirect)));
    }
  } catch (...) { log_error("glDrawElementsIndirect recording failed"); }
  gpu_timing_attach(timing_query, event_index);
}

EGLBoolean Wrapper_eglDestroyContext(EGLDisplay display, EGLContext context) {
  auto result = g_next_eglDestroyContext.load()(display, context);
  try {
    if (result && context && tracking_enabled()) {
      auto key = kTagContext | handle_key(context);
      auto id = state().find_resource(key);
      state().delete_resource(key);
      std::lock_guard<std::mutex> lock(g_mutex);
      g_share_groups.erase(id);
    }
  } catch (...) { log_error("eglDestroyContext recording failed"); }
  return result;
}

void track_layout(GLuint slot, GLint size, GLenum type, GLboolean normalized,
                  GLsizei stride, const void* ptr, bool integer) {
  try {
    if (!tracking_enabled() || size < 1 || size > 4 || stride < 0) return;
    Recorder::Attribute a;
    a.type = type;
    a.components = size;
    a.stride = stride;
    a.offset = reinterpret_cast<uintptr_t>(ptr);
    a.normalized = normalized;
    a.integer = integer;
    state().update_attribute(slot, a, Recorder::Field::Layout);
  } catch (...) { log_error("vertex layout tracking failed"); }
}

void Wrapper_glVertexAttribPointer(GLuint slot, GLint size, GLenum type, GLboolean norm,
                                   GLsizei stride, const void* ptr) {
  g_next_glVertexAttribPointer.load()(slot, size, type, norm, stride, ptr);
  track_layout(slot, size, type, norm, stride, ptr, false);
}
void Wrapper_glVertexAttribIPointer(GLuint slot, GLint size, GLenum type, GLsizei stride, const void* ptr) {
  g_next_glVertexAttribIPointer.load()(slot, size, type, stride, ptr);
  track_layout(slot, size, type, 0, stride, ptr, true);
}
void Wrapper_glVertexAttribDivisor(GLuint slot, GLuint divisor) {
  g_next_glVertexAttribDivisor.load()(slot, divisor);
  try {
    Recorder::Attribute a;
    a.divisor = divisor;
    if (tracking_enabled()) state().update_attribute(slot, a, Recorder::Field::Divisor);
  } catch (...) { log_error("divisor tracking failed"); }
}
void track_enabled(GLuint slot, bool enabled) {
  try {
    Recorder::Attribute a;
    a.enabled = enabled;
    if (tracking_enabled()) state().update_attribute(slot, a, Recorder::Field::Enabled);
  } catch (...) { log_error("vertex enable tracking failed"); }
}
void Wrapper_glEnableVertexAttribArray(GLuint slot) {
  g_next_glEnableVertexAttribArray.load()(slot);
  track_enabled(slot, true);
}
void Wrapper_glDisableVertexAttribArray(GLuint slot) {
  g_next_glDisableVertexAttribArray.load()(slot);
  track_enabled(slot, false);
}

void Wrapper_glDeleteBuffers(GLsizei count, const GLuint* buffers) {
  PFN_glDeleteBuffers next = g_next_glDeleteBuffers.load(std::memory_order_acquire);
  if (next != nullptr) next(count, buffers);
  try {
    if (tracking_enabled() && buffers != nullptr && count > 0) {
      for (GLsizei i = 0; i < count; ++i) {
        if (buffers[i] != 0u) {
          state().delete_resource(buffer_key(buffers[i]));
        }
      }
    }
  } catch (...) { log_error("glDeleteBuffers recording failed"); }
}

void Wrapper_glGenBuffers(GLsizei count, GLuint* buffers) {
  PFN_glGenBuffers next = g_next_glGenBuffers.load(std::memory_order_acquire);
  if (next != nullptr) next(count, buffers);
  try {
    if (tracking_enabled() && buffers != nullptr && count > 0) {
      for (GLsizei i = 0; i < count; ++i) {
        if (buffers[i] != 0u) register_buffer(buffers[i]);
      }
    }
  } catch (...) { log_error("glGenBuffers recording failed"); }
}

void Wrapper_glDeleteVertexArrays(GLsizei count, const GLuint* arrays) {
  PFN_glDeleteVertexArrays next = g_next_glDeleteVertexArrays.load(std::memory_order_acquire);
  if (next != nullptr) next(count, arrays);
  try {
    if (tracking_enabled() && arrays != nullptr && count > 0) {
      for (GLsizei i = 0; i < count; ++i) {
        if (arrays[i] != 0u) {
          state().delete_vertex_array(arrays[i]);
        }
      }
    }
  } catch (...) { log_error("glDeleteVertexArrays recording failed"); }
}

void Wrapper_glBindVertexArray(GLuint array) {
  PFN_glBindVertexArray next = g_next_glBindVertexArray.load(std::memory_order_acquire);
  if (next != nullptr) next(array);
  try {
    if (tracking_enabled()) state().bind_vertex_array(array);
  } catch (...) { log_error("glBindVertexArray recording failed"); }
}

void Wrapper_glBufferData(GLenum target, GLsizeiptr size, const void* data,
                          GLenum usage) {
  PFN_glBufferData next = g_next_glBufferData.load(std::memory_order_acquire);
  if (next != nullptr) next(target, size, data, usage);
  try {
    const uint32_t target_value = static_cast<uint32_t>(target);
    if (size >= 0 && tracking_enabled()) {
      state().record_buffer_data(target_value, data,
                                 static_cast<size_t>(size), 0u, true);
    }
  } catch (...) { log_error("glBufferData recording failed"); }
}

void Wrapper_glBufferSubData(GLenum target, GLintptr offset, GLsizeiptr size,
                             const void* data) {
  PFN_glBufferSubData next =
      g_next_glBufferSubData.load(std::memory_order_acquire);
  if (next != nullptr) next(target, offset, size, data);
  try {
    const uint32_t target_value = static_cast<uint32_t>(target);
    if (data != nullptr && size > 0 && offset >= 0 &&
        tracking_enabled()) {
      state().record_buffer_data(
          target_value, data, static_cast<size_t>(size),
          static_cast<uint64_t>(offset), false);
    }
  } catch (...) { log_error("glBufferSubData recording failed"); }
}

void Wrapper_glCopyBufferSubData(GLenum read_target, GLenum write_target,
                                  GLintptr read_offset, GLintptr write_offset,
                                  GLsizeiptr size) {
  PFN_glCopyBufferSubData next =
      g_next_glCopyBufferSubData.load(std::memory_order_acquire);
  if (next != nullptr) {
    next(read_target, write_target, read_offset, write_offset, size);
  }
  try {
    if (tracking_enabled() && read_offset >= 0 && write_offset >= 0 && size > 0) {
      state().copy_buffer_data(
          static_cast<uint32_t>(read_target),
          static_cast<uint32_t>(write_target),
          static_cast<uint64_t>(read_offset),
          static_cast<uint64_t>(write_offset), static_cast<size_t>(size));
    }
  } catch (...) { log_error("glCopyBufferSubData recording failed"); }
}

GLuint Wrapper_glCreateShader(GLenum type) {
  PFN_glCreateShader next = g_next_glCreateShader.load(std::memory_order_acquire);
  GLuint shader = next != nullptr ? next(type) : 0u;
  try {
    if (shader != 0u && tracking_enabled()) {
      std::lock_guard<std::mutex> lock(g_mutex);
      g_shader_types[shader] = type;
    }
  } catch (...) { log_error("glCreateShader recording failed"); }
  return shader;
}

void Wrapper_glShaderSource(GLuint shader, GLsizei count,
                            const GLchar* const* strings,
                            const GLint* lengths) {
  PFN_glShaderSource next =
      g_next_glShaderSource.load(std::memory_order_acquire);
  if (next != nullptr) next(shader, count, strings, lengths);
  try {
    if (!tracking_enabled() || shader == 0u || strings == nullptr || count <= 0) {
      return;
    }
    std::string source;
    size_t full_bytes = 0;
    bool truncated = false;
    for (GLsizei i = 0; i < count; ++i) {
      if (strings[i] == nullptr) continue;
      size_t length = 0;
      if (lengths != nullptr && lengths[i] >= 0) {
        length = static_cast<size_t>(lengths[i]);
      } else {
        length = std::strlen(strings[i]);
      }
      full_bytes += length;
      if (source.size() < kMaxShaderSourceBytes) {
        const size_t remaining = kMaxShaderSourceBytes - source.size();
        const size_t take = length < remaining ? length : remaining;
        source.append(strings[i], take);
        if (take < length) truncated = true;
      } else if (length > 0) {
        truncated = true;
      }
    }
    register_shader_source(shader, source, full_bytes, truncated);
  } catch (...) { log_error("glShaderSource recording failed"); }
}

void Wrapper_glAttachShader(GLuint program, GLuint shader) {
  PFN_glAttachShader next = g_next_glAttachShader.load(std::memory_order_acquire);
  if (next != nullptr) next(program, shader);
  try {
    if (tracking_enabled() && program != 0u && shader != 0u) {
      std::lock_guard<std::mutex> lock(g_mutex);
      g_program_shaders[program].insert(shader);
    }
  } catch (...) { log_error("glAttachShader recording failed"); }
}

void Wrapper_glDetachShader(GLuint program, GLuint shader) {
  PFN_glDetachShader next = g_next_glDetachShader.load(std::memory_order_acquire);
  if (next != nullptr) next(program, shader);
  try {
    if (program != 0u && shader != 0u) {
      std::lock_guard<std::mutex> lock(g_mutex);
      auto it = g_program_shaders.find(program);
      if (it != g_program_shaders.end()) {
        it->second.erase(shader);
        if (it->second.empty()) g_program_shaders.erase(it);
      }
    }
  } catch (...) { log_error("glDetachShader recording failed"); }
}

void record_program_binary_resource(GLuint program, GLenum binary_format,
                                    GLint length);

void Wrapper_glProgramBinaryOES(GLuint program, GLenum binary_format,
                               const void* binary, GLint length) {
  PFN_glProgramBinaryOES next =
      g_next_glProgramBinaryOES.load(std::memory_order_acquire);
  if (next != nullptr) next(program, binary_format, binary, length);
  try {
    record_program_binary_resource(program, binary_format, length);
  } catch (...) { log_error("glProgramBinaryOES recording failed"); }
}

void record_program_binary_resource(GLuint program, GLenum binary_format,
                                    GLint length) {
  if (program == 0u || !tracking_enabled()) return;
  perfcattle::ResourceRecord record;
  record.kind = "program";
  record.name = "program_" + std::to_string(program);
  record.length = length > 0 ? static_cast<uint64_t>(length) : 0u;
  record.details = {{"gl_name", program},
                    {"binary_format", binary_format},
                    {"binary_bytes", length > 0 ? length : 0},
                    {"binary_cached", true}};
  const uint64_t key = kTagProgram | static_cast<uint64_t>(program);
  (void)state().register_or_update_resource(key, record);
}

void Wrapper_glProgramBinary(GLuint program, GLenum binary_format,
                             const void* binary, GLsizei length) {
  PFN_glProgramBinary next =
      g_next_glProgramBinary.load(std::memory_order_acquire);
  if (next != nullptr) next(program, binary_format, binary, length);
  try {
    record_program_binary_resource(
        program, binary_format, static_cast<GLint>(length));
  } catch (...) { log_error("glProgramBinary recording failed"); }
}

void* Wrapper_glMapBufferRange(GLenum target, GLintptr offset,
                               GLsizeiptr length, GLbitfield access) {
  PFN_glMapBufferRange next =
      g_next_glMapBufferRange.load(std::memory_order_acquire);
  void* pointer = next != nullptr ? next(target, offset, length, access) : nullptr;
  try {
    // Never dereference app mappings (possibly write-only or already invalid).
    if (pointer && (access & 2u) && tracking_enabled())
      state().record_buffer_data(target, nullptr, 0, 0, false);
  } catch (...) { log_error("glMapBufferRange recording failed"); }
  return pointer;
}

GLboolean Wrapper_glUnmapBuffer(GLenum target) {
  PFN_glUnmapBuffer next =
      g_next_glUnmapBuffer.load(std::memory_order_acquire);
  return next != nullptr ? next(target) : static_cast<GLboolean>(0);
}

void Wrapper_glLinkProgram(GLuint program) {
  PFN_glLinkProgram next = g_next_glLinkProgram.load(std::memory_order_acquire);
  if (next != nullptr) next(program);
  try {
    if (program != 0u && tracking_enabled()) {
      (void)register_program_linked(program);
    }
  } catch (...) { log_error("glLinkProgram recording failed"); }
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
        auto id = register_context(context);
        auto share = register_context(share_context);
        std::lock_guard<std::mutex> lock(g_mutex);
        g_share_groups[id] = !share ? id : g_share_groups.count(share) ? g_share_groups.at(share) : share;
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
        {
          std::lock_guard<std::mutex> lock(g_mutex);
          auto group = g_share_groups.find(context_id);
          g_buffer_group = group == g_share_groups.end() ? context_id : group->second;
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
    int timing_wait_ms = 0;
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      if (g_gpu_timing_enabled && state().capture_active() &&
          state().remaining_frames() == 1u) {
        // Completing swap: briefly wait so the final frame's GPU times land
        // in the capture instead of being lost when the writer finalizes.
        timing_wait_ms = 200;
      }
    }
    poll_gpu_timings(timing_wait_ms);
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
    int timing_wait_ms = 0;
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      if (g_gpu_timing_enabled && state().capture_active() &&
          state().remaining_frames() == 1u) {
        timing_wait_ms = 200;
      }
    }
    poll_gpu_timings(timing_wait_ms);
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
    if (std::strcmp(name, "glGenQueries") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glGenQueries.store(reinterpret_cast<PFN_glGenQueries>(next),
                                std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "glDeleteQueries") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glDeleteQueries.store(reinterpret_cast<PFN_glDeleteQueries>(next),
                                   std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "glGetQueryObjectuiv") == 0) {
      if (next == nullptr) {
        return nullptr;
      }
      g_next_glGetQueryObjectuiv.store(
          reinterpret_cast<PFN_glGetQueryObjectuiv>(next),
          std::memory_order_release);
      return next;
    }
    if (std::strcmp(name, "glGetBufferParameteriv") == 0) {
      g_next_glGetBufferParameteriv = reinterpret_cast<PFN_glGetBufferParameteriv>(next);
      return next;
    }
    if (std::strcmp(name, "glGetVertexAttribiv") == 0) {
      g_next_glGetVertexAttribiv = reinterpret_cast<PFN_glGetVertexAttribiv>(next);
      return next;
    }
    if (std::strcmp(name, "glGetVertexAttribPointerv") == 0) {
      g_next_glGetVertexAttribPointerv = reinterpret_cast<PFN_glGetVertexAttribPointerv>(next);
      return next;
    }
    if (std::strcmp(name, "glGetIntegeri_v") == 0) {
      g_next_glGetIntegeri_v = reinterpret_cast<PFN_glGetIntegeri_v>(next);
      return next;
    }
    if (std::strcmp(name, "glGetInteger64i_v") == 0) {
      g_next_glGetInteger64i_v = reinterpret_cast<PFN_glGetInteger64i_v>(next);
      return next;
    }
    if (std::strcmp(name, "glGetProgramiv") == 0) {
      g_next_glGetProgramiv = reinterpret_cast<PFN_glGetProgramiv>(next);
      return next;
    }
    if (std::strcmp(name, "glGetActiveAttrib") == 0) {
      g_next_glGetActiveAttrib = reinterpret_cast<PFN_glGetActiveAttrib>(next);
      return next;
    }
    if (std::strcmp(name, "glGetAttribLocation") == 0) {
      g_next_glGetAttribLocation = reinterpret_cast<PFN_glGetAttribLocation>(next);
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
    PERFCATTLE_GLES_INTERCEPT(glDrawRangeElements, PFN_glDrawRangeElements,
                              g_next_glDrawRangeElements,
                              Wrapper_glDrawRangeElements)
    PERFCATTLE_GLES_INTERCEPT(glDrawArraysInstanced, PFN_glDrawArraysInstanced,
                              g_next_glDrawArraysInstanced,
                              Wrapper_glDrawArraysInstanced)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsInstanced,
                              PFN_glDrawElementsInstanced,
                              g_next_glDrawElementsInstanced,
                              Wrapper_glDrawElementsInstanced)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsBaseVertex,
                              PFN_glDrawElementsBaseVertex,
                              g_next_glDrawElementsBaseVertex,
                              Wrapper_glDrawElementsBaseVertex)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsBaseVertexEXT,
                              PFN_glDrawElementsBaseVertex,
                              g_next_glDrawElementsBaseVertexEXT,
                              Wrapper_glDrawElementsBaseVertexEXT)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsBaseVertexOES,
                              PFN_glDrawElementsBaseVertex,
                              g_next_glDrawElementsBaseVertexOES,
                              Wrapper_glDrawElementsBaseVertexOES)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsInstancedBaseVertex,
                              PFN_glDrawElementsInstancedBaseVertex,
                              g_next_glDrawElementsInstancedBaseVertex,
                              Wrapper_glDrawElementsInstancedBaseVertex)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsInstancedBaseVertexEXT,
                              PFN_glDrawElementsInstancedBaseVertex,
                              g_next_glDrawElementsInstancedBaseVertexEXT,
                              Wrapper_glDrawElementsInstancedBaseVertexEXT)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsInstancedBaseVertexOES,
                              PFN_glDrawElementsInstancedBaseVertex,
                              g_next_glDrawElementsInstancedBaseVertexOES,
                              Wrapper_glDrawElementsInstancedBaseVertexOES)
    PERFCATTLE_GLES_INTERCEPT(glDrawArraysIndirect,
                              PFN_glDrawArraysIndirect,
                              g_next_glDrawArraysIndirect,
                              Wrapper_glDrawArraysIndirect)
    PERFCATTLE_GLES_INTERCEPT(glDrawElementsIndirect,
                              PFN_glDrawElementsIndirect,
                              g_next_glDrawElementsIndirect,
                              Wrapper_glDrawElementsIndirect)
    PERFCATTLE_GLES_INTERCEPT(glEnable, PFN_glEnable, g_next_glEnable,
                              Wrapper_glEnable)
    PERFCATTLE_GLES_INTERCEPT(glDisable, PFN_glDisable, g_next_glDisable,
                              Wrapper_glDisable)
    PERFCATTLE_GLES_INTERCEPT(glBlendFunc, PFN_glBlendFunc,
                              g_next_glBlendFunc, Wrapper_glBlendFunc)
    PERFCATTLE_GLES_INTERCEPT(glBlendFuncSeparate, PFN_glBlendFuncSeparate,
                              g_next_glBlendFuncSeparate,
                              Wrapper_glBlendFuncSeparate)
    PERFCATTLE_GLES_INTERCEPT(glBlendEquation, PFN_glBlendEquation,
                              g_next_glBlendEquation,
                              Wrapper_glBlendEquation)
    PERFCATTLE_GLES_INTERCEPT(glBlendEquationSeparate,
                              PFN_glBlendEquationSeparate,
                              g_next_glBlendEquationSeparate,
                              Wrapper_glBlendEquationSeparate)
    PERFCATTLE_GLES_INTERCEPT(glDepthMask, PFN_glDepthMask,
                              g_next_glDepthMask, Wrapper_glDepthMask)
    PERFCATTLE_GLES_INTERCEPT(glDepthFunc, PFN_glDepthFunc,
                              g_next_glDepthFunc, Wrapper_glDepthFunc)
    PERFCATTLE_GLES_INTERCEPT(glCullFace, PFN_glCullFace,
                              g_next_glCullFace, Wrapper_glCullFace)
    PERFCATTLE_GLES_INTERCEPT(glFrontFace, PFN_glFrontFace,
                              g_next_glFrontFace, Wrapper_glFrontFace)
    PERFCATTLE_GLES_INTERCEPT(glColorMask, PFN_glColorMask,
                              g_next_glColorMask, Wrapper_glColorMask)
    PERFCATTLE_GLES_INTERCEPT(glStencilFunc, PFN_glStencilFunc,
                              g_next_glStencilFunc, Wrapper_glStencilFunc)
    PERFCATTLE_GLES_INTERCEPT(glStencilFuncSeparate,
                              PFN_glStencilFuncSeparate,
                              g_next_glStencilFuncSeparate,
                              Wrapper_glStencilFuncSeparate)
    PERFCATTLE_GLES_INTERCEPT(glStencilOp, PFN_glStencilOp,
                              g_next_glStencilOp, Wrapper_glStencilOp)
    PERFCATTLE_GLES_INTERCEPT(glStencilOpSeparate,
                              PFN_glStencilOpSeparate,
                              g_next_glStencilOpSeparate,
                              Wrapper_glStencilOpSeparate)
    PERFCATTLE_GLES_INTERCEPT(glStencilMask, PFN_glStencilMask,
                              g_next_glStencilMask, Wrapper_glStencilMask)
    PERFCATTLE_GLES_INTERCEPT(glStencilMaskSeparate,
                              PFN_glStencilMaskSeparate,
                              g_next_glStencilMaskSeparate,
                              Wrapper_glStencilMaskSeparate)
    PERFCATTLE_GLES_INTERCEPT(glScissor, PFN_glScissor, g_next_glScissor,
                              Wrapper_glScissor)
    PERFCATTLE_GLES_INTERCEPT(glPolygonOffset, PFN_glPolygonOffset,
                              g_next_glPolygonOffset,
                              Wrapper_glPolygonOffset)
    PERFCATTLE_GLES_INTERCEPT(glCreateShader, PFN_glCreateShader,
                              g_next_glCreateShader,
                              Wrapper_glCreateShader)
    PERFCATTLE_GLES_INTERCEPT(glShaderSource, PFN_glShaderSource,
                              g_next_glShaderSource,
                              Wrapper_glShaderSource)
    PERFCATTLE_GLES_INTERCEPT(glAttachShader, PFN_glAttachShader,
                              g_next_glAttachShader,
                              Wrapper_glAttachShader)
    PERFCATTLE_GLES_INTERCEPT(glDetachShader, PFN_glDetachShader,
                              g_next_glDetachShader,
                              Wrapper_glDetachShader)
    PERFCATTLE_GLES_INTERCEPT(glLinkProgram, PFN_glLinkProgram,
                              g_next_glLinkProgram,
                              Wrapper_glLinkProgram)
    PERFCATTLE_GLES_INTERCEPT(glProgramBinaryOES, PFN_glProgramBinaryOES,
                              g_next_glProgramBinaryOES,
                              Wrapper_glProgramBinaryOES)
    PERFCATTLE_GLES_INTERCEPT(glProgramBinary, PFN_glProgramBinary,
                              g_next_glProgramBinary,
                              Wrapper_glProgramBinary)
    PERFCATTLE_GLES_INTERCEPT(glMapBufferRange, PFN_glMapBufferRange,
                              g_next_glMapBufferRange,
                              Wrapper_glMapBufferRange)
    PERFCATTLE_GLES_INTERCEPT(glUnmapBuffer, PFN_glUnmapBuffer,
                              g_next_glUnmapBuffer,
                              Wrapper_glUnmapBuffer)
    PERFCATTLE_GLES_INTERCEPT(glBeginQuery, PFN_glBeginQuery,
                              g_next_glBeginQuery,
                              Wrapper_glBeginQuery)
    PERFCATTLE_GLES_INTERCEPT(glEndQuery, PFN_glEndQuery,
                              g_next_glEndQuery,
                              Wrapper_glEndQuery)
    PERFCATTLE_GLES_INTERCEPT(glBufferData, PFN_glBufferData,
                              g_next_glBufferData, Wrapper_glBufferData)
    PERFCATTLE_GLES_INTERCEPT(glBufferSubData, PFN_glBufferSubData,
                              g_next_glBufferSubData,
                              Wrapper_glBufferSubData)
    PERFCATTLE_GLES_INTERCEPT(glDeleteBuffers, PFN_glDeleteBuffers,
                              g_next_glDeleteBuffers, Wrapper_glDeleteBuffers)
    PERFCATTLE_GLES_INTERCEPT(glGenBuffers, PFN_glGenBuffers,
                              g_next_glGenBuffers, Wrapper_glGenBuffers)
    PERFCATTLE_GLES_INTERCEPT(glDeleteVertexArrays, PFN_glDeleteVertexArrays,
                              g_next_glDeleteVertexArrays,
                              Wrapper_glDeleteVertexArrays)
    PERFCATTLE_GLES_INTERCEPT(glBindVertexArray, PFN_glBindVertexArray,
                              g_next_glBindVertexArray, Wrapper_glBindVertexArray)
    PERFCATTLE_GLES_INTERCEPT(glCopyBufferSubData, PFN_glCopyBufferSubData,
                              g_next_glCopyBufferSubData,
                              Wrapper_glCopyBufferSubData)
    PERFCATTLE_GLES_INTERCEPT(glVertexAttribPointer, PFN_glVertexAttribPointer, g_next_glVertexAttribPointer, Wrapper_glVertexAttribPointer)
    PERFCATTLE_GLES_INTERCEPT(glVertexAttribIPointer, PFN_glVertexAttribIPointer, g_next_glVertexAttribIPointer, Wrapper_glVertexAttribIPointer)
    PERFCATTLE_GLES_INTERCEPT(glVertexAttribDivisor, PFN_glVertexAttribDivisor, g_next_glVertexAttribDivisor, Wrapper_glVertexAttribDivisor)
    PERFCATTLE_GLES_INTERCEPT(glEnableVertexAttribArray, PFN_glEnableVertexAttribArray, g_next_glEnableVertexAttribArray, Wrapper_glEnableVertexAttribArray)
    PERFCATTLE_GLES_INTERCEPT(glDisableVertexAttribArray, PFN_glDisableVertexAttribArray, g_next_glDisableVertexAttribArray, Wrapper_glDisableVertexAttribArray)
    PERFCATTLE_GLES_INTERCEPT(eglDestroyContext, PFN_eglDestroyContext, g_next_eglDestroyContext, Wrapper_eglDestroyContext)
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
  g_next_glDrawRangeElements.store(nullptr, std::memory_order_release);
  g_next_glDrawArraysInstanced.store(nullptr, std::memory_order_release);
  g_next_glDrawElementsInstanced.store(nullptr, std::memory_order_release);
  g_next_glDrawElementsBaseVertex.store(nullptr, std::memory_order_release);
  g_next_glDrawElementsBaseVertexEXT.store(nullptr,
                                           std::memory_order_release);
  g_next_glDrawElementsBaseVertexOES.store(nullptr,
                                           std::memory_order_release);
  g_next_glDrawElementsInstancedBaseVertex.store(
      nullptr, std::memory_order_release);
  g_next_glDrawElementsInstancedBaseVertexEXT.store(
      nullptr, std::memory_order_release);
  g_next_glDrawElementsInstancedBaseVertexOES.store(
      nullptr, std::memory_order_release);
  g_next_glDrawArraysIndirect.store(nullptr, std::memory_order_release);
  g_next_glDrawElementsIndirect.store(nullptr, std::memory_order_release);
  g_next_glEnable.store(nullptr, std::memory_order_release);
  g_next_glDisable.store(nullptr, std::memory_order_release);
  g_next_glBlendFunc.store(nullptr, std::memory_order_release);
  g_next_glBlendFuncSeparate.store(nullptr, std::memory_order_release);
  g_next_glBlendEquation.store(nullptr, std::memory_order_release);
  g_next_glBlendEquationSeparate.store(nullptr, std::memory_order_release);
  g_next_glDepthMask.store(nullptr, std::memory_order_release);
  g_next_glDepthFunc.store(nullptr, std::memory_order_release);
  g_next_glCullFace.store(nullptr, std::memory_order_release);
  g_next_glFrontFace.store(nullptr, std::memory_order_release);
  g_next_glColorMask.store(nullptr, std::memory_order_release);
  g_next_glStencilFunc.store(nullptr, std::memory_order_release);
  g_next_glStencilFuncSeparate.store(nullptr, std::memory_order_release);
  g_next_glStencilOp.store(nullptr, std::memory_order_release);
  g_next_glStencilOpSeparate.store(nullptr, std::memory_order_release);
  g_next_glStencilMask.store(nullptr, std::memory_order_release);
  g_next_glStencilMaskSeparate.store(nullptr, std::memory_order_release);
  g_next_glScissor.store(nullptr, std::memory_order_release);
  g_next_glPolygonOffset.store(nullptr, std::memory_order_release);
  g_next_glCreateShader.store(nullptr, std::memory_order_release);
  g_next_glShaderSource.store(nullptr, std::memory_order_release);
  g_next_glAttachShader.store(nullptr, std::memory_order_release);
  g_next_glDetachShader.store(nullptr, std::memory_order_release);
  g_next_glLinkProgram.store(nullptr, std::memory_order_release);
  g_next_glProgramBinaryOES.store(nullptr, std::memory_order_release);
  g_next_glProgramBinary.store(nullptr, std::memory_order_release);
  g_next_glMapBufferRange.store(nullptr, std::memory_order_release);
  g_next_glUnmapBuffer.store(nullptr, std::memory_order_release);
  g_buffer_group = 0;
  g_share_groups.clear();
  g_next_glGetBufferParameteriv = nullptr;
  g_next_glGetVertexAttribiv = nullptr;
  g_next_glGetVertexAttribPointerv = nullptr;
  g_next_glVertexAttribPointer = nullptr;
  g_next_glVertexAttribIPointer = nullptr;
  g_next_glVertexAttribDivisor = nullptr;
  g_next_glEnableVertexAttribArray = nullptr;
  g_next_glDisableVertexAttribArray = nullptr;
  g_next_glBindVertexArray = nullptr;
  g_next_glDeleteVertexArrays = nullptr;
  g_next_glGenBuffers = nullptr;
  g_next_glDeleteBuffers = nullptr;
  g_next_eglDestroyContext = nullptr;
  g_next_glGetIntegeri_v = nullptr;
  g_next_glGetInteger64i_v = nullptr;
  g_next_glGetProgramiv = nullptr;
  g_next_glGetActiveAttrib = nullptr;
  g_next_glGetAttribLocation = nullptr;
  g_preview_count = 0;
  g_preview_bytes = 0;
  g_gpu_timing_enabled = false;
  g_timer_extension_ok = false;
  g_app_timer_active = false;
  g_timing_query_pool.clear();
  g_timing_query_next = 0;
  g_pending_timings.clear();
  g_next_glBufferData.store(nullptr, std::memory_order_release);
  g_next_glBufferSubData.store(nullptr, std::memory_order_release);
  g_next_glCopyBufferSubData.store(nullptr, std::memory_order_release);
  g_shader_types.clear();
  g_program_shaders.clear();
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
