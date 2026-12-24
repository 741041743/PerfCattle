# PerfCattle Native Toolchain

This directory contains the native C++ GPU engine (`native/gpu_engine/`) and its
Windows toolchain documentation. The engine is built with CMake + Ninja and
links against D3D11/DXGI/D3DCompiler from the Windows SDK.

## Verified installed toolchain (this development machine)

The machine is **non-administrator** and does not have MSVC Build Tools
installed. The Visual Studio Installer path from the original plan could not be
used (UAC/admin rights are unavailable), so a portable toolchain under
`D:\tools\pypi_tools` is used instead. This is the supported fallback on this
machine; `scripts/check_native_toolchain.ps1` also detects and accepts a real
MSVC installation (`cl.exe` + `link.exe` via PATH or vswhere) when present.

| Tool | Version | Absolute path |
| --- | --- | --- |
| CMake | 4.5.1 | `D:\tools\pypi_tools\cmake\data\bin\cmake.exe` |
| Ninja | 1.13.2 | `D:\tools\pypi_tools\bin\ninja.exe` |
| C++ compiler (zig c++) | zig 0.17.1 | `D:\tools\pypi_tools\ziglang\zig.exe` (invoked as `zig.exe c++`) |
| Windows SDK | 10.0.22621.0 | Headers: `C:\Program Files (x86)\Windows Kits\10\Include\10.0.22621.0`; libs: `C:\Program Files (x86)\Windows Kits\10\Lib\10.0.22621.0\um\x64` |

Notes:

- Do **not** use `D:\tools\pypi_tools\bin\cmake.exe`: it is a pip console-script
  stub that fails without `PYTHONPATH`. Always use
  `D:\tools\pypi_tools\cmake\data\bin\cmake.exe` (or add that directory to PATH).
- `zig c++` can compile and link Windows C++ programs and consumes the Windows
  SDK import libraries (`d3d11.lib`, `dxgi.lib`, `d3dcompiler.lib`) directly
  from the SDK x64 lib directory.
- `native/toolchain/requirements.txt` pins the same versions for documentation /
  optional PyPI bootstrap (`cmake==4.5.1`, `ninja==1.13.2`, `ziglang==0.17.1`).
  It is not needed on this machine because the tools are already on `D:`.

## Check the toolchain

```powershell
powershell -ExecutionPolicy Bypass -File scripts/check_native_toolchain.ps1
```

Expected output on this machine:

```text
MSVC: unavailable (not found; fallback: zig c++ 0.17.1)
Windows SDK: 10.0.22621.0
CMake: 4.5.1
Ninja: 1.13.2
Toolchain: PASS
```

The script exits non-zero and prints `MISSING: ...` lines plus
`Toolchain: FAIL` when CMake (< 3.25), Ninja (< 1.11), a C++ compiler, or the
Windows SDK D3D11 headers/libs (`d3d11.h`, `d3d11.lib`) are missing. If MSVC is
used, `link.exe` must be present; with zig/clang++/g++ it is not required, but
the Windows SDK headers/libs still are.

## Compiler wrapper: `scripts/zig-cxx.cmd`

`scripts/zig-cxx.cmd` forwards `%*` to `zig.exe c++` and resolves `zig.exe` from:

1. `%PC_ZIG%` (a `zig.exe` path or a directory containing `zig.exe`),
2. `D:\tools\pypi_tools\ziglang\zig.exe`,
3. `zig.exe` on `PATH`.

It is intended to be passed to CMake as `CMAKE_CXX_COMPILER`. Manual example:

```bat
scripts\zig-cxx.cmd main.cpp -o out.exe -L "C:/Program Files (x86)/Windows Kits/10/Lib/10.0.22621.0/um/x64" -ld3d11 -ldxgi -ld3dcompiler
```

## Configure, build, and test (used by later tasks)

Add the tool directories to `PATH` for the current shell (or invoke full paths):

```powershell
$env:PATH = "D:\tools\pypi_tools\cmake\data\bin;D:\tools\pypi_tools\bin;$env:PATH"
```

From the repository root:

```powershell
cmake -S native/gpu_engine -B native/build -G Ninja -DCMAKE_BUILD_TYPE=Debug -DCMAKE_CXX_COMPILER="$PWD/scripts/zig-cxx.cmd"
cmake --build native/build
ctest --test-dir native/build --output-on-failure
```

Important CMake + zig note: CMake's `link_directories()` does not pass `-L`
through to `zig c++`. Resolve SDK libraries with full paths instead, for
example:

```cmake
find_library(D3D11_LIB NAMES d3d11 HINTS "C:/Program Files (x86)/Windows Kits/10/Lib/10.0.22621.0/um/x64" REQUIRED)
target_link_libraries(<target> PRIVATE ${D3D11_LIB})
```

Generated build artifacts stay under `native/build/` and `native/out/`, which
are ignored by `.gitignore` along with native DLL/EXE/OBJ/PDB/EXP/LIB/A/ILK
outputs.
