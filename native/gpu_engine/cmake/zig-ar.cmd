@echo off
REM zig-ar.cmd - archiver wrapper for Zig (usable as CMAKE_AR).
REM
REM Resolves zig.exe from:
REM   1. %PC_ZIG% (an existing zig.exe path, or a directory that contains zig.exe)
REM   2. D:\tools\pypi_tools\ziglang\zig.exe
REM   3. zig.exe on PATH
REM
REM All arguments are forwarded to `zig ar`.

setlocal
set "ZIG="

if defined PC_ZIG (
  if exist "%PC_ZIG%\zig.exe" (
    set "ZIG=%PC_ZIG%\zig.exe"
  ) else if exist "%PC_ZIG%" (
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
  echo zig-ar: zig.exe not found ^(set PC_ZIG or add zig to PATH^) 1>&2
  exit /b 1
)

"%ZIG%" ar %*
exit /b %ERRORLEVEL%
