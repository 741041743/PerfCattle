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
std::atomic<bool> g_gl_string_available{false};
std::atomic<bool> g_slow_gl_string{false};
EGLBoolean g_swap_result = EGL_TRUE;
std::atomic<int> g_reentrant_next_calls{0};
int g_surface_width = 2;
int g_surface_height = 2;
bool g_has_current_context = true;
std::vector<unsigned char> g_read_pixels_source;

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

  explicit LayerEnv(uint32_t frames = 1u) {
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
    g_gl_string_available.store(false);
    g_slow_gl_string.store(false);
    g_swap_result = EGL_TRUE;
    g_surface_width = 2;
    g_surface_height = 2;
    g_has_current_context = true;
    g_read_pixels_source.clear();
    set_prop("debug.perfcattle.capture_dir", dir.path.string());
    set_prop("debug.perfcattle.frames", std::to_string(frames));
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

}  // namespace
