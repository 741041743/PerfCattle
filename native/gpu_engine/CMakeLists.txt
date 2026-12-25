cmake_minimum_required(VERSION 3.25)

# GoogleTest's CMakeLists enables the C language for compiler detection, but
# gtest itself contains only C++ sources. When the zig C++ wrapper is used on a
# machine without MSVC, reuse it for CMake's C compiler probe so configuration
# stays offline and self-contained.
if(NOT DEFINED CMAKE_C_COMPILER
   AND DEFINED CMAKE_CXX_COMPILER
   AND CMAKE_CXX_COMPILER MATCHES "zig-cxx")
  set(CMAKE_C_COMPILER "${CMAKE_CXX_COMPILER}" CACHE FILEPATH
      "C compiler probe reusing the zig C++ wrapper")
endif()

# The zig C++ wrapper has no CMake-detected archiver; `zig ar` provides one.
# This must be set before project() so CMake's archive rule templates use it.
if(DEFINED CMAKE_CXX_COMPILER
   AND CMAKE_CXX_COMPILER MATCHES "zig-cxx"
   AND (NOT CMAKE_AR OR CMAKE_AR MATCHES "NOTFOUND"))
  set(CMAKE_AR "${CMAKE_CURRENT_SOURCE_DIR}/cmake/zig-ar.cmd"
      CACHE FILEPATH "Archiver for the zig toolchain" FORCE)
endif()

project(perfcattle_gpu LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(MSVC)
  # Keep the native binaries/portable package self-contained: no VC runtime
  # redistributable DLLs are needed on the target machine.
  set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
endif()

include(CTest)
enable_testing()

if(ANDROID)
  # Android native Vulkan capture layer. The layer chains to the platform
  # loader/implementation and observes calls; see native/README.md.
  add_library(VkLayer_perfcattle_capture SHARED
    vulkan/vk_layer.cpp
    vulkan/vk_capture_state.cpp
    capture/capture_schema.cpp
    capture/capture_writer.cpp
  )
  target_include_directories(VkLayer_perfcattle_capture PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/vulkan
    ${CMAKE_CURRENT_SOURCE_DIR}/capture
    ${CMAKE_CURRENT_SOURCE_DIR}/third_party
  )
  target_compile_options(VkLayer_perfcattle_capture PRIVATE
    -Wall -Wextra -Wno-unused-parameter
    -fvisibility=hidden -ffunction-sections -fdata-sections
  )
  target_link_options(VkLayer_perfcattle_capture PRIVATE
    -Wl,--gc-sections
  )
  target_link_libraries(VkLayer_perfcattle_capture PRIVATE
    vulkan
    log
  )
  # Produced artifact: libVkLayer_perfcattle_capture.so
  set_target_properties(VkLayer_perfcattle_capture PROPERTIES
    OUTPUT_NAME "VkLayer_perfcattle_capture"
  )

  # Android GLES/EGL capture layer. Loaded by the platform libEGL through the
  # Android GLES layer ABI (AndroidGLESLayer_Initialize /
  # AndroidGLESLayer_GetProcAddress). See native/README.md.
  add_library(GLESLayer_perfcattle_capture SHARED
    gles/egl_hook.cpp
    gles/gles_capture_state.cpp
    capture/capture_schema.cpp
    capture/capture_writer.cpp
  )
  target_include_directories(GLESLayer_perfcattle_capture PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/gles
    ${CMAKE_CURRENT_SOURCE_DIR}/capture
    ${CMAKE_CURRENT_SOURCE_DIR}/third_party
  )
  target_compile_options(GLESLayer_perfcattle_capture PRIVATE
    -Wall -Wextra -Wno-unused-parameter
    -fvisibility=hidden -ffunction-sections -fdata-sections
  )
  target_link_options(GLESLayer_perfcattle_capture PRIVATE
    -Wl,--gc-sections
  )
  target_link_libraries(GLESLayer_perfcattle_capture PRIVATE
    log
  )
  # Produced artifact: libGLESLayer_perfcattle_capture.so
  set_target_properties(GLESLayer_perfcattle_capture PROPERTIES
    OUTPUT_NAME "GLESLayer_perfcattle_capture"
  )
  return()
endif()

# zig c++ does not receive -L from link_directories(), so resolve SDK import
# libraries to absolute paths (see native/README.md). Prefer the newest
# installed Windows 10/11 SDK unless the caller pinned PC_WINSDK_LIB_DIR.
if(NOT PC_WINSDK_LIB_DIR)
  file(GLOB _pc_sdk_lib_dirs LIST_DIRECTORIES true
       "C:/Program Files (x86)/Windows Kits/10/Lib/10.*/um/x64")
  if(_pc_sdk_lib_dirs)
    list(SORT _pc_sdk_lib_dirs COMPARE NATURAL ORDER DESCENDING)
    list(GET _pc_sdk_lib_dirs 0 PC_WINSDK_LIB_DIR)
  else()
    set(PC_WINSDK_LIB_DIR
        "C:/Program Files (x86)/Windows Kits/10/Lib/10.0.22621.0/um/x64")
  endif()
endif()
find_library(D3D11_LIB NAMES d3d11 HINTS "${PC_WINSDK_LIB_DIR}" REQUIRED)
find_library(D3D12_LIB NAMES d3d12 HINTS "${PC_WINSDK_LIB_DIR}" REQUIRED)
find_library(DXGI_LIB NAMES dxgi HINTS "${PC_WINSDK_LIB_DIR}" REQUIRED)
find_library(D3DCOMPILER_LIB NAMES d3dcompiler HINTS "${PC_WINSDK_LIB_DIR}" REQUIRED)
# MSVC headers only declare IID_* symbols; their definitions come from
# dxguid.lib (MinGW's headers inline them, so the GNU link stays unchanged).
if(MSVC)
  find_library(DXGUID_LIB NAMES dxguid HINTS "${PC_WINSDK_LIB_DIR}" REQUIRED)
else()
  set(DXGUID_LIB "")
endif()

add_library(perfcattle_gpu_common STATIC
  common/result.cpp
  common/gpu_api.cpp
)
target_include_directories(perfcattle_gpu_common PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include
  ${CMAKE_CURRENT_SOURCE_DIR}/common
)

add_library(perfcattle_gpu_capture STATIC
  capture/capture_schema.cpp
  capture/capture_writer.cpp
  replay/capture_reader.cpp
  replay/d3d11_replay.cpp
)
target_include_directories(perfcattle_gpu_capture PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/replay
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(perfcattle_gpu_capture PUBLIC
  perfcattle_gpu_common
)

# Platform-independent Vulkan capture recorder state (unit-tested on the host,
# compiled into the Android layer as well).
add_library(perfcattle_gpu_vulkan_state STATIC
  vulkan/vk_capture_state.cpp
)
target_include_directories(perfcattle_gpu_vulkan_state PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/vulkan
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(perfcattle_gpu_vulkan_state PUBLIC
  perfcattle_gpu_capture
)

# Platform-independent GLES/EGL capture recorder state (unit-tested on the
# host, compiled into the Android GLES layer as well).
add_library(perfcattle_gpu_gles_state STATIC
  gles/gles_capture_state.cpp
)
target_include_directories(perfcattle_gpu_gles_state PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/gles
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(perfcattle_gpu_gles_state PUBLIC
  perfcattle_gpu_capture
)

add_library(perfcattle_gpu_control STATIC
  control/pipe_protocol.cpp
  control/target_process.cpp
)
target_include_directories(perfcattle_gpu_control PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/control
  ${CMAKE_CURRENT_SOURCE_DIR}/common
)
target_link_libraries(perfcattle_gpu_control PUBLIC
  perfcattle_gpu_common
)

add_library(perfcattle_gpu SHARED
  common/gpu_abi.cpp
)
set_target_properties(perfcattle_gpu PROPERTIES
  PREFIX ""
  IMPORT_PREFIX ""
)
target_compile_definitions(perfcattle_gpu PRIVATE PC_GPU_BUILDING)
target_include_directories(perfcattle_gpu PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include
)
target_include_directories(perfcattle_gpu PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/common
  ${CMAKE_CURRENT_SOURCE_DIR}/control
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/replay
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(perfcattle_gpu PRIVATE
  perfcattle_gpu_common
  perfcattle_gpu_capture
  perfcattle_gpu_control
  ${D3D11_LIB}
  ${D3D12_LIB}
  ${DXGI_LIB}
  ${DXGUID_LIB}
)

# Injected into the captured target process. Must not depend on the
# perfcattle_gpu DLL (only the static capture/control/common libraries).
add_library(perfcattle_gpu_hook SHARED
  common/hook_entry.cpp
  d3d11/d3d11_hook.cpp
  d3d11/d3d11_proxy_device.cpp
  d3d11/d3d11_proxy_context.cpp
  d3d11/d3d11_capture_state.cpp
  d3d12/d3d12_hook.cpp
  d3d12/d3d12_proxy.cpp
  d3d12/d3d12_capture_state.cpp
)
set_target_properties(perfcattle_gpu_hook PROPERTIES
  PREFIX ""
  IMPORT_PREFIX ""
)
target_include_directories(perfcattle_gpu_hook PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/d3d11
  ${CMAKE_CURRENT_SOURCE_DIR}/d3d12
  ${CMAKE_CURRENT_SOURCE_DIR}/include
  ${CMAKE_CURRENT_SOURCE_DIR}/common
  ${CMAKE_CURRENT_SOURCE_DIR}/control
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/replay
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(perfcattle_gpu_hook PRIVATE
  perfcattle_gpu_capture
  perfcattle_gpu_control
  perfcattle_gpu_common
  ${D3D11_LIB}
  ${D3D12_LIB}
  ${DXGI_LIB}
  ${DXGUID_LIB}
)

add_executable(gpu_capture
  cli/gpu_capture_main.cpp
)
target_include_directories(gpu_capture PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/common
  ${CMAKE_CURRENT_SOURCE_DIR}/control
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/replay
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(gpu_capture PRIVATE
  perfcattle_gpu
  perfcattle_gpu_control
  perfcattle_gpu_capture
  perfcattle_gpu_common
)

# Test helper used by controller tests; not registered as a CTest test itself.
add_executable(pipe_client_helper
  tests/pipe_client_helper.cpp
)
target_link_libraries(pipe_client_helper PRIVATE
  perfcattle_gpu_control
)

# Synthetic D3D11 target used by the capture end-to-end test; not registered
# as a CTest test itself.
add_executable(d3d11_triangle
  tests/d3d11_triangle.cpp
)
target_link_libraries(d3d11_triangle PRIVATE
  ${D3D11_LIB}
  ${DXGI_LIB}
  ${D3DCOMPILER_LIB}
  ${DXGUID_LIB}
)

# Synthetic D3D12 target used by the capture end-to-end test; not registered
# as a CTest test itself.
add_executable(d3d12_triangle
  tests/d3d12_triangle.cpp
)
target_link_libraries(d3d12_triangle PRIVATE
  ${D3D12_LIB}
  ${DXGI_LIB}
  ${D3DCOMPILER_LIB}
  ${DXGUID_LIB}
)

# Host-side Android adb control/deploy helpers (pure command plans plus an
# injectable controller), compiled into Windows builds and the gpu_android CLI.
add_library(perfcattle_gpu_android STATIC
  android/android_control.cpp
  android/android_deployer.cpp
)
target_include_directories(perfcattle_gpu_android PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/android
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/replay
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(perfcattle_gpu_android PUBLIC
  perfcattle_gpu_capture
  perfcattle_gpu_common
)

add_executable(gpu_android
  cli/gpu_android_main.cpp
)
target_include_directories(gpu_android PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/include
  ${CMAKE_CURRENT_SOURCE_DIR}/common
)
target_link_libraries(gpu_android PRIVATE
  perfcattle_gpu_android
  perfcattle_gpu_capture
  perfcattle_gpu_common
)

# gpu_replay exports capture JSON through the static capture/replay libraries
# and does not link perfcattle_gpu (or load its DLL).
add_executable(gpu_replay
  cli/gpu_replay_main.cpp
)
target_include_directories(gpu_replay PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/include
  ${CMAKE_CURRENT_SOURCE_DIR}/common
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/replay
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_link_libraries(gpu_replay PRIVATE
  perfcattle_gpu_capture
  perfcattle_gpu_common
)

if(BUILD_TESTING)
  include(FetchContent)
  set(INSTALL_GTEST OFF CACHE BOOL "" FORCE)
  set(BUILD_GMOCK OFF CACHE BOOL "" FORCE)
  set(gtest_force_shared_crt ON CACHE BOOL "" FORCE)
  # Offline test builds: FetchContent honors FETCHCONTENT_SOURCE_DIR_GOOGLETEST
  # and skips the GitHub download entirely. Candidate order matches
  # scripts/check_native_toolchain.ps1's GoogleTest diagnostic:
  #   1. FETCHCONTENT_SOURCE_DIR_GOOGLETEST env var
  #   2. PC_GOOGLETEST_SOURCE env var
  #   3. <repo>/third_party/googletest-1.15.2
  #   4. <repo>/native/third_party/googletest-1.15.2
  #   5. D:/tools/third_party/googletest-1.15.2 (known local cache)
  # Packaging builds pass -DBUILD_TESTING=OFF and never need GoogleTest at all.
  if(NOT FETCHCONTENT_SOURCE_DIR_GOOGLETEST)
    set(_pc_googletest_candidates "")
    if(DEFINED ENV{FETCHCONTENT_SOURCE_DIR_GOOGLETEST} AND
       NOT "$ENV{FETCHCONTENT_SOURCE_DIR_GOOGLETEST}" STREQUAL "")
      list(APPEND _pc_googletest_candidates
           "$ENV{FETCHCONTENT_SOURCE_DIR_GOOGLETEST}")
    endif()
    if(DEFINED ENV{PC_GOOGLETEST_SOURCE} AND
       NOT "$ENV{PC_GOOGLETEST_SOURCE}" STREQUAL "")
      list(APPEND _pc_googletest_candidates "$ENV{PC_GOOGLETEST_SOURCE}")
    endif()
    list(APPEND _pc_googletest_candidates
         "${CMAKE_CURRENT_SOURCE_DIR}/../../third_party/googletest-1.15.2"
         "${CMAKE_CURRENT_SOURCE_DIR}/../third_party/googletest-1.15.2"
         "D:/tools/third_party/googletest-1.15.2")
    foreach(_pc_googletest_candidate IN LISTS _pc_googletest_candidates)
      if(EXISTS "${_pc_googletest_candidate}/CMakeLists.txt" AND
         EXISTS "${_pc_googletest_candidate}/googletest/CMakeLists.txt")
        get_filename_component(_pc_googletest_resolved
                               "${_pc_googletest_candidate}" ABSOLUTE)
        set(FETCHCONTENT_SOURCE_DIR_GOOGLETEST
            "${_pc_googletest_resolved}"
            CACHE PATH "Local googletest source for offline test builds" FORCE)
        message(STATUS "Using local GoogleTest source: ${_pc_googletest_resolved}")
        break()
      endif()
    endforeach()
    unset(_pc_googletest_candidates)
    unset(_pc_googletest_candidate)
    unset(_pc_googletest_resolved)
  endif()
  FetchContent_Declare(
    googletest
    URL https://github.com/google/googletest/archive/refs/tags/v1.15.2.zip
  )
  FetchContent_MakeAvailable(googletest)

  add_executable(test_result
    tests/test_result.cpp
  )
  target_link_libraries(test_result PRIVATE
    perfcattle_gpu
    GTest::gtest_main
  )
  add_test(NAME test_result COMMAND test_result)

  add_executable(test_capture_schema
    tests/test_capture_schema.cpp
  )
  target_link_libraries(test_capture_schema PRIVATE
    perfcattle_gpu_capture
    GTest::gtest_main
  )
  add_test(NAME test_capture_schema COMMAND test_capture_schema)

  add_executable(test_d3d11_records
    tests/test_d3d11_records.cpp
    d3d11/d3d11_capture_state.cpp
  )
  target_include_directories(test_d3d11_records PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/d3d11
  )
  target_link_libraries(test_d3d11_records PRIVATE
    perfcattle_gpu_capture
    GTest::gtest_main
  )
  add_test(NAME test_d3d11_records COMMAND test_d3d11_records)

  add_executable(test_vulkan_records
    tests/test_vulkan_records.cpp
  )
  target_link_libraries(test_vulkan_records PRIVATE
    perfcattle_gpu_vulkan_state
    perfcattle_gpu_capture
    GTest::gtest_main
  )
  add_test(NAME test_vulkan_records COMMAND test_vulkan_records)

  add_executable(test_gles_records
    tests/test_gles_records.cpp
  )
  target_link_libraries(test_gles_records PRIVATE
    perfcattle_gpu_gles_state
    perfcattle_gpu_capture
    GTest::gtest_main
  )
  add_test(NAME test_gles_records COMMAND test_gles_records)

  # Host tests for the Android GLES layer ABI, wrappers and lifecycle using
  # stub Android/EGL/GLES headers and a test-only reset seam.
  add_executable(test_gles_layer
    tests/test_gles_layer.cpp
    gles/egl_hook.cpp
  )
  target_compile_definitions(test_gles_layer PRIVATE
    PERFCATTLE_GLES_LAYER_TESTING
  )
  target_include_directories(test_gles_layer PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/tests/gles_layer_stubs
    ${CMAKE_CURRENT_SOURCE_DIR}/gles
    ${CMAKE_CURRENT_SOURCE_DIR}/capture
    ${CMAKE_CURRENT_SOURCE_DIR}/third_party
  )
  target_link_libraries(test_gles_layer PRIVATE
    perfcattle_gpu_gles_state
    perfcattle_gpu_capture
    GTest::gtest_main
  )
  add_test(NAME test_gles_layer COMMAND test_gles_layer)

  add_executable(test_android_deployer
    tests/test_android_deployer.cpp
  )
  target_link_libraries(test_android_deployer PRIVATE
    perfcattle_gpu_android
    perfcattle_gpu_capture
    perfcattle_gpu_common
    GTest::gtest_main
  )
  add_test(NAME test_android_deployer COMMAND test_android_deployer)

  add_executable(test_d3d11_hooks
    tests/test_d3d11_hooks.cpp
    d3d11/d3d11_proxy_device.cpp
    d3d11/d3d11_proxy_context.cpp
    d3d11/d3d11_capture_state.cpp
  )
  target_include_directories(test_d3d11_hooks PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/d3d11
  )
  target_link_libraries(test_d3d11_hooks PRIVATE
    perfcattle_gpu_capture
    ${D3D11_LIB}
    ${DXGI_LIB}
    ${DXGUID_LIB}
    GTest::gtest_main
  )
  add_test(NAME test_d3d11_hooks COMMAND test_d3d11_hooks)

  add_executable(test_d3d12_records
    tests/test_d3d12_records.cpp
    d3d12/d3d12_capture_state.cpp
  )
  target_include_directories(test_d3d12_records PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/d3d12
  )
  target_link_libraries(test_d3d12_records PRIVATE
    perfcattle_gpu_capture
    GTest::gtest_main
  )
  add_test(NAME test_d3d12_records COMMAND test_d3d12_records)

  add_executable(test_d3d12_hooks
    tests/test_d3d12_hooks.cpp
    d3d12/d3d12_proxy.cpp
    d3d12/d3d12_capture_state.cpp
    d3d12/d3d12_hook.cpp
  )
  target_include_directories(test_d3d12_hooks PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/d3d12
    ${CMAKE_CURRENT_SOURCE_DIR}/common
  )
  target_link_libraries(test_d3d12_hooks PRIVATE
    perfcattle_gpu_capture
    perfcattle_gpu_control
    perfcattle_gpu_common
    ${D3D12_LIB}
    ${DXGI_LIB}
    ${DXGUID_LIB}
    GTest::gtest_main
  )
  add_test(NAME test_d3d12_hooks COMMAND test_d3d12_hooks)

  add_executable(test_pipe_protocol
    tests/test_pipe_protocol.cpp
  )
  target_link_libraries(test_pipe_protocol PRIVATE
    perfcattle_gpu_control
    GTest::gtest_main
  )
  add_test(NAME test_pipe_protocol COMMAND test_pipe_protocol)

  add_executable(test_target_process
    tests/test_target_process.cpp
  )
  target_link_libraries(test_target_process PRIVATE
    perfcattle_gpu_control
    perfcattle_gpu
    GTest::gtest_main
  )
  add_dependencies(test_target_process pipe_client_helper)
  add_test(NAME test_target_process COMMAND test_target_process)

  function(pc_add_cli_contract_test name cli mode)
    add_test(
      NAME ${name}
      COMMAND ${CMAKE_COMMAND}
        "-DCLI=$<TARGET_FILE:${cli}>"
        "-DMODE=${mode}"
        -P "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli_contract.cmake"
    )
  endfunction()

  pc_add_cli_contract_test(gpu_replay_version gpu_replay version)
  pc_add_cli_contract_test(gpu_android_version gpu_android version)
  pc_add_cli_contract_test(gpu_capture_probe_d3d11 gpu_capture probe)
  pc_add_cli_contract_test(gpu_capture_probe_d3d12 gpu_capture probe_d3d12)
  pc_add_cli_contract_test(gpu_capture_rejects_unsupported_api gpu_capture
                           invalid_api)
  pc_add_cli_contract_test(gpu_capture_rejects_unknown_args gpu_capture invalid)
  pc_add_cli_contract_test(gpu_capture_rejects_invalid_numbers gpu_capture
                           invalid_numbers)
  pc_add_cli_contract_test(gpu_replay_rejects_unknown_args gpu_replay invalid)

  add_executable(test_replay
    tests/test_replay.cpp
  )
  target_link_libraries(test_replay PRIVATE
    perfcattle_gpu_capture
    perfcattle_gpu_common
    GTest::gtest_main
  )
  add_dependencies(test_replay gpu_replay)
  add_test(NAME test_replay COMMAND test_replay)

  add_executable(test_d3d11_e2e
    tests/test_d3d11_e2e.cpp
  )
  target_link_libraries(test_d3d11_e2e PRIVATE
    perfcattle_gpu_capture
    perfcattle_gpu_control
    ${DXGUID_LIB}
    GTest::gtest_main
  )
  add_dependencies(test_d3d11_e2e
    gpu_capture
    d3d11_triangle
    perfcattle_gpu_hook
  )
  add_test(NAME test_d3d11_e2e COMMAND test_d3d11_e2e)
  set_tests_properties(test_d3d11_e2e PROPERTIES TIMEOUT 120)

  add_executable(test_d3d12_e2e
    tests/test_d3d12_e2e.cpp
  )
  target_link_libraries(test_d3d12_e2e PRIVATE
    perfcattle_gpu_capture
    perfcattle_gpu_control
    ${DXGUID_LIB}
    GTest::gtest_main
  )
  add_dependencies(test_d3d12_e2e
    gpu_capture
    gpu_replay
    d3d11_triangle
    d3d12_triangle
    perfcattle_gpu_hook
  )
  add_test(NAME test_d3d12_e2e COMMAND test_d3d12_e2e)
  set_tests_properties(test_d3d12_e2e PROPERTIES TIMEOUT 120)
endif()
