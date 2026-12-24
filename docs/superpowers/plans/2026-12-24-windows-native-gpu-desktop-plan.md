# Windows Desktop App & Native GPU Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将性能牛从 Flask/浏览器工具升级为 Windows 原生桌面应用，并在性能牛自身构建体系中实现纯自研 GPU API 拦截/回放引擎，先完成 Windows D3D11 垂直切片，再扩展 Android Vulkan、Android GLES 和 Windows D3D12。

**Architecture:** 保留现有 Python 采集、设备、报告和 Unity PlayerConnection 核心，新增 PySide6 桌面壳，通过进程内 service facade 调用核心；不再以 Flask/HTML 作为用户界面。GPU 引擎使用独立 C++ CMake 工程和稳定 C ABI，首期实现 D3D11 启动注入/运行时 hook、帧事件记录、资源元数据和 JSON 导出；后续 API 后端复用统一 capture/replay schema，而不是复制 UI 或 Python 逻辑。

**Tech Stack:** Python 3.10+、PySide6、PyInstaller、C++17、CMake、Ninja、MSVC Build Tools、Windows SDK、Direct3D 11 SDK；第二阶段加入 Android NDK/SDK、Vulkan headers/loader；测试使用 pytest、CTest、GoogleTest（仅原生模块）。

## Global Constraints

- **外部 RenderDoc 不作为运行时依赖，也不作为源码依赖。**
- **GPU 引擎第一阶段只承诺 Windows D3D11。** 不在首阶段宣称支持 D3D12、Vulkan、OpenGL/GLES、任意非 Windows 平台。
- **Windows 桌面应用必须复用现有 Python 核心。** 不能在 UI 迁移阶段重写 collector/device/report/Unity 逻辑。
- **Python 与 C++ 通过版本化 C ABI / JSON 文件协议通信。** 不让 PySide6 直接依赖 C++ 内部类。
- **所有捕获动作必须可取消、可超时、可清理注入状态。** 目标进程崩溃或 PerfCattle 退出不能留下永久 hook 状态。
- **报告文件向后兼容。** 现有 `report/<scene>/`、Unity `.raw`、`.snap`、FrameDebugger JSON 和 ZIP 导出不能因桌面迁移失效。
- **所有新增功能先写失败测试，再写最小实现。** 每个任务完成后单独运行该任务测试并提交独立 commit。
- **安装工具链前确认磁盘位置。** 将 VS Build Tools/CMake/Ninja 安装到 `D:` 或系统默认位置，不把大型工具链装到当前 `F:` 工作盘；原生构建输出不要提交到 Git。
- **源码许可证必须保留。** 纯自研引擎不复制 RenderDoc 源码；若未来引用第三方代码，必须在 `THIRD_PARTY_NOTICES.md` 记录来源、版本和许可证。

---

## 目标目录结构

```text
PerfCattle/
├── perfcattle/
│   ├── core/                         # 现有配置、ADB、指标模型
│   ├── collector/                    # 现有系统采集器
│   ├── device/                       # 现有 Android/iOS 设备层
│   ├── report/                       # 现有报告/导出层
│   ├── unity/                        # 现有 Unity 协议与原生帧分析
│   ├── desktop/                      # 新增 PySide6 应用层
│   │   ├── app.py                    # QApplication 生命周期
│   │   ├── main_window.py            # 主窗口与页面路由
│   │   ├── service.py                # Python 核心 facade
│   │   ├── models.py                 # UI-facing dataclasses
│   │   ├── workers.py                # QThread/QRunnable 任务
│   │   ├── pages/                    # Live/Reports/Analysis/Settings 页面
│   │   └── widgets/                  # 指标卡、曲线、表格、日志面板
│   └── gpu/
│       ├── bridge.py                 # Python 到原生 GPU bridge 的调用层
│       ├── schema.py                 # capture schema 版本与校验
│       └── controller.py              # 进程生命周期、抓帧任务、产物归档
├── native/
│   └── gpu_engine/
│       ├── CMakeLists.txt
│       ├── include/perfcattle_gpu.h  # 稳定 C ABI
│       ├── common/                   # ID、序列化、日志、线程、结果码
│       ├── capture/                  # frame/session/event/resource schema
│       ├── replay/                   # capture 文件读取与 JSON 导出
│       ├── d3d11/                    # 第一阶段 D3D11 hook/injection
│       ├── control/                  # trigger/IPC/target lifecycle
│       ├── cli/                      # gpu_capture.exe / gpu_replay.exe
│       └── tests/                    # GoogleTest + synthetic D3D11 fixtures
├── packaging/
│   ├── windows/                     # PyInstaller spec、安装包、runtime layout
│   └── native/                      # CMake install/package scripts
├── tests/
│   ├── test_desktop_*.py
│   ├── test_gpu_bridge.py
│   └── test_gpu_report_integration.py
└── docs/superpowers/plans/
```

---

## Phase 0：工具链与工程基线

### Task 1: 安装并锁定 Windows 原生工具链

**Files:**
- Create: `native/README.md`
- Create: `native/toolchain/requirements.txt`
- Create: `scripts/check_native_toolchain.ps1`
- Modify: `.gitignore`

**Interfaces:**
- Produces a reproducible toolchain check that later native tasks can run before configuring CMake.
- Required tools: MSVC C++ workload, Windows 10/11 SDK, CMake >= 3.25, Ninja >= 1.11, Python build environment.

- [ ] **Step 1: Write the toolchain check script**

  `scripts/check_native_toolchain.ps1` must locate `cmake`, `ninja`, `cl.exe`, `link.exe`, and Windows SDK headers, then print versions and exit non-zero when any required tool is missing.

- [ ] **Step 2: Run the check before installing tools**

  Run:

  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/check_native_toolchain.ps1
  ```

  Expected initially: FAIL listing missing MSVC/CMake/Ninja.

- [ ] **Step 3: Install tools interactively**

  Use Visual Studio Installer with the **Desktop development with C++** workload, Windows SDK, CMake tools, and Ninja. Install to `D:` where possible. Do not use `winget --silent` because UAC and installer selection must remain visible.

- [ ] **Step 4: Run the check again**

  Expected: PASS and output similar to:

  ```text
  MSVC: available
  Windows SDK: available
  CMake: 3.x
  Ninja: 1.x
  ```

- [ ] **Step 5: Add toolchain notes and ignore build outputs**

  Add `native/build/`, `native/out/`, `.vs/`, `*.user`, and generated DLL/EXE outputs to `.gitignore`. Document the actual installed versions in `native/README.md`.

- [ ] **Step 6: Commit**

  ```bash
  git add scripts/check_native_toolchain.ps1 native/README.md native/toolchain/requirements.txt .gitignore
  git commit -m "build: establish Windows native toolchain checks"
  ```

**Acceptance:** The check passes on the development machine and fails with a useful diagnostic on a clean machine.

---

### Task 2: Scaffold the native GPU engine and C ABI

**Files:**
- Create: `native/gpu_engine/CMakeLists.txt`
- Create: `native/gpu_engine/include/perfcattle_gpu.h`
- Create: `native/gpu_engine/common/result.h`
- Create: `native/gpu_engine/common/result.cpp`
- Create: `native/gpu_engine/cli/gpu_capture_main.cpp`
- Create: `native/gpu_engine/cli/gpu_replay_main.cpp`
- Create: `native/gpu_engine/tests/test_result.cpp`
- Modify: `.gitignore`

**Interfaces:**

```cpp
// include/perfcattle_gpu.h
PC_EXPORT uint32_t pc_gpu_engine_version();
PC_EXPORT const char* pc_gpu_last_error();
PC_EXPORT int pc_gpu_probe_d3d11();
PC_EXPORT int pc_gpu_start_capture(const char* target_exe, const char* target_args,
                                   const char* output_path, const char* options_json,
                                   uint32_t* session_id);
PC_EXPORT int pc_gpu_trigger_capture(uint32_t session_id, uint32_t frame_count);
PC_EXPORT int pc_gpu_stop_capture(uint32_t session_id);
PC_EXPORT int pc_gpu_replay_to_json(const char* capture_path, const char* json_path,
                                    const char* options_json);
PC_EXPORT int pc_gpu_shutdown();
```

- [ ] **Step 1: Write CMake and a failing version/probe test**

  Configure a static common library, `perfcattle_gpu.dll`, `gpu_capture.exe`, `gpu_replay.exe`, and GoogleTest target. The first test asserts the ABI version is non-zero and result codes are stable.

- [ ] **Step 2: Configure and run CTest**

  ```powershell
  cmake -S native/gpu_engine -B native/build -G Ninja -DCMAKE_BUILD_TYPE=Debug
  cmake --build native/build
  ctest --test-dir native/build --output-on-failure
  ```

  Expected initial test failure until the version function exists.

- [ ] **Step 3: Implement the minimal ABI and CLIs**

  `gpu_capture.exe --probe-d3d11` prints JSON `{ "available": true|false }`; `gpu_replay.exe --version` prints the engine schema version. All failures populate `pc_gpu_last_error()` and return a non-zero result code.

- [ ] **Step 4: Add deterministic C ABI tests**

  Test invalid paths, duplicate shutdown, unknown session IDs, and JSON error output. Do not start a real target process in this task.

- [ ] **Step 5: Commit**

  ```bash
  git add native/gpu_engine .gitignore
  git commit -m "feat: scaffold native GPU engine ABI"
  ```

**Acceptance:** CMake builds on Windows, CTest passes, and Python is not needed to run the native probe/CLI.

---

## Phase 1：Windows 原生 D3D11 垂直切片

### Task 3: Define the versioned capture schema

**Files:**
- Create: `native/gpu_engine/capture/capture_schema.h`
- Create: `native/gpu_engine/capture/capture_schema.cpp`
- Create: `native/gpu_engine/capture/capture_writer.h`
- Create: `native/gpu_engine/capture/capture_writer.cpp`
- Create: `native/gpu_engine/replay/capture_reader.h`
- Create: `native/gpu_engine/replay/capture_reader.cpp`
- Create: `perfcattle/gpu/schema.py`
- Create: `tests/test_gpu_schema.py`
- Create: `native/gpu_engine/tests/test_capture_schema.cpp`

**Interfaces:**

Capture schema version 1 must represent:

```json
{
  "format": "perfcattle-gpu-capture",
  "format_version": 1,
  "api": "d3d11",
  "adapter": {"vendor_id": 0, "device_id": 0, "description": ""},
  "frame": {"index": 0, "begin_ns": 0, "end_ns": 0},
  "resources": [],
  "events": [],
  "warnings": [],
  "complete": true
}
```

C++ interfaces:

```cpp
bool CaptureWriter::open(const std::filesystem::path&, Api api);
bool CaptureWriter::write_resource(const ResourceRecord&);
bool CaptureWriter::write_event(const EventRecord&);
bool CaptureWriter::finish(bool complete);
CaptureDocument CaptureReader::read(const std::filesystem::path&);
```

- [ ] **Step 1: Write schema fixtures and failure tests**
- [ ] **Step 2: Implement length-prefixed binary records with a JSON sidecar**
- [ ] **Step 3: Validate truncation, unknown record kinds, and forward-compatible fields**
- [ ] **Step 4: Implement Python schema validation and summary extraction**
- [ ] **Step 5: Run CTest and pytest**
- [ ] **Step 6: Commit**

```bash
git add native/gpu_engine/capture native/gpu_engine/replay perfcattle/gpu tests/test_gpu_schema.py
 git commit -m "feat: add versioned GPU capture schema"
```

**Acceptance:** A synthetic capture can be written by C++ and read by both C++ and Python; a truncated capture is reported as incomplete, never silently accepted.

---

### Task 4: Implement D3D11 process launch/injection control

**Files:**
- Create: `native/gpu_engine/control/target_process.h`
- Create: `native/gpu_engine/control/target_process.cpp`
- Create: `native/gpu_engine/control/pipe_protocol.h`
- Create: `native/gpu_engine/control/pipe_protocol.cpp`
- Modify: `native/gpu_engine/include/perfcattle_gpu.h`
- Create: `native/gpu_engine/tests/test_pipe_protocol.cpp`

**Interfaces:**

```cpp
struct TargetSession {
  uint32_t id;
  uint32_t pid;
  HANDLE process;
  HANDLE control_pipe;
};

Result launch_d3d11_target(const std::wstring& exe,
                           const std::wstring& args,
                           const std::filesystem::path& capture_path,
                           TargetSession* out);
Result trigger_target(TargetSession&, uint32_t frames);
Result stop_target(TargetSession&);
```

- [ ] **Step 1: Write pipe protocol tests using a fake server**
- [ ] **Step 2: Implement length/type/CRC validation for control messages**
- [ ] **Step 3: Implement target launch with suspended process creation**
- [ ] **Step 4: Add a no-hook probe mode that launches and terminates a harmless test executable**
- [ ] **Step 5: Ensure all handles close on timeout, process exit, and cancellation**
- [ ] **Step 6: Commit**

**Acceptance:** The controller launches a target, establishes the named pipe, sends a trigger/stop command, and cleans up without leaking handles. Hook DLL injection itself is the next task.

---

### Task 5: Implement the D3D11 hook DLL and frame event recorder

**Files:**
- Create: `native/gpu_engine/d3d11/d3d11_hook.h`
- Create: `native/gpu_engine/d3d11/d3d11_hook.cpp`
- Create: `native/gpu_engine/d3d11/d3d11_proxy_device.h`
- Create: `native/gpu_engine/d3d11/d3d11_proxy_device.cpp`
- Create: `native/gpu_engine/d3d11/d3d11_proxy_context.h`
- Create: `native/gpu_engine/d3d11/d3d11_proxy_context.cpp`
- Create: `native/gpu_engine/d3d11/d3d11_capture_state.h`
- Create: `native/gpu_engine/d3d11/d3d11_capture_state.cpp`
- Modify: `native/gpu_engine/CMakeLists.txt`
- Create: `native/gpu_engine/tests/test_d3d11_records.cpp`

**Scope of first implementation:**

Hook only these D3D11 calls initially:

- Device creation / swapchain discovery
- `ClearRenderTargetView`
- `ClearDepthStencilView`
- `OMSetRenderTargets`
- `IASetInputLayout`
- `IASetVertexBuffers`
- `IASetIndexBuffer`
- `VSSetShader` / `PSSetShader` / `CSSetShader`
- `PSSetShaderResources`
- `Draw` / `DrawIndexed` / `DrawInstanced` / `DrawIndexedInstanced`
- `Dispatch`
- `Present`

- [ ] **Step 1: Create synthetic D3D11 test app**

  Create `native/gpu_engine/tests/d3d11_triangle.cpp` that clears a target and draws a triangle, then exits after three presents.

- [ ] **Step 2: Write failing capture assertions**

  Assert the capture contains one clear, one draw, one present, resource IDs for the RTV/VB/IB/shaders, and a non-zero frame duration.

- [ ] **Step 3: Implement hook/proxy objects**

  Use COM proxy objects with correct `IUnknown`/`QueryInterface`/`AddRef`/`Release` behavior. Every hook must call the real function first unless the capture policy explicitly says otherwise; the first version is observation-only and must not alter rendering.

- [ ] **Step 4: Implement capture trigger and frame boundaries**

  Trigger one or more frames through the named pipe. End a frame at `Present`; record a warning when no present occurs before timeout.

- [ ] **Step 5: Write resource metadata and event records**

  Record dimensions/format for textures and render targets, buffer lengths/strides, shader object IDs, topology, vertex/index counts, instance counts, bound resource IDs, and pipeline state snapshots.

- [ ] **Step 6: Run the synthetic app under the hook**

  ```powershell
  cmake --build native/build --config Debug
  native/build/gpu_engine/tests/d3d11_triangle.exe
  native/build/gpu_capture.exe --exe native/build/tests/d3d11_triangle.exe --output report/gpu_test
  native/build/gpu_replay.exe --input report/gpu_test --json report/gpu_test.json
  ```

- [ ] **Step 7: Commit**

  ```bash
  git add native/gpu_engine/d3d11 native/gpu_engine/control native/gpu_engine/tests
  git commit -m "feat: capture a Windows D3D11 frame natively"
  ```

**Acceptance:** The synthetic D3D11 triangle produces a complete capture and JSON without RenderDoc, Unity, Python, or a browser.

---

### Task 6: Implement D3D11 replay/export for the first vertical slice

**Files:**
- Create: `native/gpu_engine/replay/d3d11_replay.h`
- Create: `native/gpu_engine/replay/d3d11_replay.cpp`
- Modify: `native/gpu_engine/cli/gpu_replay_main.cpp`
- Create: `tests/fixtures/gpu_d3d11_expected.json`
- Create: `tests/test_gpu_report_integration.py`

**Interfaces:**

```cpp
Result replay_capture(const std::filesystem::path& capture,
                      const ReplayOptions&, ReplaySummary* out);
Result export_capture_json(const std::filesystem::path& capture,
                           const std::filesystem::path& output_json);
```

- [ ] **Step 1: Write expected JSON fixture for the triangle capture**
- [ ] **Step 2: Implement replay reader and event/resource summary**
- [ ] **Step 3: Add optional thumbnail readback for render targets**
- [ ] **Step 4: Export warnings for unsupported replay operations instead of fabricating results**
- [ ] **Step 5: Test capture → replay → JSON end to end**
- [ ] **Step 6: Commit**

**Acceptance:** The native JSON schema is stable and can be consumed without the C++ binary after export.

---

## Phase 2：Python 核心与 Windows 桌面应用

### Task 7: Extract a Python service facade from the Flask routes

**Files:**
- Create: `perfcattle/application/__init__.py`
- Create: `perfcattle/application/service.py`
- Create: `perfcattle/application/events.py`
- Create: `perfcattle/application/models.py`
- Modify: `perfcattle/view/apm_api.py`
- Modify: `perfcattle/view/device_api.py`
- Modify: `perfcattle/view/unity_api.py`
- Modify: `perfcattle/view/report_api.py`
- Create: `tests/test_application_service.py`

**Interfaces:**

```python
class PerfCattleService:
    def list_devices(self, platform: str) -> list[DeviceInfo]: ...
    def select_target(self, platform: str, device: str, package: str, process: str | None = None) -> TargetInfo: ...
    def start_apm(self, options: CaptureOptions) -> SessionInfo: ...
    def stop_apm(self) -> ReportInfo: ...
    def unity_status(self) -> dict: ...
    def capture_unity_frame(self, frames: int = 1, timeout: float = 10) -> dict: ...
    def list_reports(self) -> list[ReportInfo]: ...
    def load_report(self, scene: str) -> ReportData: ...
    def export_report(self, scene: str, destination: str) -> str: ...
    def subscribe(self, callback: Callable[[AppEvent], None]) -> Callable[[], None]: ...
```

- [ ] **Step 1: Write facade tests using existing collector/device mocks**
- [ ] **Step 2: Move request parsing out of routes into typed service methods**
- [ ] **Step 3: Add event publication for metric samples, Unity status, capture progress, errors, and report completion**
- [ ] **Step 4: Keep Flask routes as thin compatibility adapters**
- [ ] **Step 5: Run all existing API tests plus facade tests**
- [ ] **Step 6: Commit**

**Acceptance:** The entire current monitoring flow can run from Python without starting Flask or opening a browser.

---

### Task 8: Build the PySide6 desktop shell and live capture page

**Files:**
- Create: `perfcattle/desktop/app.py`
- Create: `perfcattle/desktop/main_window.py`
- Create: `perfcattle/desktop/service.py`
- Create: `perfcattle/desktop/workers.py`
- Create: `perfcattle/desktop/pages/live_page.py`
- Create: `perfcattle/desktop/widgets/metric_card.py`
- Create: `perfcattle/desktop/widgets/metric_grid.py`
- Create: `perfcattle/desktop/widgets/log_panel.py`
- Create: `tests/test_desktop_service.py`
- Modify: `setup.py`

**Interfaces:**

```python
# perfcattle/desktop/app.py
def main() -> int: ...

# perfcattle/desktop/workers.py
class ServiceWorker(QRunnable):
    def __init__(self, fn: Callable, *args, **kwargs): ...

# perfcattle/desktop/pages/live_page.py
class LivePage(QWidget):
    def refresh_devices(self) -> None: ...
    def start_capture(self) -> None: ...
    def stop_capture(self) -> None: ...
    def capture_unity_frame(self) -> None: ...
```

- [ ] **Step 1: Add PySide6 dependency and import guard**
- [ ] **Step 2: Build a window with navigation and a service-owned worker pool**
- [ ] **Step 3: Implement device/package/process selection**
- [ ] **Step 4: Implement live metric cards and event-driven updates**
- [ ] **Step 5: Implement start/stop capture without blocking the UI thread**
- [ ] **Step 6: Add a FrameDebugger button that calls the existing service method**
- [ ] **Step 7: Run the desktop app manually and add widget-level tests**
- [ ] **Step 8: Commit**

**Acceptance:** A Windows window can select an Android target, start/stop APM, show live metrics, and trigger the existing Unity FrameDebugger without Flask.

---

### Task 9: Port reports, analysis, compare, settings, and logs to desktop pages

**Files:**
- Create: `perfcattle/desktop/pages/reports_page.py`
- Create: `perfcattle/desktop/pages/report_detail_page.py`
- Create: `perfcattle/desktop/pages/analysis_page.py`
- Create: `perfcattle/desktop/pages/compare_page.py`
- Create: `perfcattle/desktop/pages/settings_page.py`
- Create: `perfcattle/desktop/widgets/report_table.py`
- Create: `perfcattle/desktop/widgets/capture_detail.py`
- Create: `perfcattle/desktop/widgets/charts.py`
- Create: `tests/test_desktop_report_pages.py`

**Interfaces:**

```python
class ReportsPage(QWidget):
    def reload(self) -> None: ...
    def open_report(self, scene: str) -> None: ...
    def export_report(self, scene: str, destination: str) -> None: ...

class ReportDetailPage(QWidget):
    def set_report(self, report: ReportData) -> None: ...
    def export_html(self) -> None: ...

class ComparePage(QWidget):
    def compare(self, scenes: list[str]) -> None: ...
```

- [ ] **Step 1: Port report list and capture list first**
- [ ] **Step 2: Port Unity FrameDebugger detail with screenshot/thumbnail/Pass/resource tables**
- [ ] **Step 3: Port analysis timeline/hierarchy and comparison charts**
- [ ] **Step 4: Port settings and persisted selections**
- [ ] **Step 5: Add desktop export/open-folder actions**
- [ ] **Step 6: Compare desktop results against current HTML fixtures**
- [ ] **Step 7: Commit**

**Acceptance:** Existing reports can be viewed/exported/compared from the desktop app with no browser route.

---

## Phase 3：Python ↔ native GPU bridge

### Task 10: Add the GPU controller and native bridge

**Files:**
- Create: `perfcattle/gpu/__init__.py`
- Create: `perfcattle/gpu/controller.py`
- Create: `perfcattle/gpu/bridge.py`
- Create: `perfcattle/gpu/schema.py`
- Create: `tests/test_gpu_bridge.py`
- Modify: `perfcattle/application/service.py`
- Modify: `perfcattle/desktop/pages/live_page.py`

**Interfaces:**

```python
class GpuCaptureController:
    def probe(self, api: str = "d3d11") -> dict: ...
    def start_desktop_capture(self, exe: str, args: str, options: dict) -> GpuSession: ...
    def trigger(self, session: GpuSession, frames: int = 1) -> None: ...
    def stop(self, session: GpuSession) -> GpuCapture: ...
    def replay_json(self, capture_path: str) -> dict: ...
```

- [ ] **Step 1: Write bridge tests with a fake native CLI**
- [ ] **Step 2: Implement subprocess lifecycle, stdout JSON events, cancellation, timeout and cleanup**
- [ ] **Step 3: Connect desktop LivePage to a “GPU Frame Capture” action separate from Unity FrameDebugger**
- [ ] **Step 4: Store GPU captures under `report/<scene>/gpu/` and add report manifest entries**
- [ ] **Step 5: Add a GPU capture detail widget using the same event/pass/resource model**
- [ ] **Step 6: Commit**

**Acceptance:** The desktop app can capture the synthetic D3D11 triangle through the native engine and show its event/Pass/resource JSON inside the same report system.

---

## Phase 4：Packaging and native engine distribution

### Task 11: Package the Windows application and native engine

**Files:**
- Create: `packaging/windows/perfcattle.spec`
- Create: `packaging/windows/build.ps1`
- Create: `packaging/windows/README.md`
- Modify: `setup.py`
- Modify: `.gitignore`
- Create: `tests/test_packaging_layout.py`

- [ ] **Step 1: Define the runtime layout**

  ```text
  PerfCattle/
    PerfCattle.exe
    _internal/
      perfcattle/
      native/gpu_engine/perfcattle_gpu.dll
      assets/adb/
      assets/unity/
      docs/
    reports/
  ```

- [ ] **Step 2: Build PyInstaller output with native DLL and required Qt plugins**
- [ ] **Step 3: Add first-run writable report/config directory selection**
- [ ] **Step 4: Add a package smoke test: launch app, probe D3D11, create a report directory**
- [ ] **Step 5: Build a signed/unsigned portable zip; document signing as a release prerequisite**
- [ ] **Step 6: Commit**

**Acceptance:** A clean Windows machine with no Python, Flask, browser, RenderDoc, Android SDK, or Java can launch the portable PerfCattle application; native D3D11 probe works.

---

## Phase 5：Android Vulkan and later APIs

### Task 12: Add Android Vulkan capture as the second native backend

**Files:**
- Create: `native/gpu_engine/vulkan/vk_layer.cpp`
- Create: `native/gpu_engine/vulkan/vk_capture_state.cpp`
- Create: `native/gpu_engine/android/android_deployer.cpp`
- Create: `native/gpu_engine/android/android_control.cpp`
- Create: `perfcattle/gpu/android_controller.py`
- Create: `tests/test_gpu_android_controller.py`
- Modify: `native/gpu_engine/CMakeLists.txt`
- Modify: `packaging/windows/build.ps1`

- [ ] **Step 1: Install Android NDK and build a minimal Vulkan layer**
- [ ] **Step 2: Define Android layer manifest and package ABI outputs**
- [ ] **Step 3: Implement adb deployment/cleanup and per-device session control**
- [ ] **Step 4: Hook swapchain/present, command buffer submit, draw/dispatch, render target transitions, and resource creation**
- [ ] **Step 5: Capture a controlled Vulkan test APK before attempting Unity**
- [ ] **Step 6: Add Unity Vulkan Development Build validation**
- [ ] **Step 7: Commit**

**Acceptance:** A debuggable Android Vulkan test app can capture one frame, transfer the native capture to Windows, and export the same schema as D3D11. Cleanup removes layer/debug properties even on failure.

### Task 13: Add GLES/EGL and D3D12 only after backend contracts stabilize

**Files:**
- Create: `native/gpu_engine/gles/egl_hook.cpp`
- Create: `native/gpu_engine/d3d12/d3d12_hook.cpp`
- Create: corresponding tests and controller adapters

- [ ] **Step 1: Reuse capture schema and control API without changing D3D11 consumers**
- [ ] **Step 2: Add GLES/EGL test app and Android device matrix**
- [ ] **Step 3: Add D3D12 test app and Windows adapter matrix**
- [ ] **Step 4: Document API-specific limitations**
- [ ] **Step 5: Commit each backend separately**

**Acceptance:** Each backend can be enabled/disabled independently and reports an explicit `unsupported` result instead of silently falling back or fabricating data.

---

## Non-goals for the first release

- Rewriting every Python collector and report algorithm in C++.
- Recreating a full RenderDoc UI in the first desktop milestone.
- Supporting D3D12, Vulkan, GLES, OpenGL, Metal, iOS, and D3D11 all at once.
- Shader source debugging, disassembly, Pixel History, and arbitrary texture editing in the first D3D11 slice.
- Maintaining the Flask UI after the desktop app reaches feature parity; Flask routes remain compatibility/test adapters during migration, then are removed in a separate cleanup release.

## Global verification gates

After every phase:

```powershell
python -m pytest -q
cmake --build native/build
ctest --test-dir native/build --output-on-failure
```

Before declaring the desktop migration complete:

- All existing Python tests pass.
- The synthetic D3D11 capture/replay test passes on a clean Windows user account.
- Android Vulkan capture passes on at least one ARM64 Development Build.
- Desktop pages cover live capture, reports, Unity detail, compare, settings, logs, export, and GPU frame capture.
- No user-facing flow starts Flask or requires a browser.
- The packaged app contains no external RenderDoc dependency and only the native engine built by the project.
- Unsupported GPU/API/platform cases display a concrete reason and leave no running target, pipe, adb forward, layer property, or temporary capture behind.
