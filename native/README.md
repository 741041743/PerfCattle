# PerfCattle Native Toolchain

This directory contains the native C++ GPU engine (`native/gpu_engine/`) and its
Windows toolchain documentation. The engine is built with CMake + Ninja and
links against D3D11/D3D12/DXGI/D3DCompiler from the Windows SDK.

## Toolchain (MSVC preferred, portable zig c++ fallback)

MSVC Build Tools is installed on this development machine and is the preferred
compiler. The portable toolchain under `D:\tools\pypi_tools` (CMake, Ninja,
zig c++) remains available as a non-administrator fallback and is used
automatically by `packaging/windows/build.ps1` when no MSVC installation is
found. `scripts/check_native_toolchain.ps1` detects and prefers MSVC
(`cl.exe` + `link.exe` via PATH or vswhere), and falls back to clang/g++/zig
compilers when MSVC is absent.

| Tool | Version | Absolute path |
| --- | --- | --- |
| MSVC Build Tools | VS 2022 17.14 / cl 14.44.35230 | `C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools` (vcvars: `VC\Auxiliary\Build\vcvars64.bat`) |
| CMake | 4.5.1 | `D:\tools\pypi_tools\cmake\data\bin\cmake.exe` |
| Ninja | 1.13.2 | `D:\tools\pypi_tools\bin\ninja.exe` |
| C++ compiler fallback (zig c++) | zig 0.17.1 | `D:\tools\pypi_tools\ziglang\zig.exe` (invoked as `zig.exe c++`) |
| Windows SDK | 10.0.26100.0 (also 10.0.22621.0) | Headers: `C:\Program Files (x86)\Windows Kits\10\Include\10.0.26100.0`; libs: `...\Lib\10.0.26100.0\um\x64` |
| Python (build environment) | 3.13.15 | `C:\Users\ASUS\AppData\Local\Programs\Python\Python313\python.exe` (minimum 3.10) |

Notes:

- CMake auto-detects the newest installed Windows SDK under
  `C:/Program Files (x86)/Windows Kits/10/Lib/10.*/um/x64`; override with
  `-DPC_WINSDK_LIB_DIR=<dir>` if needed.
- With MSVC, `dxguid.lib` is linked into the D3D targets to supply `IID_*`
  GUID definitions (MinGW headers inline them, so the GNU link is unchanged),
  and the native binaries use the static CRT (`/MT`) so the portable package
  needs no VC redistributable DLLs.
- Do **not** use `D:\tools\pypi_tools\bin\cmake.exe`: it is a pip console-script
  stub that fails without `PYTHONPATH`. Always use
  `D:\tools\pypi_tools\cmake\data\bin\cmake.exe` (or add that directory to PATH).
- `zig c++` (fallback) can compile and link Windows C++ programs and consumes
  the Windows SDK import libraries (`d3d11.lib`, `dxgi.lib`, `d3dcompiler.lib`)
  directly from the SDK x64 lib directory.
- `native/toolchain/requirements.txt` records the same verified portable-tool
  versions as optional PyPI bootstrap documentation (`cmake==4.5.1`,
  `ninja==1.13.2`, `ziglang==0.17.1`). It is not a required pip step.
- Every CMake/Ninja/Python/compiler candidate is executed and version-checked
  before it is accepted; a candidate that exits non-zero, fails to run, has no
  recognized version banner, or is too old is skipped and the next candidate is
  tried. PATH candidates are tried first, then the known portable
  `D:\tools\pypi_tools` paths, so a broken earlier PATH entry (like the pip
  cmake stub) cannot shadow a working tool.

## Build with MSVC

`packaging/windows/build.ps1` imports `vcvars64.bat` automatically when MSVC
is present. For a manual build from a **x64 Native Tools / Developer Command
Prompt** (or after calling `vcvars64.bat`):

```bat
call "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
cmake -S native/gpu_engine -B native/build -G Ninja -DCMAKE_BUILD_TYPE=Release ^
      -DBUILD_TESTING=ON -DFETCHCONTENT_SOURCE_DIR_GOOGLETEST=D:/tools/third_party/googletest-1.15.2
cmake --build native/build
ctest --test-dir native/build --output-on-failure
```

With the Visual Studio generator instead of Ninja, binaries land in
`native/build/<Config>/` (the Ninja layout above keeps `native/build/*.exe`).
`build.ps1` removes a stale CMake cache automatically if the cached compiler
does not match the selected toolchain. The zig fallback uses the same commands
with `-DCMAKE_CXX_COMPILER=scripts/zig-cxx.cmd` (see `native/README.md`).

## Check the toolchain

```powershell
powershell -ExecutionPolicy Bypass -File scripts/check_native_toolchain.ps1
```

Expected output on this machine:

```text
MSVC: available (cl 14.44.35230)
Windows SDK: 10.0.26100.0
CMake: 4.5.1
Ninja: 1.13.2
Python: 3.13.15
GoogleTest: D:\tools\third_party\googletest-1.15.2
Toolchain: PASS
```

On a non-administrator machine without MSVC the output instead shows
`MSVC: unavailable (not found; fallback: zig c++ 0.17.1)` and still passes
when the portable CMake/Ninja/zig toolchain is present.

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
  `replay.warnings` lists replay limitations (and `replay.thumbnail` is always
  `null`). A capture document may carry an unrelated top-level `thumbnail`
  object describing the optional backbuffer preview (see "Backbuffer
  thumbnails" below); `gpu_replay` does not fabricate render-target readback.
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

## Backbuffer thumbnails (D3D11 and GLES)

Downloaded/uncompressed captures may include an optional top-level `thumbnail`
object in `capture.json` alongside `capture.pccap`:

```json
"thumbnail": {"file": "thumbnail.rgba", "width": 480, "height": 270, "format": "rgba8"}
```

- `format` is `"rgba8"` (top-down rows, 4 bytes/pixel, stored as
  `thumbnail.rgba`) or `"png"` (`thumbnail.png`, used by archived captures).
  The field is optional: older captures and backends without readback omit it
  and remain schema-valid.
- Captured only once per capture, from the frame whose present completes the
  capture window (`remaining_frames == 1`). Larger buffers are
  nearest-neighbour downscaled with an integer step to a maximum width of
  **480** (`step = ceil(width / 480)`, `out = width/step x height/step`); e.g.
  256x256 stays 256x256, 640x480 becomes 320x240, 1080x2400 becomes 360x800.
- **D3D11:** before the real `Present` call on the completing frame, the hook
  gets the current backbuffer (buffer 0, or `IDXGISwapChain3::
  GetCurrentBackBufferIndex` when available), copies it to a CPU-readable
  staging texture, maps with `D3D11_MAP_READ`, converts `R8G8B8A8_UNORM(_SRGB)`
  directly and `B8G8R8A8_UNORM(_SRGB)` with BGRA→RGBA swizzling, honors
  `RowPitch`, then unmaps/releases everything. MSAA backbuffers
  (`SampleDesc.Count != 1`) and other formats are skipped with a capture
  warning. Internal `CreateTexture2D`/`GetImmediateContext` calls run under a
  thread-local suppression guard so the staging texture and context calls are
  never recorded as resources/events and cannot recurse; rendering state and
  `Present` results are untouched. Covers both `D3D11CreateDeviceAndSwapChain`
  and factory-created swapchains (same `Present` hook). The skip paths are
  covered by state-level warning tests (`UnavailableThumbnailWarnsWithoutFailingCapture`)
  and the guard conditions; the e2e target only exercises the supported
  single-sample RGBA/BGRA swapchain.
- **GLES/EGL:** in both `eglSwapBuffers` and
  `eglSwapBuffersWithDamageKHR` wrappers, before forwarding the swap, the
  layer checks `eglGetCurrentContext() != EGL_NO_CONTEXT`, queries
  `EGL_WIDTH`/`EGL_HEIGHT` via the next `eglQuerySurface`, resolves the next
  `glReadPixels` and reads `GL_RGBA`/`GL_UNSIGNED_BYTE` rows. Before reading it
  saves the app's read framebuffer binding, pixel pack buffer binding and pack
  layout (`GL_PACK_ALIGNMENT`, row length/skip rows/skip pixels on GLES3),
  temporarily binds the default read framebuffer `0`, unbinds any
  `GL_PIXEL_PACK_BUFFER` and uses tight pack defaults; every GL error from the
  state setup or `glReadPixels` is checked and the exact prior state is restored
  on all paths. A missing state proc, GL error or unresolvable/non-default
  state skips the thumbnail with a warning instead of storing a black/zeroed
  image (GLES2 contexts fall back to `GL_FRAMEBUFFER_BINDING` without PBO/pack
  row-length state). Rows are flipped vertically to top-down, then returned as
  a pending attempt that is only committed after the swap returns
  `EGL_TRUE`, so a failed swap neither latches a thumbnail nor loses the next
  successful swap's preview. Readback failures only record a capture warning
  and logcat error; the swap and capture completion still proceed normally.
- **Archival/UI:** `perfcattle.gpu.store.archive_gpu_capture` only accepts
  `thumbnail.rgba` / `thumbnail.png` names (matching the native deployer),
  copies a structurally valid PNG or converts `thumbnail.rgba` to
  `thumbnail.png` with the stdlib `perfcattle.unity.frame_assets.encode_png`
  (already downscaled), writes it atomically, updates archived
  `capture.json`/`replay.json` metadata (`file: "thumbnail.png"`,
  `format: "png"`, actual PNG dimensions when metadata differs) and the
  manifest entry (`thumbnail`, `has_thumbnail`). If metadata sync fails the
  written `thumbnail.png` is removed and the archive stays thumbnail-less.
  Traversal/symlink/unsupported names are rejected; invalid captures are
  archived without a preview. Report listings only report `has_thumbnail`
  when the referenced file exists. The desktop GPU capture detail shows the
  thumbnail scaled with aspect ratio and falls back to "无缩略图" when absent,
  missing, corrupt or outside the capture directory. Report/comparison ZIP
  exports include `gpu/<capture>/thumbnail.png` via `gpu/**`.
- **Not yet supported:** D3D12 and Vulkan captures currently produce no
  thumbnail metadata/file (their captures remain complete and valid). Windows
  D3D11 and Android GLES (core and KHR swap paths) are implemented and
  verified.

## Android capture backends (Vulkan and GLES/EGL)

The Android backends are observation-only layers built for `arm64-v8a` and
`armeabi-v7a` (Android API 24+) plus minimal NativeActivity test apps and
host-side deploy/control helpers. Every APK packages both ABIs. Two backends
are supported and selected explicitly with `--api vulkan|gles` /
`api="vulkan"|"gles"` (default `vulkan`): a Vulkan layer
(`VK_LAYER_perfcattle_capture`) and a GLES/EGL layer
(`libGLESLayer_perfcattle_capture.so`). They target the Adreno/Samsung device
verified for this task (`R5CX21L23NE`, SM-S9260, Android 16 / SDK 36, Adreno
750), but use only standard Android loader mechanisms.

### Components

| Path | Purpose |
| --- | --- |
| `native/gpu_engine/vulkan/vk_layer.cpp` | Vulkan layer (`VK_LAYER_perfcattle_capture`), chains to the platform loader/driver and records metadata into the shared capture schema |
| `native/gpu_engine/vulkan/vk_capture_state.{h,cpp}` | Platform-independent, mutex-protected capture state (resources, events, frame, finish); unit-tested on the host |
| `native/gpu_engine/gles/egl_hook.cpp` | Android GLES/EGL layer (`libGLESLayer_perfcattle_capture.so`), loaded by platform `libEGL` through the `AndroidGLESLayer_Initialize` / `AndroidGLESLayer_GetProcAddress` ABI |
| `native/gpu_engine/gles/gles_capture_state.{h,cpp}` | Platform-independent, mutex-protected GLES capture state (resources, bindings, events, frame, finish); unit-tested on the host |
| `native/gpu_engine/android/AndroidManifest.xml` | Vulkan layer APK manifest (`com.perfcattle.gpulayer`, `hasCode=false`) |
| `native/gpu_engine/android/gleslayer/AndroidManifest.xml` | GLES layer APK manifest (`com.perfcattle.gleslayer`, `hasCode=false`, `extractNativeLibs=true`) |
| `native/gpu_engine/android/testapp/` | Minimal NativeActivity Vulkan app (`com.perfcattle.vulkantest`, `libgputest.so`): swapchain, render pass, triangle pipeline + vertex buffer, ~60 frames (overridable via app-only `debug.perfcattle.test_frames`) then exit |
| `native/gpu_engine/android/gles_testapp/` | Minimal NativeActivity GLES2 app (`com.perfcattle.gltest`, `libgltest.so`): EGL window surface/context (`eglCreateWindowSurface`/`eglCreateContext`/`eglMakeCurrent`), shader program, triangle VBO + FBO, ~60 frames (overridable via `debug.perfcattle.test_frames`) of `glViewport`/`glClearColor`/`glClear`/`glUseProgram`/`glBindBuffer`/`glDrawArrays`/`eglSwapBuffers` (or `eglSwapBuffersWithDamageKHR` when `debug.perfcattle.test_swap=khr`), then exit |
| `native/gpu_engine/android/build_android.ps1` | CMake/NDK build + `aapt2`/`zipalign`/`apksigner` packaging (debug keystore cached under `native/build/android/`) |
| `native/gpu_engine/android/android_control.{h,cpp}` | Pure adb command-plan builders and parsers (device selection, settings/properties, trigger/cancel, cleanup) |
| `native/gpu_engine/android/android_deployer.{h,cpp}` | `AndroidAdbController` (injectable runner) for probe/install/cleanup/capture/trigger/cancel |
| `native/gpu_engine/cli/gpu_android_main.cpp` | Host CLI: `gpu_android probe|capture|trigger|cancel|cleanup` |
| `perfcattle/gpu/android_controller.py` | Python `AndroidGpuController` (probe/deploy/capture/trigger/cancel/cleanup) used by tests/desktop flows |

### Build

The Android build requires the NDK (clang + `native_app_glue` + Vulkan +
EGL/GLESv2 headers) and Android SDK build-tools (`aapt2`, `zipalign`,
`apksigner`, `android.jar`) plus Java/keytool. On this machine Unity's
AndroidPlayer playback engine provides both and is auto-detected.

```powershell
# Layer only (repeat per ABI; build dirs are native/build-android-<abi>):
cmake -S native/gpu_engine -B native/build-android-arm64-v8a -G Ninja `
  -DCMAKE_TOOLCHAIN_FILE="F:/Program Files/Unity/Hub/Editor/2022.3.62f1/Editor/Data/PlaybackEngines/AndroidPlayer/NDK/build/cmake/android.toolchain.cmake" `
  -DANDROID_ABI=arm64-v8a -DANDROID_PLATFORM=android-24 -DBUILD_TESTING=OFF `
  -DCMAKE_BUILD_TYPE=Release
cmake --build native/build-android-arm64-v8a

# Layer + test app + signed debug APKs (recommended):
powershell -ExecutionPolicy Bypass -File native/gpu_engine/android/build_android.ps1
```

`build_android.ps1` builds `arm64-v8a` and `armeabi-v7a` (override with
`-Abis`) in per-ABI directories (`native/build-android-<abi>`): both layers
(`libVkLayer_perfcattle_capture.so`, `libGLESLayer_perfcattle_capture.so`), the
Vulkan test app in `native/build-android-<abi>/testapp` (`libgputest.so`) and
the GLES test app in `native/build-android-<abi>/gles_testapp` (`libgltest.so`).
It then packages and signs the four APKs with a locally generated debug
keystore, placing one native library per ABI in each APK
(`lib/<abi>/<name>.so`), and verifies every ABI entry with `zipalign`/`apksigner`
checks. Artifacts land in `native/build/android/` (gitignored):

- `perfcattle-gpulayer.apk` — Vulkan layer APK (`lib/arm64-v8a/` + `lib/armeabi-v7a/` `libVkLayer_perfcattle_capture.so`)
- `perfcattle-vulkantest.apk` — Vulkan test app APK (`lib/arm64-v8a/` + `lib/armeabi-v7a/` `libgputest.so`)
- `perfcattle-gleslayer.apk` — GLES layer APK (`lib/arm64-v8a/` + `lib/armeabi-v7a/` `libGLESLayer_perfcattle_capture.so`)
- `perfcattle-gltest.apk` — GLES test app APK (`lib/arm64-v8a/` + `lib/armeabi-v7a/` `libgltest.so`)
- `lib/<abi>/libVkLayer_perfcattle_capture.so`, `lib/<abi>/libGLESLayer_perfcattle_capture.so`, `lib/<abi>/libgputest.so`, `lib/<abi>/libgltest.so` — stripped per-ABI libraries
- `VkLayer_perfcattle_capture.so`, `libVkLayer_perfcattle_capture.so`, `libGLESLayer_perfcattle_capture.so`, `libgputest.so`, `libgltest.so` — stable-name copies of the `arm64-v8a` libraries

Override detection with `-NdkPath`/`-SdkPath` (or `ANDROID_NDK_HOME`/`ANDROID_HOME`).
`packaging/windows/build.ps1 -BuildAndroidLayer` invokes this script and copies
the APKs + layer `.so` into `dist/android/`; plain Windows builds never require
the NDK/SDK.

### Capture protocol (settings / properties)

The layer is inert unless `debug.perfcattle.capture_dir` is non-empty at first
Vulkan call. `capture_dir`, `frames` and `wait_trigger` are read once at first
use; `trigger` and `cancel` are polled during the run (throttled to ~25 ms on
general hooks and always at Present boundaries). All three boolean-like
properties (`wait_trigger`, `trigger`, `cancel`) are trimmed and
case-insensitive; a value is falsy only when empty or `0`/`false`/`no`/`off`
(`off`/`no`/`OFF` etc. are falsy), and any other non-empty value is truthy:

| Property | Meaning |
| --- | --- |
| `debug.perfcattle.capture_dir` | Writable capture directory (empty/absent = disabled). Android limits property values to 91 chars. |
| `debug.perfcattle.frames` | Number of presents to capture (default 1, clamped 1..1000). |
| `debug.perfcattle.wait_trigger` | Truthy (`1`/`true`/any non-falsy value) enables wait mode: no events are recorded until triggered. Falsy (empty/`0`/`false`/`no`/`off`, trimmed/case-insensitive) starts immediately at the first opportunity (legacy behavior). |
| `debug.perfcattle.trigger` | Truthy (non-empty, trimmed/case-insensitive, not `0`/`false`/`no`/`off`): in wait mode, marks `start_pending`. The capture begins **after** the next successful Present boundary and that boundary's Present is not recorded; subsequent frames are recorded completely. Ignored without `wait_trigger`. |
| `debug.perfcattle.cancel` | Truthy (same falsy set as above): if active, finalizes the capture `complete=false` with the deterministic warning `capture cancelled by user`; if waiting (or not started), aborts waiting and writes no capture file. After cancel the layer never starts a capture in that process. |

Wait-mode details: resources created/bound before the trigger are still tracked
and flushed into the capture when it opens (same pre-capture flush behavior as
the legacy path); events before the trigger are not recorded. A Present that
arrives before any non-Present frame event has been recorded after a
wait-trigger boundary start (for example from another in-process context such
as HWUI or a second EGL context) is ignored so the target's next complete frame
is captured. A trigger/cancel set before app start is honored on the first
poll. Cancel wins over trigger. Trigger/cancel are coarse property-based
signals: property propagation and the ~25 ms poll throttle mean the effective
start point is the next Present boundary after the layer observes the trigger,
and cancel is observed at the next throttled poll (~25 ms) on any intercepted
call as well as at the next Present boundary. Because one capture is possible
per process, a cancelled active capture yields an incomplete `capture.json`
(`complete=false` + warning) and no further capture in that process. Capture
writer open/finalize I/O (start at a trigger boundary, cancel finalize) is
performed while holding the layer mutex; this happens at most once per
process and keeps state transitions race-free, at the cost of blocking other
intercepted calls briefly during that file I/O.

Capture runs through the Android GPU debug layer settings (global settings;
they only apply to the app named by `gpu_debug_app`, which must be debuggable).
Before changing any of these values, the controllers snapshot the API's global
settings and properties; `frames` must be within 1..1000 on Python and C++ (the
layer also clamps to 1..1000). For Vulkan these are:

```sh
# snapshot: settings get global <key>; getprop <prop>
adb shell settings put global enable_gpu_debug_layers 1
adb shell settings put global gpu_debug_app <package>
adb shell settings put global gpu_debug_layers VK_LAYER_perfcattle_capture
adb shell settings put global gpu_debug_layer_app com.perfcattle.gpulayer
adb shell setprop debug.perfcattle.capture_dir /data/user/0/<package>/files/perfcattle
adb shell setprop debug.perfcattle.frames 1
adb shell setprop debug.perfcattle.wait_trigger 0
adb shell setprop debug.perfcattle.trigger ''
adb shell setprop debug.perfcattle.cancel ''
adb shell am force-stop <package>
adb shell am start -n <package>/android.app.NativeActivity
```

For wait-trigger capture set `wait_trigger 1` before launch, then after launch
`adb shell setprop debug.perfcattle.trigger 1` (or use the controller/CLI
options below); `adb shell setprop debug.perfcattle.cancel 1` cancels an active
or waiting capture. The controllers snapshot, restore and verify all three new
properties together with `capture_dir`/`frames`.

The Android loader discovers `VK_LAYER_perfcattle_capture` by scanning the
`gpu_debug_layer_app` native lib directory and calling the layer's exported
`vkEnumerateInstanceLayerProperties` / extension enumeration / legacy device
enumeration entry points. Because Android 11+ filters package visibility,
the controllers install the layer APK with `adb install --force-queryable`
(which grants the package-level visibility override without modifying the
target manifest). If installing the layer APK manually without that flag,
target apps must declare
`<queries><package android:name="com.perfcattle.gpulayer"/></queries>` in their
manifest (as the test app does) or ship `libVkLayer_perfcattle_capture.so` in
their own `lib/arm64-v8a` and omit `gpu_debug_layer_app`.

The layer intercepts (observation only, forwarding every call unchanged):
`vkCreateInstance`, `vkEnumeratePhysicalDevices`, `vkCreateDevice`,
`vkCreateSwapchainKHR`, `vkGetSwapchainImagesKHR`, `vkCreateBuffer`,
`vkCreateImage`, `vkCreateRenderPass`, `vkCreateFramebuffer`,
`vkCreateGraphicsPipelines`, `vkCreateComputePipelines`,
`vkCmdBindPipeline`, `vkCmdDraw`, `vkCmdDrawIndexed`, `vkCmdDispatch`,
`vkCmdBeginRenderPass`, `vkCmdEndRenderPass`, `vkBeginCommandBuffer`,
`vkResetCommandBuffer`, `vkAcquireNextImageKHR`, `vkQueueSubmit`,
`vkQueuePresentKHR`. Captured records use the shared capture format v1 with
`api: "vulkan"`: resources (`swapchain`, `image`, `buffer`, `pipeline`,
`render_pass`, `framebuffer`) and events (`acquire`, `render_pass`, `draw`,
`dispatch`, `submit`, `present`) plus adapter from
`VkPhysicalDeviceProperties` and a steady-clock frame span. The writer is
finalized (`complete=true`) on the Nth successful `vkQueuePresentKHR`; a
device destroy before that finalizes an incomplete capture with a warning.

### Control from Python / CLI

```python
from perfcattle.gpu.android_controller import AndroidGpuController

controller = AndroidGpuController()             # api="vulkan" default; api="gles" for GLES
info = controller.probe()                       # selects the single online device
result = controller.capture(
    info["serial"],
    "com.perfcattle.vulkantest",
    "native/build/android/perfcattle-gpulayer.apk",
    "captures/out",                             # capture.pccap + capture.json (+ optional thumbnail) written here
    app_apk="native/build/android/perfcattle-vulkantest.apk",
    frames=1,
    timeout=15.0,
)
# result.complete, result.api == "vulkan", result.summary, result.snapshot,
# result.snapshot_file, result.cleanup

# GLES: pass api="gles" (or construct AndroidGpuController(api="gles")).
gles = AndroidGpuController().capture(
    info["serial"], "com.perfcattle.gltest",
    "native/build/android/perfcattle-gleslayer.apk", "captures/gles",
    app_apk="native/build/android/perfcattle-gltest.apk", api="gles",
)

# Wait-trigger capture: wait_trigger=1 is set before launch; the controller
# sets trigger=1 after `trigger_delay_ms` (default 0 = immediately after
# launch). A negative delay leaves triggering to a manual call:
triggered = controller.capture(..., wait_trigger=True, trigger_delay_ms=200)
# or manual: capture(..., wait_trigger=True, trigger_delay_ms=-1) in a thread
# while another thread calls controller.trigger(serial) / controller.cancel(serial).
controller.trigger(info["serial"])   # adb shell setprop debug.perfcattle.trigger 1
controller.cancel(info["serial"])    # adb shell setprop debug.perfcattle.cancel 1
```

`capture(wait_trigger=True, ..., cancel_event=event)` interrupts either the
trigger delay or the capture poll: it sets `debug.perfcattle.cancel=1`, gives
the layer a brief grace (~0.2 s) to finalize/abort, then restores device state
and raises `AndroidGpuError` (stage `cancel`, message includes `cancelled` and
any cancel warning read from `capture.json`). The result object exposes
`wait_trigger` and `triggered` (true only when the controller auto-set the
trigger). A finalized `capture.json` with `complete=false` fails fast: the
cancel warning surfaces as cancelled, other incomplete warnings as
`Android GPU capture incomplete`.

The same flow is available from the host CLI:

```powershell
native/build/gpu_android.exe probe --serial R5CX21L23NE
native/build/gpu_android.exe capture --serial R5CX21L23NE `
  --package com.perfcattle.vulkantest `
  --layer-apk native/build/android/perfcattle-gpulayer.apk `
  --output captures/out --timeout-seconds 15
native/build/gpu_android.exe capture --serial R5CX21L23NE --api gles `
  --package com.perfcattle.gltest `
  --layer-apk native/build/android/perfcattle-gleslayer.apk `
  --app-apk native/build/android/perfcattle-gltest.apk `
  --output captures/gles --timeout-seconds 15
native/build/gpu_android.exe capture --serial R5CX21L23NE `
  --package com.perfcattle.vulkantest `
  --layer-apk native/build/android/perfcattle-gpulayer.apk `
  --output captures/wait --wait-trigger --trigger-delay-ms 150
native/build/gpu_android.exe trigger --serial R5CX21L23NE
native/build/gpu_android.exe cancel --serial R5CX21L23NE
native/build/gpu_android.exe cleanup --serial R5CX21L23NE --api gles `
  --package com.perfcattle.gltest [--snapshot snapshot.json] [--remote-dir DIR]
```

`gpu_android trigger` / `gpu_android cancel` validate/select the device and run
`adb shell setprop debug.perfcattle.trigger 1` / `... cancel 1`, emitting JSON
`{ok, action, serial, property, value, error}` (with `"error": ""` on success
and a non-empty error message on failure). Python `controller.trigger()` /
`controller.cancel()` return the same key set (including `"error": ""`) on
success and raise `AndroidGpuError` with `stage="trigger"` / `"cancel"` on
failure. `--wait-trigger` sets `wait_trigger=1` (otherwise `wait_trigger=0` is
written) and clears `trigger`/`cancel` before launch; `--trigger-delay-ms N`
(N >= 0) triggers after N ms, while a negative value leaves triggering to a
manual `trigger` call. `--trigger-delay-ms` without `--wait-trigger` is
ignored (the capture uses legacy immediate start).
`capture` snapshots the device state, installs the layer (and optional app),
creates the capture directory with `run-as` (the target must be debuggable;
the path is derived from `remote_dir`, default `files/perfcattle`; remote
directories must be absolute safe shell paths and are shell-quoted in every
`mkdir`/`rm`/`cat` command), sets the
selected API's global settings and properties, force-stops and launches the
target, polls `capture.json` via `run-as` (failing fast if a complete sidecar
is schema-invalid or has the wrong `api`), pulls `capture.pccap` +
`capture.json` binary-safely with `adb exec-out`, validates via
`perfcattle.gpu.schema` before atomically writing the output files, and always
cleans up in a `finally`-equivalent path. Unknown API names are rejected with
an explicit error at every layer (Python, C++ controller, CLI) with no silent
fallback. Both Python and C++ expose the snapshot in their JSON/result protocol
(`snapshot.settings` / `snapshot.properties`, with `null` for previously unset
entries); the C++ CLI emits the full key set for the selected API with `null`
for absent/unset entries (preserving any extra keys already in a snapshot file)
so consumers see a stable JSON shape. `gpu_android cleanup --snapshot FILE`
restores from that JSON (inferring `api="gles"` from GLES-only snapshots when
`--api` is omitted).

**Snapshot backup before mutation.** Before any device mutation, both the
Python and C++ capture flows atomically write the exact pre-capture snapshot to
`<output_dir>/device-state-snapshot.json` (sibling temp file + replace; never
colliding with `capture.pccap` / `capture.json`, and not under the temporary
capture subdirectories). The file is retained on success, failure, timeout, and
cancellation (never deleted), and its path is reported as `snapshot_file` in
`AndroidGpuCapture` / `AndroidCaptureResult`, `cleanup["snapshot_file"]`, and
the `gpu_android capture` CLI JSON. If a capture is interrupted, state can be
restored manually with:

```powershell
native/build/gpu_android.exe cleanup --serial R5CX21L23NE `
  --package com.perfcattle.vulkantest `
  --snapshot captures/out/device-state-snapshot.json
```

(Pass `--api gles` if the backup is for a GLES capture; it is also inferred
from the snapshot keys when `--api` is omitted.)

### Cleanup

Cleanup is idempotent, runs on success, timeout, cancellation, adb failure and
invalid captures, and restores the exact pre-capture state before verifying it:

```sh
# For each key/prop with a pre-capture value:
adb shell settings put global <key> <prior-value>   # or delete if previously unset/null
adb shell setprop <prop> <prior-value>              # or setprop <prop> '' if previously unset
adb shell am force-stop <package>
adb shell run-as <package> rm -f <relative-dir>/capture.pccap <relative-dir>/capture.json
adb shell run-as <package> rm -f <relative-dir>/thumbnail.rgba <relative-dir>/thumbnail.png
# verify: restored settings/properties equal the snapshot (unset = null/empty)
```

Previously unset keys are deleted (`settings delete global`) and previously
unset properties are cleared (`setprop <prop> ''`); previously set values are
written back verbatim. Calling `cleanup`/`gpu_android cleanup` directly without
a snapshot performs an explicit destructive cleanup (clears those keys) for
dedicated test devices. Device-side capture files are removed best-effort
during cleanup, and the next capture also clears them before launch.

Cleanup failures (including restore verification mismatches) are reported in
`result.cleanup` (`ok`, `errors`, `snapshot`, `verified.settings`,
`verified.props`) and appended as a warning on success or to the original error
message on failure (never hiding the original error).

### Real-device validation

An opt-in pytest runs the full flow against a connected device and built APKs:

```powershell
$env:PERFCATTLE_ANDROID_E2E = "1"
python -m pytest -q tests/test_gpu_android_e2e.py
```

It runs nine cases: the Vulkan test (`test_android_vulkan_capture_end_to_end`),
the GLES test (`test_android_gles_capture_end_to_end`) for both swap paths
`core` (`eglSwapBuffers`, default) and `khr` (`eglSwapBuffersWithDamageKHR`,
selected by `debug.perfcattle.test_swap=khr`), wait-trigger captures for both
Vulkan and GLES (`test_android_wait_trigger_capture_end_to_end`,
`wait_trigger=True` + `trigger_delay_ms=200`), and wait-trigger cancellation for
both backends (`test_android_wait_trigger_cancel_end_to_end`, cancel invoked
while the layer is waiting; asserts `AndroidGpuError` stage `cancel`, no capture
artifacts, force-stop, state restore and layer `cancel observed` log), plus
active-capture cancellation for both backends
(`test_android_active_capture_cancel_end_to_end`, cancel after the layer logs
`capture started at trigger boundary`; asserts incomplete finalize log and
cleanup). Each
seeds sentinel pre-existing GPU debug settings/properties (including the three
new control properties) before capture and asserts schema validity, the expected
`api`, `complete == true`, frame duration > 0, clear/draw/present events, the
backend's resources, present event swap details (`swap: "core"` or `"khr"`,
`damage_rect_count >= 1` for KHR), the app's logged swap path, `gpu_replay.exe`
JSON export for the API captures, exact restore of the sentinels through raw
adb (the GLES test also asserts `gpu_debug_layers` stayed untouched and the
Vulkan test leaves the GLES keys untouched), and final cleanup state after
removing the sentinels (leaving the device clean). Wait-trigger/cancel tests use
the app-only property `debug.perfcattle.test_frames` (60 default, up to 600) to
keep the test app alive longer; the e2e snapshots/restores it via raw adb. The
GLES test also asserts the `thumbnail.rgba` file and `capture.json.thumbnail`
metadata (raw RGBA8, width <= 480, file size w*h*4); the original GLES e2e
checks sampled pixels against the test app's clear color (top-left corner) and
triangle color (center), while the wait-trigger case checks the constant
triangle color at the center because the clear color cycles per frame. If the
device does not advertise `EGL_KHR_swap_buffers_with_damage`, the `khr` case
detects the app's fallback log and skips with a clear reason instead of
failing. Without `PERFCATTLE_ANDROID_E2E=1` the tests are skipped so CI stays
green.

### Limitations / notes

- Single capture per process, first-frame (or first N presents) style capture:
  resources/events are recorded from device creation up to the Nth present;
  the GPU command stream is not captured (`gpu_replay` reports
  `replay.supported: false`, as for D3D11). Vulkan captures do not currently
  produce a backbuffer thumbnail (GLES does; see "Backbuffer thumbnails").
- Multi-ABI APKs (`arm64-v8a` + `armeabi-v7a`). Compilation, packaging and ELF
  ABI for both ABIs are verified statically (including a 32-bit ARM calling
  convention fix for the Vulkan layer and pointer-width dispatch keys).
  Runtime end-to-end validation is on `arm64-v8a` only because the reference
  device (`R5CX21L23NE`) reports `ro.product.cpu.abilist=arm64-v8a` only;
  running the `armeabi-v7a` path end-to-end requires a 32-bit-capable device or
  emulator.
- Target app must be debuggable (`run-as` is used to stage/read capture files
  and Android only enables GPU debug layers for debuggable apps). `capture_dir`
  must be writable by the target app (typically
  `/data/user/0/<package>/files/perfcattle`).
- `capture_dir`, `frames` and `wait_trigger` are read once on the first
  Vulkan/EGL call; set them before launching the target. `trigger` and `cancel`
  are polled during the run (throttled ~25 ms, forced at Present boundaries), so
  they also work mid-run; the capture directory path is constrained by
  Android's 92-byte property limit.
- Wait-trigger/cancel are property-based and coarse: trigger starts recording
  at the next successful Present boundary after the layer observes it (the
  boundary Present is skipped), and cancel is observed at the next throttled
  poll (~25 ms) on any intercepted call or at the next Present boundary.
  Cancel of an active capture yields an incomplete capture
  (`complete=false`, warning `capture cancelled by user`); cancel while waiting
  writes no capture file. One capture per process remains the rule, so after a
  cancel/complete the same process cannot start another capture.
- After a wait-trigger boundary start, the first Present is only recorded once
  a non-Present frame event has been recorded since the capture began; an
  empty Present from another in-process context (HWUI, a second EGL context) is
  skipped. Residual limitation for true multi-context rendering: if the other
  context records intercepted frame events (draws/acquires) before the target's
  frame, those events and its Present can still be recorded as the captured
  frame; isolate the target's context or trigger when only the target renders.
- Capture start/cancel file I/O (`begin_capture` writer open + pre-capture
  resource flush, active-capture cancel finalize) runs while holding the
  layer's global mutex. It occurs at most once per process; other intercepted
  calls may block briefly during that I/O. All exceptions are caught inside
  the C ABI wrappers (present boundary, tracking, start, thumbnail
  readback/commit) and logged to logcat: present-boundary, tracking and start
  failures latch a capture failure, while thumbnail readback/commit failures
  only skip/log the thumbnail and never fail or latch the capture.
- Resources created before a wait-mode trigger are tracked and flushed at
  `begin_capture`, so on Android processes with HWUI/webview activity the
  pre-trigger resource set can include resources from other in-process Vulkan
  contexts (the captured frame is still the first recorded Present after the
  trigger boundary).
- All Vulkan instances in the target process (including system HWUI Vulkan on
  Android 16) pass through the Vulkan layer; if the target renders UI with
  HWUI, HWUI device/command activity can be recorded alongside or before the
  app's own frame. The capture window ends at the first successful present.
- GLES captures leave `gpu_debug_layers` (Vulkan) untouched. On Android 16 the
  in-process HWUI RenderThread preloads Vulkan when `enable_gpu_debug_layers=1`
  and `gpu_debug_app` matches the target, so an invalid pre-existing
  `gpu_debug_layers` value can abort the app even for a GLES-only capture;
  leave that key unset or valid when capturing GLES.
- Global GPU debug settings are per-user shared state. `capture()` snapshots
  them and restores prior values by default (including on failure/timeout/
  cancel); a standalone `cleanup`/`gpu_android cleanup` without a snapshot is
  explicitly destructive and clears them (intended for dedicated test devices).
  If the snapshot read itself fails, capture aborts before mutating anything.
- Snapshot values are restored and verified by exact string match; if the
  snapshot cannot be restored (adb failure, sticky setting), cleanup reports
  `ok=false` with details and does not hide the original error.
- Observation-only: the layer never changes call arguments or return values and
  swallows capture/writer errors (logging to logcat tag `PerfCattleVkLayer`).

## Android GLES/EGL capture backend

The GLES backend is an observation-only Android GLES layer
(`libGLESLayer_perfcattle_capture.so`, package `com.perfcattle.gleslayer`)
built for `arm64-v8a` and `armeabi-v7a` (Android API 24+). It is independent from the Vulkan
layer and selected with `api="gles"` / `--api gles`.

### Layer ABI and discovery (verified on Android 16 / SM-S9260)

Android's platform `libEGL` (`frameworks/native/opengl/libs/EGL/egl_layers.*`)
loads GLES layer libraries using the `EGL_ANDROID_GLES_layers` client extension
mechanism. The ABI (from `egl_layers.h`) is:

```c
typedef void* (*PFNEGLGETNEXTLAYERPROCADDRESSPROC)(void* layer_id,
                                                   const char* name);
typedef EGLFuncPointer (*layer_init_func)(
    const void* layer_id,
    PFNEGLGETNEXTLAYERPROCADDRESSPROC get_next_layer_proc_address);
typedef EGLFuncPointer (*layer_setup_func)(const char* name,
                                           EGLFuncPointer next);
```

The layer exports:

- `void* AndroidGLESLayer_Initialize(const void* layer_id,
  PFNEGLGETNEXTLAYERPROCADDRESSPROC get_next_layer_proc_address)` — stores the
  chain context, reads the control properties once, and returns `nullptr`.
- `void* AndroidGLESLayer_GetProcAddress(const char* name, void* next)` —
  returns `next` unchanged for every non-intercepted entry point (and for
  *every* entry point when `debug.perfcattle.capture_dir` is empty/absent, so
  the layer is inert with zero per-call wrappers). Intercepted names store
  `next` and return the wrapper; if `next` is `nullptr` (entry point not
  supported by the chain/driver) the layer returns `nullptr` without installing
  a wrapper or overwriting any previously stored `next`, so application
  capability detection is unchanged.

Discovery uses the standard Android GPU debug layer settings: `enable_gpu_debug_layers=1`,
`gpu_debug_app=<target package>` (debuggable), and `gpu_debug_layer_app=<layer
APK package>`. `libEGL` searches each path from `gpu_debug_layer_app`'s
`nativeLibraryDir` for the colon-separated file names in the global setting
`gpu_debug_layers_gles` (falling back to system property `debug.gles.layers`
only when the setting is empty). The value is the library *filename*, e.g.
`libGLESLayer_perfcattle_capture.so`. The layer APK must be installed with
`extractNativeLibs=true` so the `.so` exists under the app's `lib/<abi>`
directory (e.g. `lib/arm64` on a 64-bit device). Observed logcat lines: `GLES debug layer list: ...`, `Searching
<path> for GLES layers`, `GLES layer found: <path>`, `Loaded layer ...`.

### Capture protocol (settings / properties)

The layer reads `debug.perfcattle.capture_dir` (empty/absent = disabled),
`debug.perfcattle.frames` (default 1, clamped 1..1000), and
`debug.perfcattle.wait_trigger` once on the first EGL call; it polls
`debug.perfcattle.trigger` / `debug.perfcattle.cancel` with the same protocol,
truthiness/falsy rules, and Present-boundary semantics as the Vulkan layer
(wait mode, boundary start, cancel warning, no file on wait cancel, sticky
cancel). A GLES capture
configures only GLES-related keys and never touches the Vulkan
`gpu_debug_layers` key:

```sh
# snapshot: settings get global <key>; getprop <prop>
adb shell settings put global enable_gpu_debug_layers 1
adb shell settings put global gpu_debug_app <package>
adb shell settings put global gpu_debug_layer_app com.perfcattle.gleslayer
adb shell settings put global gpu_debug_layers_gles libGLESLayer_perfcattle_capture.so
adb shell setprop debug.gles.layers libGLESLayer_perfcattle_capture.so
adb shell setprop debug.perfcattle.capture_dir /data/user/0/<package>/files/perfcattle
adb shell setprop debug.perfcattle.frames 1
adb shell setprop debug.perfcattle.wait_trigger 0
adb shell setprop debug.perfcattle.trigger ''
adb shell setprop debug.perfcattle.cancel ''
adb shell am force-stop <package>
adb shell am start -n <package>/android.app.NativeActivity
```

Both `gpu_debug_layers_gles` and `debug.gles.layers` are set to the same
filename; the setting wins in `libEGL` when non-empty. `debug.gles.layers` is
also snapshotted/restored (system property backup path). The controllers
snapshot the four GLES settings (`enable_gpu_debug_layers`, `gpu_debug_app`,
`gpu_debug_layer_app`, `gpu_debug_layers_gles`) and six properties
(`debug.gles.layers`, `debug.perfcattle.capture_dir`,
`debug.perfcattle.frames`, `debug.perfcattle.wait_trigger`,
`debug.perfcattle.trigger`, `debug.perfcattle.cancel`) and restore exact prior
values on all exit paths.
The GLES controllers likewise install the layer APK with `--force-queryable`;
the GLES test app also declares
`<queries><package android:name="com.perfcattle.gleslayer"/></queries>` for
Android 11+ package visibility.

### Interception and capture records

The layer intercepts (observation only, forwarding every call unchanged and
swallowing capture errors to logcat tag `PerfCattleGlesLayer`): `glClear`,
`glClearColor`, `glClearDepthf`, `glClearStencil`, `glViewport`, `glUseProgram`,
`glBindBuffer`, `glBindFramebuffer`, `glDrawArrays`, `glDrawElements`,
`glDrawArraysInstanced`, `glDrawElementsInstanced`, `eglCreateWindowSurface`,
`eglCreateContext`, `eglMakeCurrent`, `eglSwapBuffers`, and
`eglSwapBuffersWithDamageKHR` (plus `glGetString`/`eglQuerySurface`/
`eglGetCurrentContext`/`glReadPixels` passed through for adapter, surface and
thumbnail readback). Records use the shared capture format v1
with `api: "gles"`, adapter `vendor_id=0`, `device_id=0`, and description from
`GL_VENDOR | GL_RENDERER | GL_VERSION`:

- resources: `egl_display`, `egl_surface` (width/height from `eglQuerySurface`),
  `egl_context`, `program`, `buffer`, `framebuffer` (stable IDs keyed by tagged
  EGL/GL handles).
- events: `clear` (`glClear` mask, clear color/depth/stencil, bound
  program/buffers/framebuffer, viewport, context); `draw` (`glDrawArrays` /
  `glDrawElements` / instanced variants with primitive mode, count, index type,
  bound program/buffers/framebuffer, viewport, context); `present`
  (`eglSwapBuffers` / `eglSwapBuffersWithDamageKHR` with surface, damage rect
  count, and `swap: "core"` for `eglSwapBuffers` or `swap: "khr"` for
  `eglSwapBuffersWithDamageKHR`). The frame begins at the first recorded event and ends at Present;
  before the completing swap, the default-framebuffer backbuffer is read into a
  `thumbnail.rgba` preview (see "Backbuffer thumbnails" above); after
  `debug.perfcattle.frames` presents the writer is finalized with
  `complete=true`. Bindings are tracked across calls and reset on context
  changes (`eglMakeCurrent`). A layer destructor finalizes an unfinished active
  capture as incomplete with a warning. A present is recorded only when the
  forwarded swap returned `EGL_TRUE` (a failed swap does not consume a frame
  or finalize the capture). Capture start is atomic under the layer mutex, so
  concurrent first calls start exactly one capture and never latch a spurious
  failure. Adapter metadata is queried only when a GL context is current
  (never for `eglMakeCurrent(..., EGL_NO_CONTEXT)`), and an empty
  `glGetString` result does not latch the query permanently; it is retried on a
  later call. `next`-pointer resolution invokes the loader callback outside the
  layer mutex so callbacks may re-enter the layer API.

Build the test app and layer APK with `build_android.ps1` (artifacts listed
above): `perfcattle-gleslayer.apk` (`com.perfcattle.gleslayer`,
`hasCode=false`, `debuggable=true`, `extractNativeLibs=true`) and
`perfcattle-gltest.apk` (`com.perfcattle.gltest`, NativeActivity,
`libgltest.so`). Both APKs contain `arm64-v8a` and `armeabi-v7a` libraries.

The test app selects its swap entry point from the app-only system property
`debug.perfcattle.test_swap`: unset/`core` uses `eglSwapBuffers`; `khr` uses
`eglSwapBuffersWithDamageKHR`, resolved via `eglGetProcAddress` after checking
that `eglQueryString(EGL_EXTENSIONS)` advertises
`EGL_KHR_swap_buffers_with_damage`. If the extension is unavailable it logs a
fallback warning and uses `eglSwapBuffers`. The selected swap path is logged to logcat tag `PerfCattleGlesTest`
(`swap path: khr ...` / `swap path: core ...`). Both test apps also read an
app-only `debug.perfcattle.test_frames` property (default 60, clamped 1..600)
so wait-trigger/cancel e2e tests can keep the app alive longer; the e2e tests
snapshot and restore it directly via adb. The KHR swap path is verified on device: the layer records the present event as
`eglSwapBuffersWithDamageKHR` with `swap: "khr"` and `damage_rect_count: 1`.

### Captured GLES data (per draw)

The Android GLES layer records more than direct draw calls and viewport:

- `glDrawArrays`, `glDrawElements`, `glDrawRangeElements`, instanced variants,
  and `glDrawArraysIndirect` / `glDrawElementsIndirect` (the indirect argument
  buffer is snapshotted from upload/map/copy paths so `count`, `instance_count`,
  `first_index`, `base_vertex` and `base_instance` are decoded when possible).
- Per-draw render state: blend enable/factors/equations, depth test/mask/func,
  cull face/front face, color mask, stencil func/op/mask, scissor state/box,
  polygon offset, dither, sample coverage and rasterizer discard.
- Shader/program metadata: `glCreateShader` stage, `glShaderSource` source text
  (capped at 128 KiB per shader), attached-shader lists on `glLinkProgram`, and
  `glProgramBinary(OES)` cache metadata when Unity uses precompiled program
  binaries.
- `summarize_capture()` derives `draw_kind_counts`, `primitive_count`,
  `render_state_draw_counts`, `top_programs` and `render_targets` so reports and
  reviews do not have to re-aggregate the raw event stream.

### Per-draw GPU execution times (GL_EXT_disjoint_timer_query)

Setting `debug.perfcattle.gpu_timing=1` (the Python `gpu_timing=True` capture
option) makes the layer open one `TIME_ELAPSED` query around every draw it
records while a capture is active. Results are recycled asynchronously at swap
time (query results are typically available one frame later; the
capture-completing swap waits up to 200 ms so the final frame is not lost) and
written as `gpu_timings` events whose `details` hold:

- `results`: `[[draw_event_index, gpu_time_ns], ...]`
- `frame_gpu_time_ns`: sum of the draw times for that frame

Queries are skipped while the app has its own `TIME_ELAPSED` query open (same
target cannot nest) and the whole feature is disabled when the driver does not
expose `GL_EXT_disjoint_timer_query` (verified present on Adreno 750 /
SM-S9260). `summarize_capture()` folds the timings into
`gpu_timed_draw_count`, `gpu_time_ns_total`, `gpu_frame_time_ns` and
`top_gpu_draws` so the capture detail view can show a per-draw **GPU 耗时**
column directly.

**Caveat:** timer queries measure GPU execution of the API call stream, not
per-pass hardware counter breakdowns; overlapping work is attributed per draw.
For stage-level counters, combine with the frame-scoped `gpu_counters.json`
window samples described below.

**GPU hardware pass timings are not available from the GLES API layer.**
Per-frame *hardware counter attribution* is, however, collected when the KGSL
perfcounter helper is usable: the capture flow samples a fixed Adreno counter
set (RBBM cycles, SP ALU cycles, RB fragment invocations / total pass / 3D
pixels, TP L1 requests, UCHE L2 read/write beats) at the capture trigger and
again when the capture completes, and stores the per-frame deltas in
`gpu_counters.json` next to the capture (also mirrored into the manifest entry
as `frame_gpu_counters`).  Derived ratios include
`shader_invocations_per_pixel`, `early_z_rejection_pct`,
`texture_fetch_per_pixel` and L2 read/write MB.  These are window-scoped
counters from the same KGSL ioctl path Snapdragon Profiler uses — not per-pass
timings; see `perfcattle/gpu/frame_counters.py` for the exact counter set and
the same-group aliasing constraint that splits the reads into multiple
invocations.

### Limitations / notes (GLES)

- Single capture per process, first-frame/N-present window; the optional
  backbuffer thumbnail is prepared before the completing swap and committed
  only if the swap succeeds, but the GPU
  command stream and render-target/offscreen pixel data are not captured
  (`gpu_replay` exports GLES captures with `replay.supported: false` and a
  GLES-specific warning). Vertical flip is verified by the host layer test
  (`SwapCapturesFlippedTopDownThumbnail`, exact flipped bytes); the device e2e
  scene is symmetric, so its pixel checks cannot distinguish row orientation.
- Multi-ABI (`arm64-v8a` + `armeabi-v7a`) APIs 24+; runtime e2e is validated on
  `arm64-v8a` only (the reference device is 64-bit-only), while `armeabi-v7a`
  is build/packaging verified and requires a 32-bit-capable device/emulator for
  runtime validation. Target app must be debuggable (`run-as` staging of
  capture files) and reference the layer package in `<queries>` for package
  visibility. `capture_dir` is limited to 91 chars by the system property.
- First intercepted GL call starts the capture (unless `wait_trigger=1`, in
  which case it starts after the next successful Present boundary following a
  trigger); adapter metadata is queried
  from `glGetString` once a GL context is current, including before a
  boundary start when the first intercepted call is itself a swap (the wait log
  is emitted there too). If no context was ever
  current or `glGetString` returned empty strings, the adapter is retried on
  later calls and may remain empty if no usable context is ever current.
  Surface dimensions require `eglQuerySurface`.
- Binding state is a single global state per process, reset whenever
  `eglMakeCurrent` binds a different context. Applications that alternate or
  use multiple contexts concurrently may lose bindings for calls made on the
  other context (the layer's per-function `next` pointers are likewise a single
  connection/process-global set, standard for the GLES layer ABI in practice).
- Non-zero framebuffer/program/buffer objects are registered when bound; the
  default framebuffer (`0`) and already-bound state before the layer loads are
  not registered.
- Global GPU debug settings are shared per-user state; snapshots/restore are
  exact and verified. On Android 16 HWUI's in-process Vulkan preload is gated
  by the same `enable_gpu_debug_layers`/`gpu_debug_app` settings, so leave
  `gpu_debug_layers` unset/valid when capturing GLES (the GLES flow does not
  modify it).

## Windows D3D11 capture backend

The default desktop backend (`PERFCATTLE_GPU_API=d3d11`, also the default when
the variable is unset) injects `perfcattle_gpu_hook.dll` into a local target
process and records one frame of D3D11 activity into the shared capture format
v1 (`api: "d3d11"`).

### Hook scope (observation only)

Every hook calls the real implementation first and never changes arguments,
return values, or rendering behavior:

- `D3D11CreateDevice` and `D3D11CreateDeviceAndSwapChain` (d3d11.dll EAT +
  module IAT patching, including named imports).
- `CreateDXGIFactory` / `CreateDXGIFactory1` / `CreateDXGIFactory2` (dxgi.dll
  EAT + module IAT patching), plus the DXGI factory resolved through
  `IDXGIDevice::GetAdapter()->GetParent()` at device creation time.
- `IDXGIFactory(2+)` swapchain creation: `CreateSwapChain`,
  `CreateSwapChainForHwnd`, `CreateSwapChainForComposition` (per-instance
  vtable interposition). The swapchain hooks are installed only when the
  device passed to the factory is a D3D11 device (`ID3D11Device`), so D3D12
  creation on the same factory is not captured as D3D11. This covers targets
  that call `D3D11CreateDevice` and create their swapchain later through a
  DXGI factory (not only `D3D11CreateDeviceAndSwapChain`).
- `ID3D11Device`: `CreateBuffer`, `CreateTexture2D`,
  `CreateShaderResourceView`, `CreateRenderTargetView`,
  `CreateDepthStencilView`, `CreateInputLayout`, `CreateVertexShader`,
  `CreatePixelShader`, `CreateComputeShader`, `GetImmediateContext`.
- `ID3D11DeviceContext`: `ClearRenderTargetView`, `ClearDepthStencilView`,
  `OMSetRenderTargets`, `IASetInputLayout`, `IASetVertexBuffers`,
  `IASetIndexBuffer`, `IASetPrimitiveTopology`, `VSSetShader`, `PSSetShader`,
  `CSSetShader`, `PSSetShaderResources`, `CSSetShaderResources`, `Draw`,
  `DrawIndexed`, `DrawInstanced`, `DrawIndexedInstanced`, `Dispatch`.
- `IDXGISwapChain(1+)`: `Present` (frame boundary; the writer is finalized
  `complete=true` after the requested number of presents).

Captures include `swapchain`, texture/buffer/view/shader resources and
`clear` / `draw` / `dispatch` / `present` events with bound pipeline state.
Adapter vendor/device/description come from `IDXGIDevice::GetAdapter()`.

### Limitations / notes (D3D11)

- **Observation only, format v1:** the optional `thumbnail.rgba` backbuffer
  preview is captured before the completing `Present` (see "Backbuffer
  thumbnails"); no GPU command stream or general render-target pixel readback is
  stored. `gpu_replay.exe` performs an analysis/export (`replay.supported:
  false`) instead of re-executing commands; render-target thumbnails are never
  fabricated.
- **Single capture per process:** a second Trigger after a capture completed or
  was stopped is rejected explicitly because pre-existing resource/bind state
  cannot be reconstructed.
- **Factory scope:** factories created via the DXGI `CreateDXGIFactory*`
  exports after injection, or resolved from the D3D11 device at creation, are
  hooked. Factories created before injection, obtained directly via
  `GetProcAddress` after injection, or brand-new factory instances obtained by
  calling `IDXGIDevice::GetAdapter()->GetParent()` repeatedly later in the
  process, are not re-interposed. Swapchains created directly by
  `D3D11CreateDeviceAndSwapChain` are always covered.
- **Factory vtable internals:** DXGI factory implementations have private
  virtual slots after the public `IDXGIFactory7` vtable entries (used while a
  factory is destroyed). The proxy copies trailing executable vtable entries
  as well as the public slots so releasing a hooked factory during capture is
  safe; object and swapchain vtables are probed up to the highest interface the
  object reports.
- **Teardown:** on Stop or pipe loss the hook worker restores every IAT/EAT
  entry, interposed object/factory/swapchain vptr, and finalizes an active
  capture as incomplete. Copying vtables/trampolines stay allocated for the
  process lifetime so in-flight calls remain safe; freed/unloaded targets are
  skipped with recorded warnings, and verification reports any slot that still
  points at a hook. No hook or patch remains active after teardown.
- **Unknown APIs** (e.g. `vulkan`, `gles` on Windows desktop) fail explicitly
  instead of silently falling back to D3D11.

## Windows D3D12 capture backend

The Windows desktop capture hook DLL (`perfcattle_gpu_hook.dll`) supports two
independent observation-only backends. The backend is selected in the launched
target environment with `PERFCATTLE_GPU_API=d3d11|d3d12` (default `d3d11` for
backward compatibility). Only the selected backend's hooks are installed:
`api=d3d11` never installs D3D12 hooks and `api=d3d12` never installs D3D11
hooks. Unknown or unsupported values (for example `gles`, `vulkan`, `metal`)
fail explicitly during launch/CLI validation and in the hook worker (an Error
message is sent on the control pipe) instead of silently falling back. The
same selection is exposed as:

```powershell
native/build/gpu_capture.exe --probe-d3d11      # {"available": true|false}
native/build/gpu_capture.exe --probe-d3d12      # {"available": true|false}
native/build/gpu_capture.exe --exe game.exe --output capture_dir --api d3d12 --frames 1
```

C ABI: `pc_gpu_probe_d3d12()` performs a real `D3D12CreateDevice` probe
(hardware, then WARP via `IDXGIFactory4::EnumWarpAdapter`) and returns
`PC_OK` or `PC_ERR_UNAVAILABLE` with `pc_gpu_last_error()`. `pc_gpu_start_capture`
accepts `"api": "d3d11"|"d3d12"` in `options_json` (written to
`PERFCATTLE_GPU_API` in the target environment). Python
`NativeGpuBridge.probe("d3d12")` / `GpuCaptureController` options `"api"`
validate the same values and raise an explicit unsupported-API error otherwise.

### Components

| Path | Purpose |
| --- | --- |
| `native/gpu_engine/d3d12/d3d12_capture_state.{h,cpp}` | GPU-free, thread-safe recorder (`Api::D3D12`): resources, command-list bindings, events, frame boundary at Present; unit-tested without a device |
| `native/gpu_engine/d3d12/d3d12_proxy.{h,cpp}` | Per-object vtable interposition (QueryInterface-probed slot sizes, teardown restore with VirtualQuery guards) and observation hooks |
| `native/gpu_engine/d3d12/d3d12_hook.{h,cpp}` | Worker, IAT/EAT patching of `D3D12CreateDevice` and `CreateDXGIFactory*` (name and ordinal imports), teardown/verify, testable `D3D12PatchRegistry` |
| `native/gpu_engine/common/hook_entry.cpp` | Shared DLL entry point that resolves `PERFCATTLE_GPU_API` and dispatches to exactly one worker |
| `native/gpu_engine/common/gpu_api.{h,cpp}` | Backend option parsing/defaulting/validation shared by hook DLL, controller and ABI |
| `native/gpu_engine/tests/d3d12_triangle.cpp` | Synthetic hidden-window D3D12 target (hardware with WARP fallback, flip swapchain, RTV heap, root signature, graphics PSO, 3 frames) |

### Hook scope (observation only)

Every hook calls the real implementation first and never changes arguments or
return values except for forwarding through the saved real function (all
parameters, including `ClearRenderTargetView`'s `NumRects`/rect list and
`OMSetRenderTargets`'s `RTsSingleHandleToDescriptorRange` flag, are preserved):

- `D3D12CreateDevice`, `CreateDXGIFactory` / `CreateDXGIFactory1` /
  `CreateDXGIFactory2` (IAT + EAT redirection; both named and ordinal imports
  such as `D3D12CreateDevice` ordinal 101 are handled). Internal DXGI factories
  created by `D3D12CreateDevice` itself are passed through without interposition.
- `ID3D12Device`: `CreateCommandQueue`, `CreateCommandAllocator`,
  `CreateCommandList`, `CreateCommittedResource`, `CreateGraphicsPipelineState`,
  `CreateComputePipelineState`, `CreateRootSignature`, `CreateDescriptorHeap`,
  `CreateRenderTargetView`, `CreateDepthStencilView`.
- `ID3D12CommandQueue`: `ExecuteCommandLists`.
- `ID3D12GraphicsCommandList`: `Reset`, `IASetPrimitiveTopology`,
  `DrawInstanced`, `DrawIndexedInstanced`, `Dispatch`, `SetPipelineState`,
  `ResourceBarrier`, `SetDescriptorHeaps`, `SetGraphicsRootSignature`,
  `SetComputeRootSignature`, `OMSetRenderTargets`, `ClearRenderTargetView`,
  `ClearDepthStencilView`, and (when `ID3D12GraphicsCommandList4` is present)
  `BeginRenderPass` / `EndRenderPass`.
- `IDXGISwapChain(1+)`: `Present`, `Present1`, `GetBuffer`.
- `IDXGIFactory(2+)`: `CreateSwapChain`, `CreateSwapChainForHwnd`,
  `CreateSwapChainForComposition`.

Captures use the shared format v1 with `api: "d3d12"`. Resources have kinds
`swapchain`, `texture2d`/`buffer`/texture1d/3d (from `CreateCommittedResource`
and swapchain `GetBuffer`), `rtv`/`dsv`, `command_queue`, `command_allocator`,
`command_list`, `descriptor_heap`, `root_signature` and `pipeline_state`
(`details.type` `graphics`/`compute`). Events have kinds `clear`, `draw`,
`dispatch`, `barrier`, `execute_command_lists`, `render_pass` and `present`
(the frame boundary; the writer is finalized `complete=true` after the
triggered number of presents). Adapter vendor/device/description come from
DXGI (`IDXGIDevice` when available, otherwise `GetAdapterLuid` matched against
`IDXGIFactory1::EnumAdapters1`).

### Limitations

- Requires Windows 10 (build 19041+) with the Windows 10/11 SDK headers and
  libraries (`d3d12.h`, `dxgi1_6.h`, `d3d12.lib`, `dxgi.lib`); this build uses
  the 10.0.22621 SDK.
- Only the base `D3D12CreateDevice` path and DXGI factory/swapchain objects
  created through imports resolved before injection are observed. Direct
  `GetProcAddress` after injection, dynamically loaded modules after injection,
  and `CreateCommittedResource1/2`/placed or reserved resources are not
  intercepted in this slice; `CreateHeap`/descriptor copies are not tracked.
  Swapchain hooks are installed only when the creation device is a D3D12
  command queue/device, so a D3D11 application is not captured as D3D12.
- Hardware device creation is preferred with WARP (`IDXGIFactory4::EnumWarpAdapter`)
  fallback in both the probe and the `D3D12CreateDevice` hook path; captures
  work under WARP and hardware adapters.
- D3D12 command-list bindings are tracked per list pointer and cleared on
  `Reset` (the initial PSO passed to `CreateCommandList` is bound at creation).
  `ClearRenderTargetView` forwards and records `NumRects` and the rect list;
  `OMSetRenderTargets` resolves contiguous descriptor handles when
  `RTsSingleHandleToDescriptorRange` is set. Resources/bindings created before
  Trigger are flushed at capture start; one capture per process is supported (a
  second Trigger is rejected explicitly).
- Descriptor views are keyed by their CPU descriptor handle address captured at
  `CreateRenderTargetView`/`CreateDepthStencilView`; descriptors copied to
  other handles are not correlated.
- Observation only: no GPU command stream is stored; D3D12 backbuffer
  thumbnails are not yet supported (no `thumbnail` metadata/file is produced;
  captures remain valid).
  `gpu_replay.exe --input <capture dir> --json <out>` exports the same JSON
  contract for D3D12 captures as for D3D11/Vulkan with `replay.supported=false`
  and a `D3D12 GPU command replay is not supported for capture format v1`
  warning.
- Teardown on Stop or pipe loss restores IAT/EAT patches and interposed vtables
  (idempotent, VirtualQuery-guarded). Stale freed objects/modules are skipped
  with recorded warnings; an object whose vptr was freed/reused or replaced
  externally is never overwritten, and verification only fails for objects
  still pointing at the hooked table. Function-hook restore keeps patch records until teardown
  verification has re-read every slot (records are cleared on the next
  install); failed or skipped restores count as verification failures.
  Copied vtables/trampolines stay allocated for the process lifetime so
  in-flight calls remain safe.

## Configure, build, and test (used by later tasks)

Add the tool directories to `PATH` for the current shell (or invoke full paths):

```powershell
$env:PATH = "D:\tools\pypi_tools\cmake\data\bin;D:\tools\pypi_tools\bin;$env:PATH"
```

From the repository root:

```powershell
cmake -S native/gpu_engine -B native/build -G Ninja -DCMAKE_BUILD_TYPE=Debug `
  -DCMAKE_CXX_COMPILER="$PWD/scripts/zig-cxx.cmd" `
  -DFETCHCONTENT_SOURCE_DIR_GOOGLETEST="D:/tools/third_party/googletest-1.15.2"
cmake --build native/build
ctest --test-dir native/build --output-on-failure
```

### Offline GoogleTest and packaging builds

`BUILD_TESTING` is ON by default (`include(CTest)`), and GoogleTest is fetched
from GitHub only when no local source is supplied. Clean/offline test builds
auto-detect a local source in the same order that
`scripts/check_native_toolchain.ps1` uses for its diagnostic `GoogleTest:` line:

1. `-DFETCHCONTENT_SOURCE_DIR_GOOGLETEST=<path>` or the
   `FETCHCONTENT_SOURCE_DIR_GOOGLETEST` environment variable
2. `PC_GOOGLETEST_SOURCE` environment variable
3. `<repo>/third_party/googletest-1.15.2`
4. `<repo>/native/third_party/googletest-1.15.2`
5. `D:/tools/third_party/googletest-1.15.2` (known local cache on this machine)

The first candidate containing both `CMakeLists.txt` and
`googletest/CMakeLists.txt` is used without network access; configure prints
`Using local GoogleTest source: <path>`. The toolchain check's `GoogleTest:`
line is informational only; packaging does not need it.

Packaging builds (`packaging/windows/build.ps1`) configure with
`-DBUILD_TESTING=OFF`, so they never download or compile GoogleTest and work
offline with only the toolchain installed. For a test build with no local
source and no network, configure with `-DBUILD_TESTING=OFF` as well.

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
