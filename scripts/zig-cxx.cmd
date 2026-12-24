@echo off
REM zig-cxx.cmd - C++ compiler wrapper for Zig (usable as CMAKE_CXX_COMPILER).
REM
REM Resolves zig.exe from:
REM   1. %PC_ZIG% (an existing zig.exe path, or a directory that contains zig.exe)
REM   2. D:\tools\pypi_tools\ziglang\zig.exe
REM   3. zig.exe on PATH
REM
REM All arguments are forwarded to `zig c++`:
REM   scripts\zig-cxx.cmd main.cpp -o out.exe -L "..." -ld3d11
REM
REM From CMake:
REM   cmake -S native/gpu_engine -B native/build -G Ninja ^
REM     -DCMAKE_BUILD_TYPE=Debug ^
REM     -DCMAKE_CXX_COMPILER=<repo>/scripts/zig-cxx.cmd

setlocal
set "ZIG="

if defined PC_ZIG (
  if exist "%PC_ZIG%\zig.exe" (
    set "ZIG=%PC_ZIG%\zig.exe"
  ) else if exist "%PC_ZIG%" (
    REM Only accept a file path here (e.g. PC_ZIG=...\zig.exe); a directory
    REM without zig.exe must fall through to the D: and PATH lookups.
    for %%I in ("%PC_ZIG%") do if /i "%%~xI"==".exe" set "ZIG=%PC_ZIG%"
  )
)

if not defined ZIG (
  if exist "D:\tools\pypi_tools\ziglang\zig.exe" (
    set "ZIG=D:\tools\pypi_tools\ziglang\zig.exe"
  )
)

if not defined ZIG (
  for %%I in (zig.exe) do if not "%%~$PATH:I"=="" set "ZIG=%%~$PATH:I"
)

if not defined ZIG (
  echo zig-cxx: zig.exe not found ^(set PC_ZIG or add zig to PATH^) 1>&2
  exit /b 1
)

"%ZIG%" c++ %*
exit /b %ERRORLEVEL%
