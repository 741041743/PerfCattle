#ifndef PERFCATTLE_GPU_TEST_STUB_EGL_EGL_H
#define PERFCATTLE_GPU_TEST_STUB_EGL_EGL_H

#include <cstdint>

typedef int32_t EGLint;
typedef unsigned int EGLBoolean;
typedef unsigned int EGLenum;
typedef void* EGLDisplay;
typedef void* EGLConfig;
typedef void* EGLSurface;
typedef void* EGLContext;
typedef void* EGLNativeWindowType;

#define EGL_FALSE 0
#define EGL_TRUE 1
#define EGL_NO_DISPLAY ((EGLDisplay)0)
#define EGL_NO_SURFACE ((EGLSurface)0)
#define EGL_NO_CONTEXT ((EGLContext)0)
#define EGL_WIDTH 0x3057
#define EGL_HEIGHT 0x3056

#endif  // PERFCATTLE_GPU_TEST_STUB_EGL_EGL_H
