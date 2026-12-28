/* Minimal GLES2 NativeActivity used to validate the PerfCattle Android
 * GLES/EGL capture layer end-to-end. It creates an EGL window surface,
 * context and a small shader program with a triangle VBO, clears + draws a
 * triangle for ~60 frames, swaps buffers each frame and then exits cleanly.
 *
 * Package: com.perfcattle.gltest
 * Library: libgltest.so
 */

#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES2/gl2.h>
#include <android/log.h>
#include <android_native_app_glue.h>
#include <sys/system_properties.h>

#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <string>

namespace {

constexpr const char* kLogTag = "PerfCattleGlesTest";
constexpr int kMaxFrames = 60;
constexpr int kMaxTestFrames = 600;
constexpr int kDefaultWidth = 1280;
constexpr int kDefaultHeight = 720;

/* Optional app-only property debug.perfcattle.test_frames overrides the frame
 * limit (clamped 1..600) so wait-trigger/cancel tests can keep the app alive
 * longer. Unset/invalid keeps the fast default. */
int read_frame_limit() {
  char buffer[PROP_VALUE_MAX] = {};
  const int length =
      __system_property_get("debug.perfcattle.test_frames", buffer);
  if (length <= 0) {
    return kMaxFrames;
  }
  const int value = std::atoi(buffer);
  if (value <= 0) {
    return kMaxFrames;
  }
  return value > kMaxTestFrames ? kMaxTestFrames : value;
}

void log_info(const char* message) {
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "%s", message);
}

void log_warn(const char* message) {
  __android_log_print(ANDROID_LOG_WARN, kLogTag, "%s", message);
}

void log_error(const char* message) {
  __android_log_print(ANDROID_LOG_ERROR, kLogTag, "%s", message);
}

/* Returns true when `name` appears as a whitespace-separated token in the
 * EGL extension string. */
bool has_extension_token(const char* extensions, const char* name) {
  if (extensions == nullptr || name == nullptr) {
    return false;
  }
  const size_t name_len = std::strlen(name);
  if (name_len == 0) {
    return false;
  }
  const char* cursor = extensions;
  while ((cursor = std::strstr(cursor, name)) != nullptr) {
    const bool left_ok = cursor == extensions || cursor[-1] == ' ';
    const bool right_ok = cursor[name_len] == '\0' || cursor[name_len] == ' ';
    if (left_ok && right_ok) {
      return true;
    }
    cursor += name_len;
  }
  return false;
}

const char kVertexShader[] =
    "attribute vec2 a_position;\n"
    "void main() {\n"
    "  gl_Position = vec4(a_position, 0.0, 1.0);\n"
    "}\n";

const char kFragmentShader[] =
    "precision mediump float;\n"
    "uniform vec4 u_color;\n"
    "void main() {\n"
    "  gl_FragColor = u_color;\n"
    "}\n";

struct GlesState {
  bool initialized = false;
  bool window_ready = false;
  bool failed = false;
  bool exiting = false;
  int frame_count = 0;

  EGLDisplay display = EGL_NO_DISPLAY;
  EGLConfig config = nullptr;
  EGLSurface surface = EGL_NO_SURFACE;
  EGLContext context = EGL_NO_CONTEXT;

  GLuint program = 0;
  GLuint vbo = 0;
  GLuint fbo = 0;
  GLuint fbo_texture = 0;
  GLint position_location = -1;
  GLint color_location = -1;

  // Swap path: core eglSwapBuffers by default, or eglSwapBuffersWithDamageKHR
  // when debug.perfcattle.test_swap=khr and the driver advertises support.
  PFNEGLSWAPBUFFERSWITHDAMAGEKHRPROC swap_with_damage = nullptr;
};

GLuint compile_shader(GLenum type, const char* source) {
  const GLuint shader = glCreateShader(type);
  if (shader == 0) {
    log_error("glCreateShader failed");
    return 0;
  }
  glShaderSource(shader, 1, &source, nullptr);
  glCompileShader(shader);
  GLint compiled = GL_FALSE;
  glGetShaderiv(shader, GL_COMPILE_STATUS, &compiled);
  if (compiled != GL_TRUE) {
    char log[512] = {};
    glGetShaderInfoLog(shader, sizeof(log) - 1, nullptr, log);
    log_error(log);
    glDeleteShader(shader);
    return 0;
  }
  return shader;
}

bool create_program(GlesState& state) {
  const GLuint vertex = compile_shader(GL_VERTEX_SHADER, kVertexShader);
  const GLuint fragment = compile_shader(GL_FRAGMENT_SHADER, kFragmentShader);
  if (vertex == 0 || fragment == 0) {
    if (vertex != 0) glDeleteShader(vertex);
    if (fragment != 0) glDeleteShader(fragment);
    return false;
  }
  const GLuint program = glCreateProgram();
  if (program == 0) {
    glDeleteShader(vertex);
    glDeleteShader(fragment);
    log_error("glCreateProgram failed");
    return false;
  }
  glAttachShader(program, vertex);
  glAttachShader(program, fragment);
  glBindAttribLocation(program, 0, "a_position");
  glLinkProgram(program);
  GLint linked = GL_FALSE;
  glGetProgramiv(program, GL_LINK_STATUS, &linked);
  glDeleteShader(vertex);
  glDeleteShader(fragment);
  if (linked != GL_TRUE) {
    char log[512] = {};
    glGetProgramInfoLog(program, sizeof(log) - 1, nullptr, log);
    log_error(log);
    glDeleteProgram(program);
    return false;
  }
  state.program = program;
  state.position_location = glGetAttribLocation(program, "a_position");
  state.color_location = glGetUniformLocation(program, "u_color");
  if (state.position_location < 0) {
    log_error("a_position attribute not found");
    return false;
  }
  return true;
}

bool create_vertex_buffer(GlesState& state) {
  const GLfloat vertices[] = {
      0.0f,  -0.6f,
      0.6f,  0.6f,
      -0.6f, 0.6f,
  };
  glGenBuffers(1, &state.vbo);
  if (state.vbo == 0) {
    log_error("glGenBuffers failed");
    return false;
  }
  glBindBuffer(GL_ARRAY_BUFFER, state.vbo);
  glBufferData(GL_ARRAY_BUFFER, sizeof(vertices), vertices, GL_STATIC_DRAW);
  return true;
}

bool create_offscreen_target(GlesState& state) {
  glGenTextures(1, &state.fbo_texture);
  if (state.fbo_texture == 0) {
    log_error("glGenTextures failed");
    return false;
  }
  glBindTexture(GL_TEXTURE_2D, state.fbo_texture);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
  glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 16, 16, 0, GL_RGBA,
               GL_UNSIGNED_BYTE, nullptr);
  glGenFramebuffers(1, &state.fbo);
  if (state.fbo == 0) {
    log_error("glGenFramebuffers failed");
    return false;
  }
  glBindFramebuffer(GL_FRAMEBUFFER, state.fbo);
  glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D,
                         state.fbo_texture, 0);
  if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) {
    log_error("offscreen framebuffer is incomplete");
  }
  // Render the visible frames to the default framebuffer.
  glBindFramebuffer(GL_FRAMEBUFFER, 0);
  return true;
}

/* Chooses the swap entry point from the system property
 * debug.perfcattle.test_swap ("core"/unset = eglSwapBuffers, "khr" =
 * eglSwapBuffersWithDamageKHR when EGL_KHR_swap_buffers_with_damage is
 * advertised and resolvable). Logs the selected path for device tests. */
void configure_swap_mode(GlesState& state) {
  char requested[PROP_VALUE_MAX] = {};
  const int length =
      __system_property_get("debug.perfcattle.test_swap", requested);
  bool want_khr = false;
  if (length > 0) {
    std::string value(requested, static_cast<size_t>(length));
    for (char& ch : value) {
      ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
    }
    want_khr = value == "khr";
  }
  if (!want_khr) {
    log_info("swap path: core (eglSwapBuffers)");
    return;
  }
  const char* extensions = eglQueryString(state.display, EGL_EXTENSIONS);
  const bool advertised = has_extension_token(
      extensions, "EGL_KHR_swap_buffers_with_damage");
  const auto proc = reinterpret_cast<PFNEGLSWAPBUFFERSWITHDAMAGEKHRPROC>(
      eglGetProcAddress("eglSwapBuffersWithDamageKHR"));
  if (advertised && proc != nullptr) {
    state.swap_with_damage = proc;
    log_info("swap path: khr (eglSwapBuffersWithDamageKHR)");
    return;
  }
  if (!advertised) {
    log_warn(
        "EGL_KHR_swap_buffers_with_damage not advertised; falling back to "
        "eglSwapBuffers");
  }
  else {
    log_warn(
        "eglSwapBuffersWithDamageKHR unavailable; falling back to "
        "eglSwapBuffers");
  }
  log_info("swap path: core (fallback)");
}

bool initialize_gles(GlesState& state, ANativeWindow* window) {
  state.display = eglGetDisplay(EGL_DEFAULT_DISPLAY);
  if (state.display == EGL_NO_DISPLAY) {
    log_error("eglGetDisplay failed");
    return false;
  }
  EGLint major = 0;
  EGLint minor = 0;
  if (eglInitialize(state.display, &major, &minor) != EGL_TRUE) {
    log_error("eglInitialize failed");
    return false;
  }
  const EGLint config_attribs[] = {
      EGL_RENDERABLE_TYPE, EGL_OPENGL_ES2_BIT,
      EGL_SURFACE_TYPE,    EGL_WINDOW_BIT,
      EGL_RED_SIZE,        8,
      EGL_GREEN_SIZE,      8,
      EGL_BLUE_SIZE,       8,
      EGL_ALPHA_SIZE,      8,
      EGL_NONE,
  };
  EGLint config_count = 0;
  if (eglChooseConfig(state.display, config_attribs, &state.config, 1,
                      &config_count) != EGL_TRUE ||
      config_count < 1) {
    log_error("eglChooseConfig failed");
    return false;
  }
  state.surface =
      eglCreateWindowSurface(state.display, state.config, window, nullptr);
  if (state.surface == EGL_NO_SURFACE) {
    log_error("eglCreateWindowSurface failed");
    return false;
  }
  const EGLint context_attribs[] = {
      EGL_CONTEXT_CLIENT_VERSION, 2,
      EGL_NONE,
  };
  state.context = eglCreateContext(state.display, state.config, EGL_NO_CONTEXT,
                                   context_attribs);
  if (state.context == EGL_NO_CONTEXT) {
    log_error("eglCreateContext failed");
    return false;
  }
  if (eglMakeCurrent(state.display, state.surface, state.surface,
                     state.context) != EGL_TRUE) {
    log_error("eglMakeCurrent failed");
    return false;
  }
  configure_swap_mode(state);

  const char* vendor = reinterpret_cast<const char*>(glGetString(GL_VENDOR));
  const char* renderer =
      reinterpret_cast<const char*>(glGetString(GL_RENDERER));
  const char* version = reinterpret_cast<const char*>(glGetString(GL_VERSION));
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "Using GLES: %s | %s | %s",
                      vendor != nullptr ? vendor : "",
                      renderer != nullptr ? renderer : "",
                      version != nullptr ? version : "");
  {
    // Surface the extension list so device-support questions (e.g. whether
    // GL_EXT_disjoint_timer_query is available for per-draw GPU timing) can
    // be answered directly from logcat.
    const char* extensions =
        reinterpret_cast<const char*>(glGetString(GL_EXTENSIONS));
    if (extensions != nullptr) {
      std::string list(extensions);
      for (size_t offset = 0; offset < list.size(); offset += 900) {
        __android_log_print(ANDROID_LOG_INFO, kLogTag, "GLES extensions[%zu]: %s",
                            offset, list.substr(offset, 900).c_str());
      }
    }
  }

  if (!create_program(state)) {
    return false;
  }
  if (!create_vertex_buffer(state)) {
    return false;
  }
  if (!create_offscreen_target(state)) {
    return false;
  }
  log_info("GLES initialized");
  return true;
}

bool draw_frame(GlesState& state, ANativeWindow* window) {
  int width = ANativeWindow_getWidth(window);
  int height = ANativeWindow_getHeight(window);
  if (width <= 0) {
    width = kDefaultWidth;
  }
  if (height <= 0) {
    height = kDefaultHeight;
  }

  const float phase = static_cast<float>(state.frame_count % 60) / 60.0f;
  glViewport(0, 0, width, height);
  glClearColor(0.1f, 0.2f + 0.3f * std::fabs(std::sin(phase * 3.14159265f)),
               0.3f, 1.0f);
  glClear(GL_COLOR_BUFFER_BIT);
  glUseProgram(state.program);
  glBindBuffer(GL_ARRAY_BUFFER, state.vbo);
  glEnableVertexAttribArray(static_cast<GLuint>(state.position_location));
  glVertexAttribPointer(static_cast<GLuint>(state.position_location), 2,
                        GL_FLOAT, GL_FALSE, 0, nullptr);
  if (state.color_location >= 0) {
    glUniform4f(state.color_location, 0.2f, 0.8f, 0.4f, 1.0f);
  }
  glDrawArrays(GL_TRIANGLES, 0, 3);
  if (state.swap_with_damage != nullptr) {
    EGLint rects[4] = {0, 0, width, height};
    if (state.swap_with_damage(state.display, state.surface, rects, 1) !=
        EGL_TRUE) {
      log_error("eglSwapBuffersWithDamageKHR failed");
      return false;
    }
  }
  else if (eglSwapBuffers(state.display, state.surface) != EGL_TRUE) {
    log_error("eglSwapBuffers failed");
    return false;
  }
  return true;
}

void cleanup_gles(GlesState& state) {
  if (state.display != EGL_NO_DISPLAY) {
    if (state.fbo != 0) {
      glDeleteFramebuffers(1, &state.fbo);
      state.fbo = 0;
    }
    if (state.fbo_texture != 0) {
      glDeleteTextures(1, &state.fbo_texture);
      state.fbo_texture = 0;
    }
    if (state.vbo != 0) {
      glDeleteBuffers(1, &state.vbo);
      state.vbo = 0;
    }
    if (state.program != 0) {
      glDeleteProgram(state.program);
      state.program = 0;
    }
    eglMakeCurrent(state.display, EGL_NO_SURFACE, EGL_NO_SURFACE,
                   EGL_NO_CONTEXT);
    if (state.surface != EGL_NO_SURFACE) {
      eglDestroySurface(state.display, state.surface);
      state.surface = EGL_NO_SURFACE;
    }
    if (state.context != EGL_NO_CONTEXT) {
      eglDestroyContext(state.display, state.context);
      state.context = EGL_NO_CONTEXT;
    }
    eglTerminate(state.display);
    state.display = EGL_NO_DISPLAY;
  }
  state = GlesState{};
}

void handle_cmd(android_app* app, int32_t cmd) {
  auto* state = static_cast<GlesState*>(app->userData);
  if (state == nullptr) {
    return;
  }
  switch (cmd) {
    case APP_CMD_INIT_WINDOW:
      if (app->window != nullptr) {
        state->window_ready = true;
        log_info("window ready");
      }
      break;
    case APP_CMD_TERM_WINDOW:
      state->window_ready = false;
      log_info("window terminated");
      break;
    case APP_CMD_DESTROY:
      state->exiting = true;
      break;
    default:
      break;
  }
}

}  // namespace

void android_main(android_app* app) {
  GlesState state;
  app->userData = &state;
  app->onAppCmd = handle_cmd;
  const int frame_limit = read_frame_limit();

  log_info("android_main started");

  while (!app->destroyRequested && !state.exiting) {
    int events = 0;
    android_poll_source* source = nullptr;
    const int timeout = state.window_ready ? 0 : -1;
    while (ALooper_pollOnce(timeout, nullptr, &events,
                            reinterpret_cast<void**>(&source)) >= 0) {
      if (source != nullptr) {
        source->process(app, source);
      }
      if (app->destroyRequested) {
        break;
      }
      break;
    }
    if (app->destroyRequested || state.exiting) {
      break;
    }
    if (!state.window_ready || app->window == nullptr) {
      continue;
    }
    if (state.failed) {
      state.exiting = true;
      ANativeActivity_finish(app->activity);
      break;
    }
    if (!state.initialized) {
      if (!initialize_gles(state, app->window)) {
        log_error("GLES initialization failed; exiting");
        state.failed = true;
        state.exiting = true;
        ANativeActivity_finish(app->activity);
        break;
      }
      state.initialized = true;
    }
    if (!draw_frame(state, app->window)) {
      log_error("draw_frame failed; exiting");
      state.failed = true;
      state.exiting = true;
      ANativeActivity_finish(app->activity);
      break;
    }
    ++state.frame_count;
    if (state.frame_count >= frame_limit) {
      log_info("reached frame limit; exiting");
      state.exiting = true;
      ANativeActivity_finish(app->activity);
    }
  }

  cleanup_gles(state);
  log_info("android_main exiting");
}
