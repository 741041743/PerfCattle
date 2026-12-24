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
| Python (build environment) | 3.13.15 | `C:\Users\ASUS\AppData\Local\Programs\Python\Python313\python.exe` (minimum 3.10) |

Notes:

- Do **not** use `D:\tools\pypi_tools\bin\cmake.exe`: it is a pip console-script
  stub that fails without `PYTHONPATH`. Always use
  `D:\tools\pypi_tools\cmake\data\bin\cmake.exe` (or add that directory to PATH).
- `zig c++` can compile and link Windows C++ programs and consumes the Windows
  SDK import libraries (`d3d11.lib`, `dxgi.lib`, `d3dcompiler.lib`) directly
  from the SDK x64 lib directory.
- `native/toolchain/requirements.txt` records the same verified portable-tool
  versions as optional PyPI bootstrap documentation (`cmake==4.5.1`,
  `ninja==1.13.2`, `ziglang==0.17.1`). It is not a required pip step and is not
  needed on this machine because the tools are already on `D:`.
- Every CMake/Ninja/Python/compiler candidate is executed and version-checked
  before it is accepted; a candidate that exits non-zero, fails to run, has no
  recognized version banner, or is too old is skipped and the next candidate is
  tried. PATH candidates are tried first, then the known portable
  `D:\tools\pypi_tools` paths, so a broken earlier PATH entry (like the pip
  cmake stub) cannot shadow a working tool.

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
Python: 3.13.15
Toolchain: PASS
```

The script exits non-zero and prints `MISSING: ...` lines plus
`Toolchain: FAIL` when CMake (< 3.25), Ninja (< 1.11), the Windows SDK D3D11
headers/libs (`d3d11.h`, `d3d11.lib`), or Python (< 3.10, located via
`python`/`python3`/`py -3` on PATH or default install locations such as
`%LocalAppData%\Programs\Python\Python*` and `C:\Program Files\Python*`) is
missing. If MSVC is used, `link.exe` must be
present; with zig/clang++/g++ it is not required, but the Windows SDK
headers/libs still are. Candidate resolution only reports `MISSING:` after all
candidates have been tried and rejected (including the status of each tried
location in the diagnostic).
clang++/g++ candidates are only accepted when `--version` exits 0 and prints a
recognized `clang version ...` / `g++ ... <version>` banner; otherwise the
search continues (same semantics as zig).

Automated positive/negative smoke test (normal PASS with `Python:` line,
broken cmake/ninja candidates earlier on PATH still PASS with the real tool
versions, forced-missing exits non-zero with `MISSING:` lines, and
`zig-cxx.cmd` falls through a `PC_ZIG` directory without `zig.exe`):

```powershell
powershell -ExecutionPolicy Bypass -File scripts/test_check_native_toolchain.ps1
```

## Compiler wrapper: `scripts/zig-cxx.cmd`

`scripts/zig-cxx.cmd` forwards `%*` to `zig.exe c++` and resolves `zig.exe` from:

1. `%PC_ZIG%` (an existing `zig.exe` path, or a directory that contains `zig.exe`),
2. `D:\tools\pypi_tools\ziglang\zig.exe`,
3. `zig.exe` on `PATH`.

If `%PC_ZIG%` is a directory that exists but does not contain `zig.exe`, the
wrapper ignores it and falls through to steps 2 and 3.

It is intended to be passed to CMake as `CMAKE_CXX_COMPILER`. Manual example:

```bat
scripts\zig-cxx.cmd main.cpp -o out.exe -L "C:/Program Files (x86)/Windows Kits/10/Lib/10.0.22621.0/um/x64" -ld3d11 -ldxgi -ld3dcompiler
```

## Replay/export CLI: `gpu_replay`

Capture format v1 stores event/resource records and frame metadata only (no GPU
command stream and no pixel data). `gpu_replay` therefore performs a
deterministic capture analysis/export rather than GPU command re-execution:
`replay.supported` is always `false`, and the exported JSON carries explicit
replay limitations instead of fabricated results.

```powershell
# Print a small JSON summary to stdout
native/build/gpu_replay.exe --input <capture dir>

# Also export a self-contained JSON file (parent directories are created)
native/build/gpu_replay.exe --input <capture dir> --json <output.json>

# Print the schema version (1)
native/build/gpu_replay.exe --version
```

`--input <dir> --json <out>` exits 0 and prints, for example:

```json
{"complete":true,"events":4,"json":"out.json","replay_supported":false}
```

JSON object keys are emitted in alphabetical order (`nlohmann::json` default),
so the stdout and export examples in this section follow that ordering.

The exported file keeps every capture format v1 field at top level
(`format`, `format_version`, `api`, `adapter`, `frame`, `resources`,
`events`, `warnings`, `complete`), so `perfcattle.gpu.schema.validate_capture`
accepts it unchanged, and adds a top-level `replay` object:

```json
"replay": {
  "summary": {
    "api": "d3d11",
    "complete": true,
    "dispatches": 1,
    "draw_calls": 1,
    "event_count": 4,
    "events_by_kind": {"clear": 1, "dispatch": 1, "draw": 1, "present": 1},
    "frame_duration_ns": 12345,
    "resource_count": 7,
    "resources_by_kind": {"buffer": 2, "rtv": 1, "shader": 2, "swapchain": 1, "texture2d": 1},
    "warning_count": 0
  },
  "supported": false,
  "thumbnail": null,
  "unsupported": ["gpu_command_replay", "render_target_thumbnail_readback"],
  "warnings": [
    "D3D11 GPU command replay is not supported for capture format v1; exporting captured events and resources only"
  ]
}
```

Notes:

- `summary.warning_count` counts the original capture warnings (`warnings`);
  `replay.warnings` lists replay limitations (and `thumbnail` is always `null`).
- In C++ (`replay/d3d11_replay.h`), `replay_capture()` with
  `ReplayOptions::include_thumbnail = true` appends a warning that render-target
  thumbnail readback is unavailable instead of fabricating pixels.
- The export is written to a temporary sibling and atomically replaces the
  target (`MoveFileExW` with `MOVEFILE_REPLACE_EXISTING` on Windows); on any
  error the temporary file is removed, no partial output is left behind, and a
  pre-existing output file is untouched. `gpu_replay` links the static
  capture/replay libraries and does not load `perfcattle_gpu.dll`.
- The committed fixture `tests/fixtures/gpu_d3d11_expected.json` is produced
  deterministically from the synthetic capture in `tests/test_replay.cpp`:
  `PERFCATTLE_FIXTURE_DIR=tests/fixtures native/build/test_replay.exe --gtest_filter=*GeneratesExpectedFixture*`.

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
