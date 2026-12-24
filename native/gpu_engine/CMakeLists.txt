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

include(CTest)
enable_testing()

# zig c++ does not receive -L from link_directories(), so resolve SDK import
# libraries to absolute paths (see native/README.md).
set(PC_WINSDK_LIB_DIR
    "C:/Program Files (x86)/Windows Kits/10/Lib/10.0.22621.0/um/x64")
find_library(D3D11_LIB NAMES d3d11 HINTS "${PC_WINSDK_LIB_DIR}" REQUIRED)
find_library(DXGI_LIB NAMES dxgi HINTS "${PC_WINSDK_LIB_DIR}" REQUIRED)

add_library(perfcattle_gpu_common STATIC
  common/result.cpp
)
target_include_directories(perfcattle_gpu_common PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include
  ${CMAKE_CURRENT_SOURCE_DIR}/common
)

add_library(perfcattle_gpu_capture STATIC
  capture/capture_schema.cpp
  capture/capture_writer.cpp
  replay/capture_reader.cpp
)
target_include_directories(perfcattle_gpu_capture PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/capture
  ${CMAKE_CURRENT_SOURCE_DIR}/replay
  ${CMAKE_CURRENT_SOURCE_DIR}/third_party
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
)
target_link_libraries(perfcattle_gpu PRIVATE
  perfcattle_gpu_common
  perfcattle_gpu_capture
  perfcattle_gpu_control
  ${D3D11_LIB}
  ${DXGI_LIB}
)

add_executable(gpu_capture
  cli/gpu_capture_main.cpp
)
target_link_libraries(gpu_capture PRIVATE perfcattle_gpu)

# Test helper used by controller tests; not registered as a CTest test itself.
add_executable(pipe_client_helper
  tests/pipe_client_helper.cpp
)
target_link_libraries(pipe_client_helper PRIVATE
  perfcattle_gpu_control
)

# gpu_replay currently only prints the compile-time schema version and does not
# call into the engine, so it does not link perfcattle_gpu (or load its DLL).
add_executable(gpu_replay
  cli/gpu_replay_main.cpp
)
target_include_directories(gpu_replay PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/include
)

if(BUILD_TESTING)
  include(FetchContent)
  set(INSTALL_GTEST OFF CACHE BOOL "" FORCE)
  set(BUILD_GMOCK OFF CACHE BOOL "" FORCE)
  set(gtest_force_shared_crt ON CACHE BOOL "" FORCE)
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
  pc_add_cli_contract_test(gpu_capture_probe_d3d11 gpu_capture probe)
  pc_add_cli_contract_test(gpu_capture_rejects_unknown_args gpu_capture invalid)
  pc_add_cli_contract_test(gpu_replay_rejects_unknown_args gpu_replay invalid)
endif()
