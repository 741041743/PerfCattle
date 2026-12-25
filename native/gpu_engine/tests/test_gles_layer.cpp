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

  explicit LayerEnv(uint32_t frames = 1u, bool wait_trigger = false) {
    PerfCattleGlesLayer_ResetForTesting();
    {
      std::lock_guard<std::mutex> lock(g_stub_mutex);
      g_stub_logs.clear();
      g_stub_props.clear();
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
    "glDrawElementsInstanced", "eglCreateWindowSurface", "eglCreateContext",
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

}  // namespace
