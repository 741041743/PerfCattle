# Android 严格综合抓帧 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 Android GLES/Vulkan 上实现“严格综合抓帧”：在同一 Helper 单步事务中采集 Unity FrameDebugger 与 GPU API 抓帧，只有能证明同帧时才生成联合结果。

**Architecture:** 新增 `perfcattle/unity/unified_capture.py` 负责帧校验、联合索引构建与 `pause → step 1 → GPU trigger → FrameDebugger capture → validate → resume` 状态机；`perfcattle/report/unified_frames.py` 负责归档、列举与读取联合帧；`PerfCattleService` 复用现有 Android GPU controller 的 manual-trigger 编排并接入 Unity manager；桌面端新增“严格综合抓帧”入口与联合详情视图。无法证明同帧时保留诊断但不写联合索引。

**Tech Stack:** Python 3、pytest、Qt/PySide6、现有 PlayerConnection FrameDebugger 与 Android GPU layer 协议。

## Global Constraints

- 仅支持 Android GLES/Vulkan。
- 严格模式仅支持 `frames=1`。
- 目标应用必须接入 PerfCattle Unity Helper 且支持 `pause` / `step 1` / `resume`。
- GPU 侧必须恰好一个完整帧并包含一个 `present` 结束事件。
- Unity 侧必须 `details_complete=true` 且所有事件详情属于同一 `frame_hash`。
- 任意校验失败都不生成可用的 `perfcattle-unified-frame`，但必须保留诊断并恢复 Helper 与设备状态。
- 普通 FrameDebugger 与 GPU 抓帧行为保持不变。

---

### Task 1: 联合帧校验与索引文档

**Files:**
- Create: `perfcattle/unity/unified_capture.py`
- Test: `tests/test_unified_capture.py`

**Interfaces:**
- Produces:
  - `UNIFIED_FRAME_FORMAT = "perfcattle-unified-frame"`
  - `UNIFIED_FRAME_FORMAT_VERSION = 1`
  - `UnifiedCaptureError(message, *, code, stage, details=None)`
  - `validate_frame_debugger_document(document) -> dict`
  - `validate_gpu_capture_document(document) -> dict`
  - `build_unified_frame_document(...) -> dict`

- [ ] Step 1: 写失败测试，覆盖完整/不完整 FrameDebugger、0/多 present、非单帧 GPU、索引结构。
- [ ] Step 2: 运行 `pytest tests/test_unified_capture.py -q` 确认失败。
- [ ] Step 3: 实现校验与索引构建。
- [ ] Step 4: 运行测试确认通过。

### Task 2: 严格抓帧协调器

**Files:**
- Modify: `perfcattle/unity/unified_capture.py`
- Test: `tests/test_unified_capture.py`

**Interfaces:**
- Produces: `StrictUnifiedCapture(unity, gpu, token_factory=None)` with `run(timeout=30.0, on_stage=None) -> dict`
- `unity` adapter: `helper_available()`, `pause(timeout)`, `step(frames, timeout)`, `resume(timeout)`, `capture_frame_debugger(timeout) -> dict`
- `gpu` adapter: `trigger(timeout) -> dict`, `wait(timeout) -> dict`

- [ ] Step 1: 写失败测试：成功路径阶段顺序、无 Helper、step 失败、GPU 多帧、Unity 不完整、异常时 resume 被调用、恢复失败被记录。
- [ ] Step 2: 运行测试确认失败。
- [ ] Step 3: 实现状态机与恢复逻辑。
- [ ] Step 4: 运行测试确认通过。

### Task 3: Unity 管理器支持“外部控制暂停”

**Files:**
- Modify: `perfcattle/unity/manager.py`
- Test: `tests/test_unity_frame_debugger.py`

**Interfaces:**
- `UnityCapture.frame_debugger_capture(timeout=10, frames=1, manage_pause=True)` — `manage_pause=False` 时不再自行 pause/step/resume。
- `UnityCapture.strict_helper_available() -> dict` — 返回 `{available, reason}`。

- [ ] Step 1: 写失败测试：`manage_pause=False` 不调用 pause/step/resume；helper 不可用时返回原因。
- [ ] Step 2: 实现改动。
- [ ] Step 3: 运行 `pytest tests/test_unity_frame_debugger.py -q`。

### Task 4: 联合帧归档与读取

**Files:**
- Create: `perfcattle/report/unified_frames.py`
- Modify: `perfcattle/report/captures.py`
- Test: `tests/test_unified_frames_report.py`

**Interfaces:**
- `archive_unified_frame(scene_dir, *, token, unity_result, gpu_capture, sync, api, package, device, record) -> dict`
- `list_unified_report_captures(scene_dir) -> list[dict]`
- `load_unified_frame(scene_dir, name) -> dict`
- `write_failure_diagnostics(report_dir, token, failure) -> str`

- [ ] Step 1: 写失败测试：归档文件布局、相对路径、列表条目、缺失/损坏索引拒绝。
- [ ] Step 2: 实现归档与读取。
- [ ] Step 3: 运行测试确认通过。

### Task 5: 应用服务：Arm / Trigger / 归档

**Files:**
- Modify: `perfcattle/application/service.py`
- Test: `tests/test_unified_capture_service.py`

**Interfaces:**
- `PerfCattleService.unified_android_frame_capture(platform, device, package, api="auto", timeout=15.0, activity=None, options=None, cancel_event=None) -> dict`
- `PerfCattleService.unified_trigger_android_capture() -> dict`
- `PerfCattleService.list_unified_captures() -> list[dict]`
- `PerfCattleService.load_unified_capture(scene, name) -> dict`

- [ ] Step 1: 写失败测试：manual arm 等待 trigger、成功归档联合索引、严格失败不产生联合索引但写 failure.json、frame!=1 拒绝、恢复与 relaunch。
- [ ] Step 2: 实现服务编排。
- [ ] Step 3: 运行 `pytest tests/test_unified_capture_service.py -q`。

### Task 6: 报告导出包含联合帧

**Files:**
- Modify: `perfcattle/report/package_export.py`
- Test: `tests/test_unified_capture_export.py`

- [ ] Step 1: 写失败测试：ZIP 收集 `unified/**` 与 `unified_frame_*.screenshot.png`。
- [ ] Step 2: 实现收集与文件说明。
- [ ] Step 3: 运行测试。

### Task 7: 桌面入口与联合详情视图

**Files:**
- Modify: `perfcattle/desktop/service.py`
- Modify: `perfcattle/desktop/pages/live_page.py`
- Modify: `perfcattle/desktop/widgets/capture_detail.py`
- Modify: `perfcattle/desktop/i18n_texts.py`
- Test: `tests/test_unified_capture_desktop.py`

**Interfaces:**
- `DesktopService.unified_android_frame_capture(...)` / `unified_trigger_android_capture()`
- `CaptureDetail` 支持 `kind="unified"`，展示同帧校验卡片、Unity 渲染语义与 GPU API 时间线。

- [ ] Step 1: 写失败测试：服务桥接、详情推断/渲染、联合帧校验状态展示。
- [ ] Step 2: 实现 UI 与详情渲染。
- [ ] Step 3: 运行相关测试与 `pytest tests/test_desktop_parity.py -q`。

### Task 8: 全量回归

- [ ] 运行 `pytest -q`（或相关测试集合）并修复回归。
