cmake_minimum_required(VERSION 3.25)

project(perfcattle_gles_testapp LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT ANDROID)
  message(FATAL_ERROR "perfcattle_gles_testapp is built for Android only")
endif()

if(NOT DEFINED ANDROID_NDK)
  if(DEFINED CMAKE_ANDROID_NDK)
    set(ANDROID_NDK "${CMAKE_ANDROID_NDK}")
  else()
    message(FATAL_ERROR "ANDROID_NDK is not defined by the toolchain")
  endif()
endif()

set(APP_GLUE_DIR "${ANDROID_NDK}/sources/android/native_app_glue")
if(NOT EXISTS "${APP_GLUE_DIR}/android_native_app_glue.c")
  message(FATAL_ERROR "android_native_app_glue.c not found in ${APP_GLUE_DIR}")
endif()

add_library(gltest SHARED
  main.cpp
  "${APP_GLUE_DIR}/android_native_app_glue.c"
)
target_include_directories(gltest PRIVATE
  "${APP_GLUE_DIR}"
)
target_compile_options(gltest PRIVATE
  -Wall -Wextra -Wno-unused-parameter
)
# NativeActivity's entry point is resolved by the Android framework via dlsym,
# so keep it from being garbage-collected by the linker.
target_link_options(gltest PRIVATE
  "-u ANativeActivity_onCreate"
  -Wl,--gc-sections
)
target_link_libraries(gltest PRIVATE
  android
  log
  EGL
  GLESv2
)
set_target_properties(gltest PROPERTIES
  OUTPUT_NAME "gltest"
)
