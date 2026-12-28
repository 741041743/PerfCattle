# PerfCattle Windows Packaging

Portable one-dir PyInstaller build of the PerfCattle desktop application and
the native GPU engine (`native/gpu_engine`). A clean Windows machine with no
Python, Flask, browser, RenderDoc, Android SDK or Java can extract the portable
zip and launch `PerfCattle.exe`; the native D3D11 probe works out of the box.

## Portable runtime layout

```text
PerfCattle/
  PerfCattle.exe
  _internal/
    perfcattle/                    # packaged Python modules + package data
      assets/adb/                  # bundled adb (code resolves this copy)
      assets/unity/                # PerfCattleCapture.cs helper and docs
      assets/report_template/      # HTML report templates
      assets/scrcpy/               # bundled scrcpy for screen recording
      core/config.json
    native/gpu_engine/
      perfcattle_gpu.dll
      perfcattle_gpu_hook.dll
      gpu_capture.exe
      gpu_replay.exe
      gpu_android.exe              # Android adb probe/capture/trigger/cancel/cleanup CLI
    assets/                        # extra copies matching the legacy layout
      adb/
      unity/
      android/gpu/                 # Android Vulkan + GLES capture layer APKs
        perfcattle-gpulayer.apk
        perfcattle-gleslayer.apk
    PySide6/...                    # Qt libraries + plugins/platforms/qwindows.dll
```

The `_internal/docs/` entry from the task layout is intentionally not bundled:
the repository has no user-facing runtime documentation assets (the packaging
documentation is this README in the source tree). Add a docs data entry to
`perfcattle.spec` if such assets are introduced.

The app resolves the native engine from `sys._MEIPASS/native/gpu_engine` (which
is `_internal/native/gpu_engine`) and also checks `<exe>/_internal/native/gpu_engine`
and `<exe>/native/gpu_engine`. `PERFCATTLE_GPU_BIN_DIR`, `PERFCATTLE_GPU_LIB` and
`PERFCATTLE_GPU_HOOK_DLL` still override discovery for local debugging.

Runtime state is **not** stored inside the application folder. On first run the
packaged app selects a per-user writable directory:

| Path | Default (packaged) | Override | Development (source) |
| --- | --- | --- | --- |
| data home | `%LOCALAPPDATA%\PerfCattle` (fallback `%USERPROFILE%\PerfCattle`) | `PERFCATTLE_HOME` | current working directory |
| reports | `<data home>\report` | `PERFCATTLE_REPORT_DIR` | `<cwd>\report` |
| config caches | `<data home>\config` | `PERFCATTLE_CONFIG_DIR` | `~\.perfcattle` |
| logs | `<data home>\logs\perfcattle.log` | via `PERFCATTLE_HOME` | `<cwd>\logs\perfcattle.log` |

`PERFCATTLE_HOME` also activates the data-home layout when running from source,
which is how the smoke test keeps artifacts out of the repository.

## Build prerequisites (build machine)

* Windows 10/11 x64
* Python 3.13 with `PySide6-Essentials>=6.5` and `PyInstaller>=6`
  (`pip install -e ".[build]"`)
* CMake >= 3.25, Ninja >= 1.11
* A C++17 compiler: **MSVC Build Tools preferred** (the script locates
  `vcvars64.bat` via vswhere and builds with `cl` + Ninja + static CRT `/MT`),
  with the portable zig wrapper (`scripts/zig-cxx.cmd`, configured via
  `PC_ZIG`/`PC_VCVARS`) as the non-administrator fallback
* Windows SDK 10 headers/libs for `d3d11`, `dxgi`, `d3dcompiler`
* Optional: `scripts/check_native_toolchain.ps1` verifies all of the above
* GoogleTest is only needed for native tests, not for packaging: `build.ps1`
  passes `-DBUILD_TESTING=OFF` to CMake so clean/offline native builds do not
  fetch anything. Native test builds should pass
  `-DFETCHCONTENT_SOURCE_DIR_GOOGLETEST=<path>` (for example
  `D:/tools/third_party/googletest-1.15.2`); see `native/README.md`.

Runtime target: Windows 10/11 x64 (D3D11 and the Universal CRT are OS
components). Nothing else is required on the target machine.

## Build

From the repository root (PowerShell 5.1+):

```powershell
powershell -ExecutionPolicy Bypass -File packaging/windows/build.ps1
```

Optional switches:

| Switch | Effect |
| --- | --- |
| `-SkipNativeBuild` | reuse existing `native/build/*.dll` / `*.exe` |
| `-SkipSmoke` | do not launch the packaged `--self-test` |
| `-BuildAndroidLayer` | force rebuilding Android Vulkan + GLES/EGL layer/test APKs + layer `.so`s (requires NDK + SDK); without this flag existing `native/build/android/*.apk` are reused and the script builds them automatically when missing |
| `-Configuration <type>` | CMake build type (default `Release`) |

Environment overrides used by the script: `PC_PYTHON`, `PC_CMAKE`, `PC_NINJA`,
`PC_VCVARS` (explicit `vcvars64.bat` path when MSVC is installed in a
non-standard location).

The script:

1. runs `scripts/check_native_toolchain.ps1` (unless `-SkipNativeBuild`) and
   configures/builds `native/gpu_engine` into `native/build` using MSVC when
   available (importing `vcvars64.bat`; a stale cache from the portable zig
   toolchain is rebuilt automatically) or the zig fallback otherwise;
2. runs `python -m PyInstaller packaging/windows/perfcattle.spec --noconfirm
   --clean --distpath dist --workpath packaging/windows/build`;
3. verifies `dist/PerfCattle/PerfCattle.exe`, the five native engine artifacts
   under `_internal/native/gpu_engine` (`perfcattle_gpu.dll`,
   `perfcattle_gpu_hook.dll`, `gpu_capture.exe`, `gpu_replay.exe`,
   `gpu_android.exe`), the Android GPU layer APKs under
   `_internal/assets/android/gpu/` (`perfcattle-gpulayer.apk`,
   `perfcattle-gleslayer.apk`), bundled assets/templates/config and the Qt
   `qwindows.dll` platform plugin;
4. runs `dist/PerfCattle/PerfCattle.exe --self-test --self-test-output
   packaging/windows/build/smoke-result.json` and checks `ok: true`;
5. creates `dist/PerfCattle-<version>-windows-x64.zip` (portable zip containing
   the `PerfCattle/` directory).

The Android layer APKs are bundled in the Windows zip at
`_internal/assets/android/gpu/` so the desktop “GPU 抓帧 → 当前 Android 应用”
flow works out of the box with the bundled adb. If the APKs are missing from
`native/build/android`, the script runs
`native/gpu_engine/android/build_android.ps1` automatically (requires NDK +
SDK); pass `-BuildAndroidLayer` to force a rebuild and additionally copy the
APKs, test APKs and layer `.so` files to `dist/android/`. The APKs are
multi-ABI (`arm64-v8a` + `armeabi-v7a` native libraries) and debug-signed for
adb deployment (see `native/README.md`).

The script exits non-zero on any failure and prints the final artifact paths.

### Native runtime dependencies

PE import inspection (`llvm-objdump`/objdump equivalent) of the built binaries:

* `perfcattle_gpu.dll` -> `d3d11.dll`, `KERNEL32.dll`, `ntdll.dll`, UCRT
  `api-ms-win-crt-*` (all OS DLLs)
* `perfcattle_gpu_hook.dll` -> `KERNEL32.dll`, `ntdll.dll`, UCRT (all OS DLLs)
* `gpu_capture.exe` -> `perfcattle_gpu.dll` + `KERNEL32.dll`, `ntdll.dll`, UCRT
* `gpu_replay.exe` -> `KERNEL32.dll`, `ntdll.dll`, UCRT (all OS DLLs)

`gpu_capture.exe` loads `perfcattle_gpu.dll` from its own directory, which the
bundle preserves under `_internal/native/gpu_engine`. No extra runtime DLLs
need bundling beyond Windows system components.

## Smoke test

From source (no display required, JSON on stdout):

```powershell
$env:PERFCATTLE_HOME = "$env:TEMP\perfcattle-smoke"
python -m perfcattle.desktop --self-test
```

From the packaged build (windowed GUI subsystem has no console; write the
result to a file):

```powershell
dist\PerfCattle\PerfCattle.exe --self-test --self-test-output dist\smoke.json
Get-Content dist\smoke.json
```

Example result:

```json
{"ok": true, "version": "1.0.10", "frozen": true, "data_dir": "C:\\Users\\user\\AppData\\Local\\PerfCattle", "report_dir": "C:\\Users\\user\\AppData\\Local\\PerfCattle\\report", "config_dir": "C:\\Users\\user\\AppData\\Local\\PerfCattle\\config", "gpu_probe": {"available": true, "api": "d3d11"}}
```

* `ok = runtime dirs prepared AND gpu_probe returned a result`
* `gpu_probe.available` may be `false` on a machine without D3D11; the runtime
  still exits `0` when `ok` is `true` (the build script warns on this case).
* Runtime directory or probe-call failures exit non-zero and report JSON/error
  on stderr.
* `--self-test` never creates a `QApplication`, so it runs headless/CI without
  a desktop session.
* Running `--self-test` from source **without** `PERFCATTLE_HOME` reports the
  legacy `cwd/report` and `~/.perfcattle` paths but does not create them (the
  legacy service import is isolated in a temporary directory that is removed
  afterwards). Set `PERFCATTLE_HOME` (as above) to have the smoke test create
  and verify writable runtime directories.

## Signing (release prerequisite)

The build script intentionally produces an **unsigned** development artifact
and never signs silently. Release builds must be Authenticode-signed before
distribution:

1. Obtain a code-signing certificate (EV or OV) and its `.pfx`/Thumbprint.
2. Sign the executable and native binaries with SHA-256 + RFC 3161 timestamp:

   ```powershell
   signtool sign /fd SHA256 /td SHA256 /tr http://timestamp.digicert.com `
     /f release-cert.pfx /p <password> `
     dist\PerfCattle\PerfCattle.exe `
     dist\PerfCattle\_internal\native\gpu_engine\*.dll `
     dist\PerfCattle\_internal\native\gpu_engine\*.exe
   signtool verify /pa /v dist\PerfCattle\PerfCattle.exe
   ```

3. Only then create the release zip. Unsigned builds will trigger Windows
   SmartScreen warnings on other machines.
4. Keep the certificate/key outside the repository; never commit signing
   material.

## Scope and limitations

* The native GPU capture engine supports **D3D11 and D3D12 capture on Windows**
  via the injected `perfcattle_gpu_hook.dll` (local target process launched by
  the app), selected with `PERFCATTLE_GPU_API=d3d11|d3d12` / the capture
  `--api` option (default `d3d11`). D3D11 hooks `D3D11CreateDevice*`, DXGI
  factory swapchain creation (`CreateSwapChain`/`CreateSwapChainForHwnd`/
  `CreateSwapChainForComposition`) and swapchain `Present` in addition to
  device/context draw calls, so targets using `D3D11CreateDevice` + DXGI
  factories are captured too (see `native/README.md` for scope/limitations).
  D3D12 capture is observation-only (same
  format v1 event/resource records and JSON export contract as D3D11; no
  command replay or pixel readback), hooks `D3D12CreateDevice` / DXGI
  factories / swapchains / `ID3D12Device` / command list / command queue calls,
  and reports explicit unsupported errors for unknown APIs. D3D12 capture
  requires a Windows 10/11 SDK build, supports hardware with WARP fallback, and
  allows one capture per process (swapchain hooks only attach to D3D12
  swapchains). Vulkan, OpenGL and
  GLES desktop capture are future phases and are not included in this package
  (Android Vulkan capture tooling is bundled separately for Android flows).
* Capture is initiated from the desktop application; the hook DLL is injected
  into the selected local executable, not into system-wide processes.
* No RenderDoc dependency and no external Python runtime are required for the
  desktop application, Android collection or the native D3D11 GPU engine.
* The package bundles the Android `adb`/`scrcpy` assets and desktop report
  tooling. iOS live capture is not supported in the portable build: the legacy
  Instruments worker is spawned as a Python module and the iOS 17+ modern
  worker (`perfcattle.collector.ios_modern_worker`, intentionally excluded from
  this bundle) requires an isolated pip-installed runtime that
  `IOSDependencies.start()` refuses to create when frozen. Use a source
  checkout for iOS capture.
* One-dir layout (`PerfCattle/` + `_internal/`) is intentional: it avoids
  one-file extraction overhead and keeps the native DLLs discoverable next to
  `gpu_capture.exe`.
