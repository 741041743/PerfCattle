#include <gtest/gtest.h>

#include <EGL/egl.h>
#include <GLES2/gl2.h>
#include <android/log.h>
#include <sys/system_properties.h>

#include "capture_reader.h"
#include "capture_schema.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <map>
#include <mutex>
#include <stdexcept>
#include <string>
#include <system_error>
#include <thread>
#include <vector>

namespace {

using perfcattle::CaptureDocument;
using perfcattle::CaptureReader;
using perfcattle::EventRecord;

namespace fs = std::filesystem;

extern "C" void PerfCattleGlesLayer_ResetForTesting();

extern "C" void* AndroidGLESLayer_Initialize(
    const void* layer_id,
    void* (*get_next_layer_proc_address)(void*, const char*));
extern "C" void* AndroidGLESLayer_GetProcAddress(const char* name, void* next);

typedef const GLubyte* (*PFN_glGetString)(GLenum);
typedef void (*PFN_glClear)(GLbitfield);
typedef EGLBoolean (*PFN_eglMakeCurrent)(EGLDisplay, EGLSurface, EGLSurface,
                                         EGLContext);
typedef EGLBoolean (*PFN_eglSwapBuffers)(EGLDisplay, EGLSurface);
typedef EGLBoolean (*PFN_eglSwapBuffersWithDamageKHR)(EGLDisplay, EGLSurface,
                                                      const EGLint*, EGLint);
typedef void (*PFN_glGetIntegerv)(GLenum, GLint*);
typedef GLenum (*PFN_glGetError)(void);
typedef void (*PFN_glPixelStorei)(GLenum, GLint);
typedef void (*PFN_glBindBuffer)(GLenum, GLuint);
typedef void (*PFN_glBindFramebuffer)(GLenum, GLuint);

/* ----------------------------------------------------------- stub runtime */

std::mutex g_stub_mutex;
std::map<std::string, std::string> g_stub_props;
std::vector<std::string> g_stub_logs;

std::atomic<int> g_fake_clear_calls{0};
std::atomic<int> g_fake_get_string_calls{0};
std::atomic<int> g_fake_make_current_calls{0};
std::atomic<int> g_fake_swap_calls{0};
std::atomic<int> g_fake_query_surface_calls{0};
std::atomic<int> g_fake_read_pixels_calls{0};
std::atomic<int> g_fake_get_current_context_calls{0};
std::atomic<int> g_fake_get_integerv_calls{0};
std::atomic<int> g_fake_get_error_calls{0};
std::atomic<int> g_fake_pixel_storei_calls{0};
std::atomic<int> g_fake_bind_framebuffer_calls{0};
std::atomic<int> g_fake_bind_buffer_calls{0};
std::atomic<int> g_fake_draw_indirect_calls{0};
std::atomic<int> g_fake_buffer_data_calls{0};
std::atomic<int> g_fake_begin_query_calls{0};
std::atomic<int> g_fake_end_query_calls{0};
std::atomic<int> g_fake_gen_queries_calls{0};
std::atomic<int> g_fake_get_query_object_calls{0};
std::string g_gl_extensions;
GLuint g_stub_next_query_id = 900000u;
bool g_timer_result_available = true;
GLuint g_timer_result_value = 12345u;
std::atomic<bool> g_gl_string_available{false};
std::atomic<bool> g_slow_gl_string{false};
std::atomic<bool> g_throw_cancel_property_read{false};
std::atomic<int> g_fake_property_reads{0};
EGLBoolean g_swap_result = EGL_TRUE;
std::atomic<int> g_reentrant_next_calls{0};
int g_surface_width = 2;
int g_surface_height = 2;
bool g_has_current_context = true;
std::vector<unsigned char> g_read_pixels_source;

struct FakeGlState {
  bool gles3 = true;
  GLint read_fbo = 0;
  GLint pbo = 0;
  GLint pack_alignment = 4;
  GLint pack_row_length = 0;
  GLint pack_skip_rows = 0;
  GLint pack_skip_pixels = 0;
  GLenum pending_error = GL_NO_ERROR;
  GLenum read_pixels_error = GL_NO_ERROR;
};
FakeGlState g_fake_gl_state;
int g_observed_fbo = -1;
int g_observed_pbo = -1;
int g_observed_pack_alignment = -1;
int g_observed_row_length = -1;
int g_observed_skip_rows = -1;
int g_observed_skip_pixels = -1;

void set_prop(const char* name, const std::string& value) {
  std::lock_guard<std::mutex> lock(g_stub_mutex);
  g_stub_props[name] = value;
}

void clear_props() {
  std::lock_guard<std::mutex> lock(g_stub_mutex);
  g_stub_props.clear();
}

const GLubyte* stub_extensions_string();

const GLubyte* fake_glGetString(GLenum name) {
  g_fake_get_string_calls.fetch_add(1);
  if (g_slow_gl_string.load()) {
    std::this_thread::sleep_for(std::chrono::milliseconds(50));
  }
  if (!g_gl_string_available.load()) {
    return nullptr;
  }
  switch (name) {
    case GL_VENDOR:
      return reinterpret_cast<const GLubyte*>("FakeVendor");
    case GL_RENDERER:
      return reinterpret_cast<const GLubyte*>("FakeRenderer");
    case GL_VERSION:
      return reinterpret_cast<const GLubyte*>("FakeVersion");
    case GL_EXTENSIONS:
      return g_gl_extensions.empty()
                 ? nullptr
                 : stub_extensions_string();
    default:
      return nullptr;
  }
}

void fake_glClear(GLbitfield) { g_fake_clear_calls.fetch_add(1); }

EGLBoolean fake_eglMakeCurrent(EGLDisplay, EGLSurface, EGLSurface, EGLContext) {
  g_fake_make_current_calls.fetch_add(1);
  return EGL_TRUE;
}

EGLBoolean fake_eglSwapBuffers(EGLDisplay, EGLSurface) {
  g_fake_swap_calls.fetch_add(1);
  return g_swap_result;
}

EGLBoolean fake_eglSwapBuffersWithDamageKHR(EGLDisplay, EGLSurface,
                                            const EGLint*, EGLint) {
  g_fake_swap_calls.fetch_add(1);
  return g_swap_result;
}

EGLContext fake_eglGetCurrentContext(void) {
  g_fake_get_current_context_calls.fetch_add(1);
  return g_has_current_context ? reinterpret_cast<EGLContext>(0x1234)
                               : EGL_NO_CONTEXT;
}

EGLBoolean fake_eglQuerySurface(EGLDisplay, EGLSurface, EGLint attribute,
                                EGLint* value) {
  g_fake_query_surface_calls.fetch_add(1);
  if (value == nullptr) {
    return EGL_FALSE;
  }
  if (attribute == EGL_WIDTH) {
    *value = g_surface_width;
    return EGL_TRUE;
  }
  if (attribute == EGL_HEIGHT) {
    *value = g_surface_height;
    return EGL_TRUE;
  }
  return EGL_FALSE;
}

void fake_glReadPixels(GLint, GLint, GLsizei width, GLsizei height, GLenum format,
                       GLenum type, void* data) {
  g_fake_read_pixels_calls.fetch_add(1);
  g_observed_fbo = static_cast<int>(g_fake_gl_state.read_fbo);
  g_observed_pbo = static_cast<int>(g_fake_gl_state.pbo);
  g_observed_pack_alignment =
      static_cast<int>(g_fake_gl_state.pack_alignment);
  g_observed_row_length = static_cast<int>(g_fake_gl_state.pack_row_length);
  g_observed_skip_rows = static_cast<int>(g_fake_gl_state.pack_skip_rows);
  g_observed_skip_pixels = static_cast<int>(g_fake_gl_state.pack_skip_pixels);
  if (g_fake_gl_state.read_pixels_error != GL_NO_ERROR) {
    g_fake_gl_state.pending_error = g_fake_gl_state.read_pixels_error;
    return;
  }
  if (data == nullptr || format != GL_RGBA || type != GL_UNSIGNED_BYTE) {
    return;
  }
  const size_t bytes = static_cast<size_t>(width) *
                       static_cast<size_t>(height) * 4u;
  if (g_read_pixels_source.size() >= bytes) {
    std::memcpy(data, g_read_pixels_source.data(), bytes);
  } else {
    std::memset(data, 0, bytes);
  }
}

void fake_glGetIntegerv(GLenum pname, GLint* data) {
  g_fake_get_integerv_calls.fetch_add(1);
  if (data == nullptr) {
    g_fake_gl_state.pending_error = GL_INVALID_ENUM;
    return;
  }
  switch (pname) {
    case GL_READ_FRAMEBUFFER_BINDING:
      if (!g_fake_gl_state.gles3) {
        g_fake_gl_state.pending_error = GL_INVALID_ENUM;
        *data = 0;
        return;
      }
      *data = g_fake_gl_state.read_fbo;
      return;
    case GL_FRAMEBUFFER_BINDING:
      *data = g_fake_gl_state.read_fbo;
      return;
    case GL_PIXEL_PACK_BUFFER_BINDING:
      *data = g_fake_gl_state.pbo;
      return;
    case GL_PACK_ALIGNMENT:
      *data = g_fake_gl_state.pack_alignment;
      return;
    case GL_PACK_ROW_LENGTH:
      *data = g_fake_gl_state.pack_row_length;
      return;
    case GL_PACK_SKIP_ROWS:
      *data = g_fake_gl_state.pack_skip_rows;
      return;
    case GL_PACK_SKIP_PIXELS:
      *data = g_fake_gl_state.pack_skip_pixels;
      return;
    default:
      g_fake_gl_state.pending_error = GL_INVALID_ENUM;
      return;
  }
}

GLenum fake_glGetError(void) {
  g_fake_get_error_calls.fetch_add(1);
  const GLenum error = g_fake_gl_state.pending_error;
  g_fake_gl_state.pending_error = GL_NO_ERROR;
  return error;
}

void fake_glPixelStorei(GLenum pname, GLint param) {
  g_fake_pixel_storei_calls.fetch_add(1);
  switch (pname) {
    case GL_PACK_ALIGNMENT:
      if (!g_fake_gl_state.gles3 && param != 1 && param != 2 && param != 4 &&
          param != 8) {
        g_fake_gl_state.pending_error = GL_INVALID_VALUE;
        return;
      }
      g_fake_gl_state.pack_alignment = param;
      return;
    case GL_PACK_ROW_LENGTH:
      if (!g_fake_gl_state.gles3) {
        g_fake_gl_state.pending_error = GL_INVALID_ENUM;
        return;
      }
      g_fake_gl_state.pack_row_length = param;
      return;
    case GL_PACK_SKIP_ROWS:
      if (!g_fake_gl_state.gles3) {
        g_fake_gl_state.pending_error = GL_INVALID_ENUM;
        return;
      }
      g_fake_gl_state.pack_skip_rows = param;
      return;
    case GL_PACK_SKIP_PIXELS:
      if (!g_fake_gl_state.gles3) {
        g_fake_gl_state.pending_error = GL_INVALID_ENUM;
        return;
      }
      g_fake_gl_state.pack_skip_pixels = param;
      return;
    default:
      g_fake_gl_state.pending_error = GL_INVALID_ENUM;
      return;
  }
}

void fake_glBindBuffer(GLenum target, GLuint buffer) {
  g_fake_bind_buffer_calls.fetch_add(1);
  if (target == 0x8F3Fu || target == 0x8892u) {
    (void)buffer;
    return;
  }
  if (target == GL_PIXEL_PACK_BUFFER) {
    if (!g_fake_gl_state.gles3) {
      g_fake_gl_state.pending_error = GL_INVALID_ENUM;
      return;
    }
    g_fake_gl_state.pbo = static_cast<GLint>(buffer);
    return;
  }
  g_fake_gl_state.pending_error = GL_INVALID_ENUM;
}

const GLubyte* stub_extensions_string() {
  return reinterpret_cast<const GLubyte*>(g_gl_extensions.c_str());
}

void fake_glGenQueries(GLsizei n, GLuint* ids) {
  g_fake_gen_queries_calls.fetch_add(1);
  if (ids == nullptr || n <= 0) {
    return;
  }
  for (GLsizei i = 0; i < n; ++i) {
    ids[i] = g_stub_next_query_id++;
  }
}

void fake_glDeleteQueries(GLsizei, const GLuint*) {}

void fake_glBeginQuery(GLenum target, GLuint) {
  g_fake_begin_query_calls.fetch_add(1);
  (void)target;
}

void fake_glEndQuery(GLenum target) {
  g_fake_end_query_calls.fetch_add(1);
  (void)target;
}

void fake_glGetQueryObjectuiv(GLuint, GLenum pname, GLuint* params) {
  g_fake_get_query_object_calls.fetch_add(1);
  if (params == nullptr) {
    return;
  }
  if (pname == GL_QUERY_RESULT_AVAILABLE) {
    *params = g_timer_result_available ? 1u : 0u;
    return;
  }
  if (pname == GL_QUERY_RESULT) {
    *params = g_timer_result_value;
    return;
  }
  *params = 0u;
}

GLuint fake_glCreateShader(GLenum) { return 7u; }
void fake_glShaderSource(GLuint, GLsizei, const GLchar* const*,
                         const GLint*) {}
void fake_glAttachShader(GLuint, GLuint) {}
void fake_glLinkProgram(GLuint) {}
void fake_glUseProgram(GLuint) {}
void fake_glEnable(GLenum) {}
void fake_glDisable(GLenum) {}
void fake_glBlendFunc(GLenum, GLenum) {}
void fake_glDepthMask(GLboolean) {}
void fake_glDepthFunc(GLenum) {}
void fake_glBufferData(GLenum, GLsizeiptr, const void*, GLenum) {
  g_fake_buffer_data_calls.fetch_add(1);
}
void fake_glDrawElementsIndirect(GLenum, GLenum, const void*) {
  g_fake_draw_indirect_calls.fetch_add(1);
}
void fake_glDrawElements(GLenum, GLsizei, GLenum, const void*) {}
void fake_glDrawElementsBaseVertex(GLenum, GLsizei, GLenum, const void*,
                                   GLint) {}
void fake_glDrawElementsInstancedBaseVertex(GLenum, GLsizei, GLenum,
                                            const void*, GLsizei, GLint) {}
void fake_glDrawArrays(GLenum, GLint, GLsizei) {}

void fake_glBindFramebuffer(GLenum target, GLuint framebuffer) {
  g_fake_bind_framebuffer_calls.fetch_add(1);
  if (target == GL_READ_FRAMEBUFFER || target == GL_DRAW_FRAMEBUFFER) {
    if (!g_fake_gl_state.gles3) {
      g_fake_gl_state.pending_error = GL_INVALID_ENUM;
      return;
    }
    if (target == GL_READ_FRAMEBUFFER) {
      g_fake_gl_state.read_fbo = static_cast<GLint>(framebuffer);
    }
    return;
  }
  if (target == GL_FRAMEBUFFER) {
    g_fake_gl_state.read_fbo = static_cast<GLint>(framebuffer);
    return;
  }
  g_fake_gl_state.pending_error = GL_INVALID_ENUM;
}

int g_layer_token = 0;

void* fake_next_layer_proc(void*, const char*) { return nullptr; }

void* reentrant_next_layer_proc(void* layer_id, const char* name) {
  g_reentrant_next_calls.fetch_add(1);
  if (layer_id != &g_layer_token) {
    return nullptr;
  }
  // Re-enter the layer API from the loader callback: this must not deadlock.
  AndroidGLESLayer_GetProcAddress("glClear",
                                  reinterpret_cast<void*>(&fake_glClear));
  if (name != nullptr && std::strcmp(name, "glGetString") == 0) {
    return reinterpret_cast<void*>(&fake_glGetString);
  }
  return nullptr;
}

}  // namespace

extern "C" int __system_property_get(const char* name, char* value) {
  if (name == nullptr || value == nullptr) {
    return 0;
  }
  g_fake_property_reads.fetch_add(1);
  if (std::strcmp(name, "debug.perfcattle.cancel") == 0 &&
      g_throw_cancel_property_read.exchange(false)) {
    throw std::runtime_error("injected property read failure");
  }
  std::lock_guard<std::mutex> lock(g_stub_mutex);
  const auto it = g_stub_props.find(name);
  if (it == g_stub_props.end()) {
    value[0] = '\0';
    return 0;
  }
  const std::string& text = it->second;
  const size_t length = std::min(text.size(), static_cast<size_t>(PROP_VALUE_MAX - 1));
  std::memcpy(value, text.data(), length);
  value[length] = '\0';
  return static_cast<int>(length);
}

extern "C" int __android_log_print(int prio, const char* tag, const char* fmt,
                                   ...) {
  char buffer[1024] = {};
  va_list args;
  va_start(args, fmt);
  std::vsnprintf(buffer, sizeof(buffer), fmt, args);
  va_end(args);
  std::lock_guard<std::mutex> lock(g_stub_mutex);
  g_stub_logs.push_back(std::string(prio == ANDROID_LOG_ERROR ? "E/" : "I/") +
                        (tag == nullptr ? "" : tag) + ": " + buffer);
  return static_cast<int>(std::strlen(buffer));
}

namespace {

template <typename Fn>
Fn wrapper_for(const char* name, Fn fake) {
  void* wrapper =
      AndroidGLESLayer_GetProcAddress(name, reinterpret_cast<void*>(fake));
  return reinterpret_cast<Fn>(wrapper);
}

fs::path unique_temp_dir(const char* prefix) {
  static std::atomic<uint32_t> counter{0};
  const uint32_t index = counter.fetch_add(1);
  const uint64_t stamp = static_cast<uint64_t>(
      std::chrono::steady_clock::now().time_since_epoch().count());
  return fs::temp_directory_path() /
         (std::string(prefix) + "_" + std::to_string(stamp) + "_" +
          std::to_string(index));
}

struct TempDir {
  fs::path path = unique_temp_dir("perfcattle_gles_layer");
  TempDir() {
    std::error_code ec;
    fs::remove_all(path, ec);
  }
  ~TempDir() {
    std::error_code ec;
    fs::remove_all(path, ec);
  }
  TempDir(const TempDir&) = delete;
  TempDir& operator=(const TempDir&) = delete;
};

struct LayerEnv {
  TempDir dir;

  explicit LayerEnv(uint32_t frames = 1u, bool wait_trigger = false,
                    bool gpu_timing = false) {
    PerfCattleGlesLayer_ResetForTesting();
    {
      std::lock_guard<std::mutex> lock(g_stub_mutex);
      g_stub_logs.clear();
      g_stub_props.clear();
    }
    // Latched properties (capture_dir/frames/wait_trigger/gpu_timing) must be
    // set before AndroidGLESLayer_Initialize runs ensure_configured below.
    if (gpu_timing) {
      set_prop("debug.perfcattle.gpu_timing", "1");
    }
    g_fake_clear_calls.store(0);
    g_fake_get_string_calls.store(0);
    g_fake_make_current_calls.store(0);
    g_fake_swap_calls.store(0);
    g_fake_query_surface_calls.store(0);
    g_fake_read_pixels_calls.store(0);
    g_fake_get_current_context_calls.store(0);
    g_fake_get_integerv_calls.store(0);
    g_fake_get_error_calls.store(0);
    g_fake_pixel_storei_calls.store(0);
    g_fake_bind_framebuffer_calls.store(0);
    g_fake_bind_buffer_calls.store(0);
    g_fake_draw_indirect_calls.store(0);
    g_fake_buffer_data_calls.store(0);
    g_fake_begin_query_calls.store(0);
    g_fake_end_query_calls.store(0);
    g_fake_gen_queries_calls.store(0);
    g_fake_get_query_object_calls.store(0);
    g_gl_extensions.clear();
    g_stub_next_query_id = 900000u;
    g_timer_result_available = true;
    g_timer_result_value = 12345u;
    g_gl_string_available.store(false);
    g_slow_gl_string.store(false);
    g_throw_cancel_property_read.store(false);
    g_fake_property_reads.store(0);
    g_swap_result = EGL_TRUE;
    g_surface_width = 2;
    g_surface_height = 2;
    g_has_current_context = true;
    g_read_pixels_source.clear();
    g_fake_gl_state = FakeGlState{};
    g_observed_fbo = -1;
    g_observed_pbo = -1;
    g_observed_pack_alignment = -1;
    g_observed_row_length = -1;
    g_observed_skip_rows = -1;
    g_observed_skip_pixels = -1;
    set_prop("debug.perfcattle.capture_dir", dir.path.string());
    set_prop("debug.perfcattle.frames", std::to_string(frames));
    if (wait_trigger) {
      set_prop("debug.perfcattle.wait_trigger", "1");
    }
    AndroidGLESLayer_Initialize(&g_layer_token, &fake_next_layer_proc);
  }

  ~LayerEnv() {
    PerfCattleGlesLayer_ResetForTesting();
    clear_props();
  }

  LayerEnv(const LayerEnv&) = delete;
  LayerEnv& operator=(const LayerEnv&) = delete;
};

CaptureDocument read_document(const fs::path& path) {
  CaptureDocument document;
  EXPECT_NO_THROW(document = CaptureReader::read(path));
  return document;
}

int count_events(const CaptureDocument& document, const char* kind) {
  int count = 0;
  for (const EventRecord& event : document.events) {
    if (event.kind == kind) {
      ++count;
    }
  }
  return count;
}

const char* const kInterceptedNames[] = {
    "glClear", "glClearColor", "glClearDepthf", "glClearStencil",
    "glViewport", "glUseProgram", "glBindBuffer", "glBindFramebuffer",
    "glDrawArrays", "glDrawElements", "glDrawArraysInstanced",
    "glDrawElementsInstanced", "glDrawElementsBaseVertex",
    "glDrawElementsBaseVertexEXT", "glDrawElementsBaseVertexOES",
    "glDrawElementsInstancedBaseVertex",
    "glDrawElementsInstancedBaseVertexEXT",
    "glDrawElementsInstancedBaseVertexOES", "eglCreateWindowSurface",
    "eglCreateContext",
    "eglMakeCurrent", "eglSwapBuffers", "eglSwapBuffersWithDamageKHR",
};

TEST(GlesLayer, NullNextIsNotWrappedAndDoesNotOverwriteStoredNext) {
  LayerEnv env;
  for (const char* name : kInterceptedNames) {
    EXPECT_EQ(AndroidGLESLayer_GetProcAddress(name, nullptr), nullptr) << name;
  }
  // Pass-through metadata names behave the same way.
  EXPECT_EQ(AndroidGLESLayer_GetProcAddress("glGetString", nullptr), nullptr);
  EXPECT_EQ(AndroidGLESLayer_GetProcAddress("eglQuerySurface", nullptr), nullptr);

  // A valid lookup wraps; a later null lookup must not clear the stored next.
  void* clear_ptr =
      AndroidGLESLayer_GetProcAddress("glClear", reinterpret_cast<void*>(&fake_glClear));
  ASSERT_NE(clear_ptr, nullptr);
  EXPECT_EQ(AndroidGLESLayer_GetProcAddress("glClear", nullptr), nullptr);
  auto clear = reinterpret_cast<PFN_glClear>(clear_ptr);
  clear(GL_COLOR_BUFFER_BIT);
  EXPECT_EQ(g_fake_clear_calls.load(), 1);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));
}

TEST(GlesLayer, NullNextForGlGetStringPreservesStoredNext) {
  LayerEnv env;
  g_gl_string_available.store(true);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);
  EXPECT_EQ(AndroidGLESLayer_GetProcAddress("glGetString", nullptr), nullptr);

  auto make_current =
      wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  ASSERT_EQ(make_current(reinterpret_cast<EGLDisplay>(1),
                         reinterpret_cast<EGLSurface>(2),
                         reinterpret_cast<EGLSurface>(2),
                         reinterpret_cast<EGLContext>(3)),
            EGL_TRUE);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  ASSERT_EQ(swap(reinterpret_cast<EGLDisplay>(1),
                 reinterpret_cast<EGLSurface>(2)),
            EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_EQ(document.adapter.description,
            "FakeVendor | FakeRenderer | FakeVersion");
}

TEST(GlesLayer, FailedEglSwapBuffersDoesNotRecordPresent) {
  LayerEnv env(1u);
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);

  clear(GL_COLOR_BUFFER_BIT);
  g_swap_result = EGL_FALSE;
  EXPECT_EQ(swap(display, surface), EGL_FALSE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  g_swap_result = EGL_TRUE;
  EXPECT_EQ(swap(display, surface), EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_EQ(count_events(document, "clear"), 1);
  EXPECT_EQ(count_events(document, "present"), 1);
  ASSERT_EQ(document.events.size(), 2u);
  EXPECT_EQ(document.events[1].name, "eglSwapBuffers");
  EXPECT_EQ(document.events[1].details.at("swap").get<std::string>(), "core");
}

TEST(GlesLayer, FailedEglSwapBuffersWithDamageKHRDoesNotRecordPresent) {
  LayerEnv env(1u);
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto swap =
      wrapper_for("eglSwapBuffersWithDamageKHR",
                  &fake_eglSwapBuffersWithDamageKHR);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLint rects[4] = {0, 0, 10, 10};

  clear(GL_COLOR_BUFFER_BIT);
  g_swap_result = EGL_FALSE;
  EXPECT_EQ(swap(display, surface, rects, 1), EGL_FALSE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  g_swap_result = EGL_TRUE;
  EXPECT_EQ(swap(display, surface, rects, 1), EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  ASSERT_EQ(document.events.size(), 2u);
  EXPECT_EQ(document.events[1].name, "eglSwapBuffersWithDamageKHR");
  EXPECT_EQ(document.events[1].details.at("damage_rect_count").get<uint32_t>(),
            1u);
  EXPECT_EQ(document.events[1].details.at("swap").get<std::string>(), "khr");
}

TEST(GlesLayer, NoContextMakeCurrentSkipsAdapterQueryAndRetries) {
  LayerEnv env(1u);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  // Unbinding makes current return EGL_TRUE without a current context.
  EXPECT_EQ(make_current(display, EGL_NO_SURFACE, EGL_NO_SURFACE,
                         EGL_NO_CONTEXT),
            EGL_TRUE);
  EXPECT_EQ(g_fake_get_string_calls.load(), 0);

  // A context is current but glGetString yields NULL: no permanent latch.
  g_gl_string_available.store(false);
  EXPECT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  EXPECT_GT(g_fake_get_string_calls.load(), 0);

  g_gl_string_available.store(true);
  EXPECT_EQ(make_current(display, surface, surface, context), EGL_TRUE);

  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_EQ(document.adapter.description,
            "FakeVendor | FakeRenderer | FakeVersion");
}

TEST(GlesLayer, NextLayerProcResolutionDoesNotHoldLayerMutex) {
  LayerEnv env(1u);
  g_gl_string_available.store(true);
  g_reentrant_next_calls.store(0);
  AndroidGLESLayer_Initialize(&g_layer_token, &reentrant_next_layer_proc);

  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);
  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  EXPECT_GT(g_reentrant_next_calls.load(), 0);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_EQ(document.adapter.description,
            "FakeVendor | FakeRenderer | FakeVersion");
}

TEST(GlesLayer, ConcurrentFirstCallsStartCaptureExactlyOnce) {
  constexpr int kRounds = 3;
  constexpr int kThreads = 16;
  for (int round = 0; round < kRounds; ++round) {
    SCOPED_TRACE(std::to_string(round));
    LayerEnv env(1u);
    g_gl_string_available.store(true);
    g_slow_gl_string.store(true);
    ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                  "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
              nullptr);
    auto clear = wrapper_for("glClear", &fake_glClear);
    ASSERT_NE(clear, nullptr);

    std::atomic<int> ready{0};
    std::atomic<bool> go{false};
    std::vector<std::thread> threads;
    threads.reserve(kThreads);
    for (int i = 0; i < kThreads; ++i) {
      threads.emplace_back([&clear, &ready, &go]() {
        ready.fetch_add(1);
        while (!go.load()) {
          std::this_thread::yield();
        }
        clear(GL_COLOR_BUFFER_BIT);
      });
    }
    while (ready.load() < kThreads) {
      std::this_thread::yield();
    }
    go.store(true);
    for (std::thread& thread : threads) {
      thread.join();
    }
    EXPECT_EQ(g_fake_clear_calls.load(), kThreads);

    auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
    ASSERT_NE(swap, nullptr);
    ASSERT_EQ(swap(reinterpret_cast<EGLDisplay>(1),
                   reinterpret_cast<EGLSurface>(2)),
              EGL_TRUE);
    ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"))
        << "capture did not start cleanly on concurrent first calls";
    const CaptureDocument document = read_document(env.dir.path);
    EXPECT_TRUE(document.complete);
    EXPECT_EQ(count_events(document, "clear"), kThreads);
    EXPECT_EQ(count_events(document, "present"), 1);
    EXPECT_EQ(document.events.size(), static_cast<size_t>(kThreads + 1));
    EXPECT_EQ(document.adapter.description,
              "FakeVendor | FakeRenderer | FakeVersion");
  }
}

void register_thumbnail_procs() {
  AndroidGLESLayer_GetProcAddress(
      "eglGetCurrentContext",
      reinterpret_cast<void*>(&fake_eglGetCurrentContext));
  AndroidGLESLayer_GetProcAddress("eglQuerySurface",
                                  reinterpret_cast<void*>(&fake_eglQuerySurface));
  AndroidGLESLayer_GetProcAddress("glReadPixels",
                                  reinterpret_cast<void*>(&fake_glReadPixels));
  AndroidGLESLayer_GetProcAddress(
      "glGetIntegerv", reinterpret_cast<void*>(&fake_glGetIntegerv));
  AndroidGLESLayer_GetProcAddress("glGetError",
                                  reinterpret_cast<void*>(&fake_glGetError));
  AndroidGLESLayer_GetProcAddress(
      "glPixelStorei", reinterpret_cast<void*>(&fake_glPixelStorei));
  AndroidGLESLayer_GetProcAddress(
      "glBindFramebuffer", reinterpret_cast<void*>(&fake_glBindFramebuffer));
  AndroidGLESLayer_GetProcAddress("glBindBuffer",
                                  reinterpret_cast<void*>(&fake_glBindBuffer));
}

std::string read_bytes(const fs::path& path) {
  std::ifstream in(path, std::ios::binary);
  return std::string((std::istreambuf_iterator<char>(in)),
                     std::istreambuf_iterator<char>());
}

TEST(GlesLayer, SwapCapturesFlippedTopDownThumbnail) {
  LayerEnv env(1u);
  register_thumbnail_procs();
  // 2x2 readback rows are bottom-up: row 0 is the bottom row.
  g_read_pixels_source = {1, 2, 3, 255, 4, 5, 6, 255,
                          7, 8, 9, 255, 10, 11, 12, 255};
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_EQ(document.events.size(), 2u);
  ASSERT_TRUE(document.thumbnail.has_value());
  EXPECT_EQ(document.thumbnail->file, "thumbnail.rgba");
  EXPECT_EQ(document.thumbnail->width, 2u);
  EXPECT_EQ(document.thumbnail->height, 2u);
  EXPECT_EQ(document.thumbnail->format, "rgba8");
  const std::string thumb = read_bytes(env.dir.path / "thumbnail.rgba");
  const std::vector<unsigned char> expected = {7, 8, 9, 255, 10, 11, 12, 255,
                                               1, 2, 3, 255, 4, 5, 6, 255};
  EXPECT_EQ(std::vector<unsigned char>(thumb.begin(), thumb.end()), expected);
  EXPECT_EQ(g_fake_get_current_context_calls.load(), 1);
  EXPECT_GE(g_fake_query_surface_calls.load(), 2);
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 1);
}

TEST(GlesLayer, KhrSwapCapturesThumbnail) {
  LayerEnv env(1u);
  register_thumbnail_procs();
  g_read_pixels_source = {9, 8, 7, 255, 6, 5, 4, 255,
                          3, 2, 1, 255, 12, 11, 10, 255};
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffersWithDamageKHR",
                          &fake_eglSwapBuffersWithDamageKHR);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);
  const EGLint rects[4] = {0, 0, 2, 2};

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface, rects, 1), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  ASSERT_TRUE(document.thumbnail.has_value());
  const std::string thumb = read_bytes(env.dir.path / "thumbnail.rgba");
  const std::vector<unsigned char> expected = {3, 2, 1, 255, 12, 11, 10, 255,
                                               9, 8, 7, 255, 6, 5, 4, 255};
  EXPECT_EQ(std::vector<unsigned char>(thumb.begin(), thumb.end()), expected);
}

TEST(GlesLayer, ThumbnailSkippedWithWarningWhenNoCurrentContext) {
  LayerEnv env(1u);
  register_thumbnail_procs();
  g_has_current_context = false;
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);

  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_FALSE(document.thumbnail.has_value());
  EXPECT_FALSE(fs::exists(env.dir.path / "thumbnail.rgba"));
  bool found = false;
  for (const std::string& warning : document.warnings) {
    if (warning.find("no current GL context") != std::string::npos) {
      found = true;
    }
  }
  EXPECT_TRUE(found) << nlohmann::json(document.warnings).dump();
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 0);
  EXPECT_EQ(document.events.size(), 2u);
}

bool has_warning_containing(const CaptureDocument& document,
                            const std::string& token) {
  for (const std::string& warning : document.warnings) {
    if (warning.find(token) != std::string::npos) {
      return true;
    }
  }
  return false;
}

TEST(GlesLayer, ThumbnailReadbackIsolatesAndRestoresGlState) {
  LayerEnv env(1u);
  register_thumbnail_procs();
  g_read_pixels_source = {1, 2, 3, 255, 4, 5, 6, 255,
                          7, 8, 9, 255, 10, 11, 12, 255};
  // Non-default app state: offscreen FBO bound for readback, a pixel pack
  // buffer bound, and non-tight pack layout. The layer must temporarily use
  // the default framebuffer/tight layout and restore everything verbatim.
  g_fake_gl_state.read_fbo = 7;
  g_fake_gl_state.pbo = 9;
  g_fake_gl_state.pack_alignment = 8;
  g_fake_gl_state.pack_row_length = 3;
  g_fake_gl_state.pack_skip_rows = 2;
  g_fake_gl_state.pack_skip_pixels = 1;
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  ASSERT_TRUE(document.thumbnail.has_value());
  const std::string thumb = read_bytes(env.dir.path / "thumbnail.rgba");
  const std::vector<unsigned char> expected = {7, 8, 9, 255, 10, 11, 12, 255,
                                               1, 2, 3, 255, 4, 5, 6, 255};
  EXPECT_EQ(std::vector<unsigned char>(thumb.begin(), thumb.end()), expected);
  // Observed GL state during glReadPixels was the default readback state.
  EXPECT_EQ(g_observed_fbo, 0);
  EXPECT_EQ(g_observed_pbo, 0);
  EXPECT_EQ(g_observed_pack_alignment, 1);
  EXPECT_EQ(g_observed_row_length, 0);
  EXPECT_EQ(g_observed_skip_rows, 0);
  EXPECT_EQ(g_observed_skip_pixels, 0);
  // App state restored exactly.
  EXPECT_EQ(g_fake_gl_state.read_fbo, 7);
  EXPECT_EQ(g_fake_gl_state.pbo, 9);
  EXPECT_EQ(g_fake_gl_state.pack_alignment, 8);
  EXPECT_EQ(g_fake_gl_state.pack_row_length, 3);
  EXPECT_EQ(g_fake_gl_state.pack_skip_rows, 2);
  EXPECT_EQ(g_fake_gl_state.pack_skip_pixels, 1);
  EXPECT_EQ(g_fake_bind_framebuffer_calls.load(), 2);
  EXPECT_EQ(g_fake_bind_buffer_calls.load(), 2);
  EXPECT_EQ(document.warnings.size(), 0u);
}

TEST(GlesLayer, ThumbnailSkippedWithWarningWhenGlReadPixelsErrors) {
  LayerEnv env(1u);
  register_thumbnail_procs();
  g_read_pixels_source = {1, 2, 3, 255, 4, 5, 6, 255,
                          7, 8, 9, 255, 10, 11, 12, 255};
  g_fake_gl_state.read_fbo = 7;
  g_fake_gl_state.pbo = 9;
  g_fake_gl_state.pack_alignment = 8;
  g_fake_gl_state.read_pixels_error = GL_INVALID_OPERATION;
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_FALSE(document.thumbnail.has_value());
  EXPECT_FALSE(fs::exists(env.dir.path / "thumbnail.rgba"));
  EXPECT_TRUE(has_warning_containing(document, "glReadPixels failed"))
      << nlohmann::json(document.warnings).dump();
  EXPECT_EQ(g_fake_gl_state.read_fbo, 7);
  EXPECT_EQ(g_fake_gl_state.pbo, 9);
  EXPECT_EQ(g_fake_gl_state.pack_alignment, 8);
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 1);
  EXPECT_EQ(document.events.size(), 2u);
}

TEST(GlesLayer, ThumbnailReadbackFallsBackOnGles2State) {
  LayerEnv env(1u);
  register_thumbnail_procs();
  g_fake_gl_state.gles3 = false;
  g_fake_gl_state.read_fbo = 3;
  g_fake_gl_state.pack_alignment = 8;
  g_read_pixels_source = {1, 2, 3, 255, 4, 5, 6, 255,
                          7, 8, 9, 255, 10, 11, 12, 255};
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  ASSERT_TRUE(document.thumbnail.has_value());
  EXPECT_EQ(g_observed_fbo, 0);
  EXPECT_EQ(g_observed_pack_alignment, 1);
  EXPECT_EQ(g_fake_gl_state.read_fbo, 3);
  EXPECT_EQ(g_fake_gl_state.pack_alignment, 8);
  EXPECT_EQ(g_fake_bind_buffer_calls.load(), 0);
}

TEST(GlesLayer, ThumbnailSkippedWhenGlStateProcsUnavailable) {
  LayerEnv env(1u);
  AndroidGLESLayer_GetProcAddress(
      "eglGetCurrentContext",
      reinterpret_cast<void*>(&fake_eglGetCurrentContext));
  AndroidGLESLayer_GetProcAddress("eglQuerySurface",
                                  reinterpret_cast<void*>(&fake_eglQuerySurface));
  AndroidGLESLayer_GetProcAddress("glReadPixels",
                                  reinterpret_cast<void*>(&fake_glReadPixels));
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);

  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_FALSE(document.thumbnail.has_value());
  EXPECT_TRUE(has_warning_containing(document, "glGetIntegerv is unavailable"))
      << nlohmann::json(document.warnings).dump();
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 0);
}

TEST(GlesLayer, FailedSwapDoesNotLatchThumbnail) {
  LayerEnv env(1u);
  register_thumbnail_procs();
  g_read_pixels_source = {1, 1, 1, 255, 1, 1, 1, 255,
                          1, 1, 1, 255, 1, 1, 1, 255};
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  g_swap_result = EGL_FALSE;
  ASSERT_EQ(swap(display, surface), EGL_FALSE);
  // The failed swap did not complete the capture or latch a thumbnail.
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 1);

  g_swap_result = EGL_TRUE;
  g_read_pixels_source = {2, 2, 2, 255, 3, 3, 3, 255,
                          4, 4, 4, 255, 5, 5, 5, 255};
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  ASSERT_TRUE(document.thumbnail.has_value());
  const std::string thumb = read_bytes(env.dir.path / "thumbnail.rgba");
  const std::vector<unsigned char> expected = {4, 4, 4, 255, 5, 5, 5, 255,
                                               2, 2, 2, 255, 3, 3, 3, 255};
  EXPECT_EQ(std::vector<unsigned char>(thumb.begin(), thumb.end()), expected);
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 2);
}

TEST(GlesLayer, WaitTriggerStartsAtBoundaryAndSkipsTriggerPresent) {
  LayerEnv env(1u, true);
  g_gl_string_available.store(true);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);
  register_thumbnail_procs();
  g_read_pixels_source = {1, 2, 3, 255, 4, 5, 6, 255,
                          7, 8, 9, 255, 10, 11, 12, 255};
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  // Waiting for trigger: several complete frames, no capture files/events.
  for (int i = 0; i < 3; ++i) {
    clear(GL_COLOR_BUFFER_BIT);
    ASSERT_EQ(swap(display, surface), EGL_TRUE);
  }
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  // Trigger observed at the next Present boundary: that Present is skipped,
  // the following complete frame is recorded.
  set_prop("debug.perfcattle.trigger", "1");
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_EQ(count_events(document, "clear"), 1);
  EXPECT_EQ(count_events(document, "present"), 1);
  EXPECT_EQ(document.events.size(), 2u);
  EXPECT_EQ(document.adapter.description,
            "FakeVendor | FakeRenderer | FakeVersion");
  // Resources registered before the trigger were flushed into the capture.
  bool has_surface = false;
  for (const auto& resource : document.resources) {
    if (resource.kind == "egl_surface") {
      has_surface = true;
    }
  }
  EXPECT_TRUE(has_surface) << nlohmann::json(document.resources.size()).dump();
  ASSERT_TRUE(document.thumbnail.has_value());
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 1);
  // Nothing recorded before trigger.
  const bool has_wait_log = std::any_of(
      g_stub_logs.begin(), g_stub_logs.end(), [](const std::string& line) {
        return line.find("waiting for trigger") != std::string::npos;
      });
  EXPECT_TRUE(has_wait_log);
}

TEST(GlesLayer, CancelWhileWaitingPreventsAnyCapture) {
  LayerEnv env(1u, true);
  g_gl_string_available.store(true);
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  set_prop("debug.perfcattle.cancel", "1");
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  // Even a later trigger must not start a capture in this process.
  set_prop("debug.perfcattle.trigger", "1");
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.pccap"));

  const bool has_cancel_log = std::any_of(
      g_stub_logs.begin(), g_stub_logs.end(), [](const std::string& line) {
        return line.find("cancel observed") != std::string::npos;
      });
  EXPECT_TRUE(has_cancel_log);
}

TEST(GlesLayer, CancelBeforeStartPreventsLegacyCapture) {
  LayerEnv env(1u);
  g_gl_string_available.store(true);
  set_prop("debug.perfcattle.cancel", "1");
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);

  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.pccap"));
}

TEST(GlesLayer, CancelActiveCaptureFinalizesIncompleteWithCancelWarning) {
  LayerEnv env(1u, true);
  g_gl_string_available.store(true);
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  // Trigger; the following Present starts the capture (not recorded).
  set_prop("debug.perfcattle.trigger", "1");
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  // Start a frame, then cancel before its Present.
  clear(GL_COLOR_BUFFER_BIT);
  set_prop("debug.perfcattle.cancel", "1");
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_FALSE(document.complete);
  EXPECT_EQ(count_events(document, "clear"), 1);
  EXPECT_EQ(count_events(document, "present"), 0);
  EXPECT_TRUE(has_warning_containing(document, "capture cancelled by user"))
      << nlohmann::json(document.warnings).dump();
}

TEST(GlesLayer, WaitTriggerSkipsInterleavedPresentWithoutFrameWork) {
  LayerEnv env(1u, true);
  g_gl_string_available.store(true);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);
  register_thumbnail_procs();
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface_a = reinterpret_cast<EGLSurface>(2);
  const EGLSurface surface_b = reinterpret_cast<EGLSurface>(4);
  const EGLContext context = reinterpret_cast<EGLContext>(3);
  // Distinct readback colors identify whether the foreign surface or the
  // target surface produced the committed thumbnail.
  const std::vector<unsigned char> foreign_source = {
      9, 9, 9, 255, 9, 9, 9, 255, 9, 9, 9, 255, 9, 9, 9, 255};
  const std::vector<unsigned char> target_source = {
      1, 2, 3, 255, 4, 5, 6, 255, 7, 8, 9, 255, 10, 11, 12, 255};

  ASSERT_EQ(make_current(display, surface_a, surface_a, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface_a), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  // Trigger observed; this boundary Present starts the capture and is skipped.
  set_prop("debug.perfcattle.trigger", "1");
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface_a), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  // Another EGL surface/context presents next with no recorded frame work.
  // Its empty Present must be ignored rather than completing a present-only
  // frame or committing a thumbnail from the foreign surface.
  g_read_pixels_source = foreign_source;
  ASSERT_EQ(swap(display, surface_b), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 0);

  // The target's next complete frame is captured in full with its thumbnail.
  g_read_pixels_source = target_source;
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface_a), EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_EQ(count_events(document, "clear"), 1);
  EXPECT_EQ(count_events(document, "present"), 1);
  EXPECT_EQ(document.events.size(), 2u);
  EXPECT_EQ(g_fake_read_pixels_calls.load(), 1);
  ASSERT_TRUE(document.thumbnail.has_value());
  const std::string thumb = read_bytes(env.dir.path / "thumbnail.rgba");
  const std::vector<unsigned char> expected = {7, 8, 9, 255, 10, 11, 12, 255,
                                               1, 2, 3, 255, 4, 5, 6, 255};
  EXPECT_EQ(std::vector<unsigned char>(thumb.begin(), thumb.end()), expected);
  EXPECT_TRUE(document.warnings.empty())
      << nlohmann::json(document.warnings).dump();
}

TEST(GlesLayer, NoControlPropertyPollingAfterCaptureCompletes) {
  LayerEnv env(1u);
  g_gl_string_available.store(true);
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(make_current, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);

  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));

  // Wait past the control poll throttle so any poll would read properties.
  std::this_thread::sleep_for(std::chrono::milliseconds(30));
  g_fake_property_reads.store(0);
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
  EXPECT_EQ(g_fake_property_reads.load(), 0);
}

TEST(GlesLayer, WaitTriggerFirstCallSwapQueriesAdapterAndLogsWaiting) {
  LayerEnv env(1u, true);
  g_gl_string_available.store(true);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);

  // Trigger is already set before the first intercepted call, which is a swap
  // (no GL call ran ensure_capture_started / query_adapter first).
  set_prop("debug.perfcattle.trigger", "1");
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));

  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_EQ(document.adapter.description,
            "FakeVendor | FakeRenderer | FakeVersion");
  EXPECT_EQ(count_events(document, "clear"), 1);
  EXPECT_EQ(count_events(document, "present"), 1);
  const bool has_wait_log = std::any_of(
      g_stub_logs.begin(), g_stub_logs.end(), [](const std::string& line) {
        return line.find("waiting for trigger") != std::string::npos;
      });
  EXPECT_TRUE(has_wait_log);
}

TEST(GlesLayer, PresentBoundaryExceptionIsContainedAndLatchesFailure) {
  LayerEnv env(1u, true);
  g_gl_string_available.store(true);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);
  auto clear = wrapper_for("glClear", &fake_glClear);
  ASSERT_NE(clear, nullptr);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(swap, nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);

  g_throw_cancel_property_read.store(true);
  EGLBoolean result = EGL_FALSE;
  ASSERT_NO_THROW(result = swap(display, surface));
  EXPECT_EQ(result, EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.pccap"));

  // The failure is latched: a later trigger must not start a capture.
  set_prop("debug.perfcattle.trigger", "1");
  clear(GL_COLOR_BUFFER_BIT);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.json"));
  EXPECT_FALSE(fs::exists(env.dir.path / "capture.pccap"));

  const bool has_failure_log = std::any_of(
      g_stub_logs.begin(), g_stub_logs.end(), [](const std::string& line) {
        return line.find("present boundary failed") != std::string::npos;
      });
  EXPECT_TRUE(has_failure_log);
}


void register_timing_procs() {
  AndroidGLESLayer_GetProcAddress("glGenQueries",
                                  reinterpret_cast<void*>(&fake_glGenQueries));
  AndroidGLESLayer_GetProcAddress(
      "glDeleteQueries", reinterpret_cast<void*>(&fake_glDeleteQueries));
  AndroidGLESLayer_GetProcAddress("glBeginQuery",
                                  reinterpret_cast<void*>(&fake_glBeginQuery));
  AndroidGLESLayer_GetProcAddress("glEndQuery",
                                  reinterpret_cast<void*>(&fake_glEndQuery));
  AndroidGLESLayer_GetProcAddress(
      "glGetQueryObjectuiv", reinterpret_cast<void*>(&fake_glGetQueryObjectuiv));
}

TEST(GlesLayer, GpuTimingCapturesPerDrawNanoseconds) {
  LayerEnv env(1u, false, true);
  g_gl_string_available.store(true);
  g_gl_extensions = "GL_ARB_x GL_EXT_disjoint_timer_query GL_KHR_debug";
  register_timing_procs();
  auto clear = wrapper_for("glClear", &fake_glClear);
  auto draw = wrapper_for("glDrawElements", &fake_glDrawElements);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(clear, nullptr);
  ASSERT_NE(draw, nullptr);
  ASSERT_NE(swap, nullptr);
  ASSERT_NE(make_current, nullptr);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);

  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);
  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);

  clear(GL_COLOR_BUFFER_BIT);
  draw(0x0004u, 6u, 0x1403u, reinterpret_cast<const void*>(0u));
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  // draw at index 1, clear at 0, timings after them, present last.
  const EventRecord* draw_event = nullptr;
  for (const EventRecord& event : document.events) {
    if (event.kind == "draw") draw_event = &event;
  }
  ASSERT_NE(draw_event, nullptr);
  const uint32_t draw_index = draw_event->index;
  const EventRecord* timings = nullptr;
  for (const EventRecord& event : document.events) {
    if (event.kind == "gpu_timings") timings = &event;
  }
  ASSERT_NE(timings, nullptr) << "missing gpu_timings event; query begins="
      << g_fake_begin_query_calls.load()
      << " ends=" << g_fake_end_query_calls.load()
      << " getobj=" << g_fake_get_query_object_calls.load()
      << " events=" << document.events.size();
  EXPECT_EQ(timings->details.at("frame").get<uint32_t>(), 0u);
  EXPECT_EQ(timings->details.at("frame_gpu_time_ns").get<uint64_t>(),
            12345u);
  ASSERT_EQ(timings->details.at("results").size(), 1u);
  EXPECT_EQ(timings->details.at("results")[0][0].get<uint32_t>(), draw_index);
  EXPECT_EQ(timings->details.at("results")[0][1].get<uint64_t>(), 12345u);
  // One begin per timed draw only (the app made none itself).
  EXPECT_EQ(g_fake_begin_query_calls.load(), 1);
  EXPECT_EQ(g_fake_end_query_calls.load(), 1);
  EXPECT_GE(g_fake_get_query_object_calls.load(), 2);
}

TEST(GlesLayer, GpuTimingSkippedWhileAppTimerQueryOpen) {
  LayerEnv env(1u, false, true);
  g_gl_string_available.store(true);
  g_gl_extensions = "GL_EXT_disjoint_timer_query";
  register_timing_procs();
  auto clear = wrapper_for("glClear", &fake_glClear);
  auto begin_query = wrapper_for("glBeginQuery", &fake_glBeginQuery);
  auto end_query = wrapper_for("glEndQuery", &fake_glEndQuery);
  auto draw = wrapper_for("glDrawElements", &fake_glDrawElements);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
            nullptr);
  const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
  const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
  const EGLContext context = reinterpret_cast<EGLContext>(3);
  ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);

  clear(GL_COLOR_BUFFER_BIT);
  // App opens its own TIME_ELAPSED query; ours must not nest.
  begin_query(GL_TIME_ELAPSED, 555u);
  draw(0x0004u, 6u, 0x1403u, reinterpret_cast<const void*>(0u));
  end_query(GL_TIME_ELAPSED);
  ASSERT_EQ(swap(display, surface), EGL_TRUE);

  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  for (const EventRecord& event : document.events) {
    EXPECT_NE(event.kind, "gpu_timings")
        << "timing must be skipped while the app query is open";
  }
  // Only the app's begin: the layer must not have begun its own query.
  EXPECT_EQ(g_fake_begin_query_calls.load(), 1);
}

TEST(GlesLayer, GpuTimingDisabledWithoutPropertyOrExtension) {
  // Gate off via property: no query calls even with the extension present.
  {
    LayerEnv env(1u);
    g_gl_extensions = "GL_EXT_disjoint_timer_query";
    register_timing_procs();
    auto clear = wrapper_for("glClear", &fake_glClear);
    auto draw = wrapper_for("glDrawElements", &fake_glDrawElements);
    auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
    auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
    ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                  "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
              nullptr);
    const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
    const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
    const EGLContext context = reinterpret_cast<EGLContext>(3);
    ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
    clear(GL_COLOR_BUFFER_BIT);
    draw(0x0004u, 6u, 0x1403u, reinterpret_cast<const void*>(0u));
    ASSERT_EQ(swap(display, surface), EGL_TRUE);
    const CaptureDocument document = read_document(env.dir.path);
    for (const EventRecord& event : document.events) {
      EXPECT_NE(event.kind, "gpu_timings");
    }
    EXPECT_EQ(g_fake_begin_query_calls.load(), 0);
  }
  // Gate off via missing extension: property on but driver lacks it.
  {
    LayerEnv env(1u, false, true);
  g_gl_string_available.store(true);
    g_gl_extensions.clear();
    register_timing_procs();
    auto clear = wrapper_for("glClear", &fake_glClear);
    auto draw = wrapper_for("glDrawElements", &fake_glDrawElements);
    auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
    auto make_current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
    ASSERT_NE(AndroidGLESLayer_GetProcAddress(
                  "glGetString", reinterpret_cast<void*>(&fake_glGetString)),
              nullptr);
    const EGLDisplay display = reinterpret_cast<EGLDisplay>(1);
    const EGLSurface surface = reinterpret_cast<EGLSurface>(2);
    const EGLContext context = reinterpret_cast<EGLContext>(3);
    ASSERT_EQ(make_current(display, surface, surface, context), EGL_TRUE);
    clear(GL_COLOR_BUFFER_BIT);
    draw(0x0004u, 6u, 0x1403u, reinterpret_cast<const void*>(0u));
    ASSERT_EQ(swap(display, surface), EGL_TRUE);
    const CaptureDocument document = read_document(env.dir.path);
    for (const EventRecord& event : document.events) {
      EXPECT_NE(event.kind, "gpu_timings");
    }
    EXPECT_EQ(g_fake_begin_query_calls.load(), 0);
  }
}

TEST(GlesLayer, CapturesIndirectDrawsRenderStateAndShaderSources) {
  LayerEnv env(1u);
  auto create_shader = wrapper_for("glCreateShader", &fake_glCreateShader);
  auto shader_source = wrapper_for("glShaderSource", &fake_glShaderSource);
  auto attach_shader = wrapper_for("glAttachShader", &fake_glAttachShader);
  auto link_program = wrapper_for("glLinkProgram", &fake_glLinkProgram);
  auto use_program = wrapper_for("glUseProgram", &fake_glUseProgram);
  auto enable = wrapper_for("glEnable", &fake_glEnable);
  auto blend_func = wrapper_for("glBlendFunc", &fake_glBlendFunc);
  auto depth_mask = wrapper_for("glDepthMask", &fake_glDepthMask);
  auto depth_func = wrapper_for("glDepthFunc", &fake_glDepthFunc);
  auto bind_buffer = wrapper_for("glBindBuffer", &fake_glBindBuffer);
  auto buffer_data = wrapper_for("glBufferData", &fake_glBufferData);
  auto draw_indirect =
      wrapper_for("glDrawElementsIndirect", &fake_glDrawElementsIndirect);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(create_shader, nullptr);
  ASSERT_NE(shader_source, nullptr);
  ASSERT_NE(attach_shader, nullptr);
  ASSERT_NE(link_program, nullptr);
  ASSERT_NE(use_program, nullptr);
  ASSERT_NE(enable, nullptr);
  ASSERT_NE(blend_func, nullptr);
  ASSERT_NE(depth_mask, nullptr);
  ASSERT_NE(depth_func, nullptr);
  ASSERT_NE(bind_buffer, nullptr);
  ASSERT_NE(buffer_data, nullptr);
  ASSERT_NE(draw_indirect, nullptr);
  ASSERT_NE(swap, nullptr);

  GLuint shader = create_shader(0x8B31u);  // GL_VERTEX_SHADER
  ASSERT_EQ(shader, 7u);
  const GLchar* source = "#version 300 es void main() { gl_Position = vec4(0.0); }";
  shader_source(shader, 1, &source, nullptr);
  attach_shader(9u, shader);
  link_program(9u);

  enable(0x0BE2u);  // GL_BLEND
  blend_func(0x0302u, 0x0303u);  // SRC_ALPHA, ONE_MINUS_SRC_ALPHA
  depth_mask(0);
  depth_func(0x0203u);  // GL_LEQUAL
  bind_buffer(0x8F3Fu, 55u);  // GL_DRAW_INDIRECT_BUFFER
  const GLuint args[5] = {3u, 2u, 0u, 0u, 1u};
  buffer_data(0x8F3Fu, sizeof(args), args, 0x88E4u);
  use_program(9u);
  draw_indirect(0x0004u, 0x1403u, reinterpret_cast<const void*>(0u));
  ASSERT_EQ(swap(reinterpret_cast<EGLDisplay>(1),
                 reinterpret_cast<EGLSurface>(2)),
            EGL_TRUE);

  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  EXPECT_EQ(g_fake_draw_indirect_calls.load(), 1);
  EXPECT_EQ(g_fake_buffer_data_calls.load(), 1);

  const EventRecord* draw = nullptr;
  for (const EventRecord& event : document.events) {
    if (event.name == "glDrawElementsIndirect") draw = &event;
  }
  ASSERT_NE(draw, nullptr);
  EXPECT_EQ(draw->details.at("draw_kind").get<std::string>(),
            "elements_indirect");
  EXPECT_TRUE(draw->details.at("indirect_args_known").get<bool>());
  EXPECT_EQ(draw->details.at("index_count").get<int32_t>(), 3);
  EXPECT_EQ(draw->details.at("instance_count").get<int32_t>(), 2);
  EXPECT_EQ(draw->details.at("base_instance").get<uint32_t>(), 1u);
  const auto& rs = draw->details.at("render_state");
  EXPECT_TRUE(rs.at("blend").get<bool>());
  EXPECT_EQ(rs.at("blend_src_rgb").get<std::string>(), "GL_SRC_ALPHA");
  EXPECT_EQ(rs.at("depth_func").get<std::string>(), "GL_LEQUAL");
  EXPECT_FALSE(rs.at("depth_mask").get<bool>());

  bool has_shader_source = false;
  bool has_program_link = false;
  for (const auto& resource : document.resources) {
    if (resource.kind == "shader" &&
        resource.details.value("source", "") ==
            "#version 300 es void main() { gl_Position = vec4(0.0); }") {
      has_shader_source = true;
    }
    if (resource.kind == "program" &&
        resource.details.contains("shaders") &&
        resource.details.at("shaders").size() == 1) {
      has_program_link = true;
    }
  }
  EXPECT_TRUE(has_shader_source);
  EXPECT_TRUE(has_program_link);
}

}  // namespace


TEST(GlesLayer, WaitTriggerRestoresVaoAndTracksUpdatesAndNameReuse) {
  LayerEnv env(1u, true);
  auto bind = wrapper_for("glBindBuffer", &fake_glBindBuffer);
  auto data = wrapper_for("glBufferData", &fake_glBufferData);
  auto vao = wrapper_for("glBindVertexArray", +[](GLuint) {});
  auto enable = wrapper_for("glEnableVertexAttribArray", +[](GLuint) {});
  auto layout = wrapper_for("glVertexAttribPointer", +[](GLuint, GLint, GLenum, GLboolean, GLsizei, const void*) {});
  auto draw = wrapper_for("glDrawElements", &fake_glDrawElements);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  auto current = wrapper_for("eglMakeCurrent", &fake_eglMakeCurrent);
  auto use = [&](int id) { current(reinterpret_cast<EGLDisplay>(1), nullptr, nullptr, reinterpret_cast<EGLContext>(uintptr_t(id))); };
  use(10);
  vao(3);
  bind(0x8892, 11);
  float values[] = {1, 2, 3, 4, 5, 6};
  data(0x8892, sizeof(values), values, 0x88E4);
  enable(0);
  layout(0, 2, 0x1406, 0, 0, nullptr);
  bind(0x8893, 12);
  uint8_t indices[] = {1, 2, 0};
  data(0x8893, sizeof(indices), indices, 0x88E4);
  vao(4);
  bind(0x8893, 13);
  use(20);
  vao(3);
  bind(0x8893, 12);
  use(10);
  vao(3);
  set_prop("debug.perfcattle.trigger", "1");
  swap(reinterpret_cast<EGLDisplay>(1), reinterpret_cast<EGLSurface>(2));
  float patch = 7;
  wrapper_for("glBufferSubData", +[](GLenum, GLintptr, GLsizeiptr, const void*) {})(0x8892, 8, 4, &patch);
  draw(4, 3, 0x1401, nullptr);
  GLuint id = 11;
  wrapper_for("glDeleteBuffers", +[](GLsizei, const GLuint*) {})(1, &id);
  bind(0x8892, id);
  data(0x8892, 1024, nullptr, 0x88E4);
  layout(0, 2, 0x1406, 0, 0, nullptr);
  draw(4, 3, 0x1401, nullptr);
  swap(reinterpret_cast<EGLDisplay>(1), reinterpret_cast<EGLSurface>(2));
  const auto doc = read_document(env.dir.path);
  ASSERT_EQ(doc.events.size(), 3u);
  const auto& first = doc.events[0].details;
  const auto& second = doc.events[1].details;
  EXPECT_EQ(first.at("geometry").at("positions"), nlohmann::json::parse("[[7,4,0],[5,6,0],[1,2,0]]"));
  EXPECT_NE(first.at("array_buffer"), second.at("array_buffer"));
  EXPECT_EQ(second.at("geometry").at("status"), "unavailable");
  EXPECT_TRUE(second.at("geometry").at("positions").empty());
  std::map<uint32_t, uint64_t> sizes;
  for (auto& r : doc.resources) if (r.kind == "buffer") EXPECT_TRUE(sizes.emplace(r.id, r.length).second);
  EXPECT_EQ(sizes.at(first.at("array_buffer").get<uint32_t>()), 24u);
  EXPECT_EQ(sizes.at(second.at("array_buffer").get<uint32_t>()), 1024u);
}

TEST(GlesLayer, PreexistingBuffersAreReadAndBindingIsRestored) {
  LayerEnv env(1u);
  static GLint bound;
  static int maps;
  bound = 91;
  maps = 0;
  wrapper_for("glGetString", +[](GLenum) {
    return reinterpret_cast<const GLubyte*>("OpenGL ES 3.0");
  });
  wrapper_for("glGetIntegerv", +[](GLenum key, GLint* out) {
    *out = key == 0x8894 ? bound : key == 0x8895 ? 42 : key == 0x8869 ? 4 : 0;
  });
  wrapper_for("glBindBuffer", +[](GLenum target, GLuint name) {
    EXPECT_EQ(target, 0x8892u);
    bound = name;
  });
  wrapper_for("glGetVertexAttribiv", +[](GLuint slot, GLenum key, GLint* out) {
    *out = key == 0x8622 ? (slot == 0) : key == 0x889F ? 41 :
           key == 0x8623 ? 3 : key == 0x8624 ? 16 : key == 0x8625 ? 0x1406 : 0;
  });
  wrapper_for("glGetVertexAttribPointerv", +[](GLuint, GLenum, void** out) {
    *out = reinterpret_cast<void*>(4);
  });
  wrapper_for("glGetBufferParameteriv", +[](GLenum target, GLenum key, GLint* out) {
    *out = key == 0x8764 ? (target == 0x8893 ? 8 : 48) : 0;
  });
  wrapper_for("glMapBufferRange", +[](GLenum target, GLintptr off, GLsizeiptr bytes, GLbitfield flags) -> void* {
    static uint16_t elements[] = {99, 3, 1, 3};
    static float verts[] = {99,1,2,3, 99,4,5,6, 99,7,8,9};
    ++maps;
    EXPECT_EQ(flags, 1u);
    EXPECT_LE(off + bytes, target == 0x8893 ? 8 : 48);
    if (target == 0x8893) return reinterpret_cast<char*>(elements) + off;
    EXPECT_EQ(bound, 41);
    return reinterpret_cast<char*>(verts) + off;
  });
  wrapper_for("glUnmapBuffer", +[](GLenum) -> GLboolean { return 1; });
  auto draw = wrapper_for("glDrawElementsBaseVertex", &fake_glDrawElementsBaseVertex);
  draw(4, 3, 0x1403, reinterpret_cast<void*>(2), -1);
  EXPECT_EQ(bound, 91);
  EXPECT_EQ(maps, 2);
  draw(4, 3, 0x1403, reinterpret_cast<void*>(6), -1);
  EXPECT_EQ(maps, 2);
  wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers)(reinterpret_cast<EGLDisplay>(1), reinterpret_cast<EGLSurface>(2));
  const auto doc = read_document(env.dir.path);
  ASSERT_EQ(doc.events.size(), 3u);
  const auto& g = doc.events[0].details.at("geometry");
  EXPECT_EQ(g.at("status"), "complete");
  EXPECT_EQ(g.at("indices"), nlohmann::json::array({0,1,0}));
  EXPECT_EQ(g.at("positions"), nlohmann::json::parse("[[7,8,9],[1,2,3]]"));
  EXPECT_EQ(doc.events[1].details.at("geometry").at("status"), "unavailable");
  for (const auto& r : doc.resources) if (r.kind == "buffer")
    EXPECT_EQ(r.length, r.details.at("gl_name") == 42 ? 8u : 48u);
}

TEST(GlesLayer, CapturesBaseVertexDraws) {
  LayerEnv env(1u);
  auto clear = wrapper_for("glClear", &fake_glClear);
  auto draw_base =
      wrapper_for("glDrawElementsBaseVertex", &fake_glDrawElementsBaseVertex);
  auto draw_inst_base = wrapper_for(
      "glDrawElementsInstancedBaseVertex",
      &fake_glDrawElementsInstancedBaseVertex);
  auto swap = wrapper_for("eglSwapBuffers", &fake_eglSwapBuffers);
  ASSERT_NE(clear, nullptr);
  ASSERT_NE(draw_base, nullptr);
  ASSERT_NE(draw_inst_base, nullptr);
  ASSERT_NE(swap, nullptr);
  // Extension-suffixed entry points are wrapped as well.
  EXPECT_NE(AndroidGLESLayer_GetProcAddress(
                "glDrawElementsBaseVertexEXT",
                reinterpret_cast<void*>(&fake_glDrawElementsBaseVertex)),
            nullptr);
  EXPECT_NE(AndroidGLESLayer_GetProcAddress(
                "glDrawElementsBaseVertexOES",
                reinterpret_cast<void*>(&fake_glDrawElementsBaseVertex)),
            nullptr);
  EXPECT_NE(AndroidGLESLayer_GetProcAddress(
                "glDrawElementsInstancedBaseVertexEXT",
                reinterpret_cast<void*>(&fake_glDrawElementsInstancedBaseVertex)),
            nullptr);
  EXPECT_NE(AndroidGLESLayer_GetProcAddress(
                "glDrawElementsInstancedBaseVertexOES",
                reinterpret_cast<void*>(&fake_glDrawElementsInstancedBaseVertex)),
            nullptr);

  clear(GL_COLOR_BUFFER_BIT);
  draw_base(0x0004u, 6u, 0x1403u, reinterpret_cast<const void*>(0u), 12);
  draw_inst_base(0x0004u, 12u, 0x1403u, reinterpret_cast<const void*>(0x10),
                 3, 24);
  ASSERT_EQ(swap(reinterpret_cast<EGLDisplay>(1),
                 reinterpret_cast<EGLSurface>(2)),
            EGL_TRUE);

  ASSERT_TRUE(fs::exists(env.dir.path / "capture.json"));
  const CaptureDocument document = read_document(env.dir.path);
  EXPECT_TRUE(document.complete);
  const EventRecord* base = nullptr;
  const EventRecord* instanced = nullptr;
  for (const EventRecord& event : document.events) {
    if (event.name == "glDrawElementsBaseVertex") base = &event;
    if (event.name == "glDrawElementsInstancedBaseVertex") instanced = &event;
  }
  ASSERT_NE(base, nullptr);
  ASSERT_NE(instanced, nullptr);
  EXPECT_EQ(base->details.at("index_count").get<int32_t>(), 6);
  EXPECT_EQ(base->details.at("base_vertex").get<int32_t>(), 12);
  EXPECT_FALSE(base->details.at("instanced").get<bool>());
  EXPECT_EQ(instanced->details.at("index_count").get<int32_t>(), 12);
  EXPECT_EQ(instanced->details.at("base_vertex").get<int32_t>(), 24);
  EXPECT_EQ(instanced->details.at("instance_count").get<int32_t>(), 3);
  EXPECT_TRUE(instanced->details.at("instanced").get<bool>());
}
