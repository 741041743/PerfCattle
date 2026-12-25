# Android 严格综合抓帧设计

日期：2026-12-25

## 1. 目标与范围

PerfCattle 当前的 Unity FrameDebugger 与原生 Android GLES/Vulkan GPU 抓帧是两条独立链路：前者提供 Unity 渲染事件语义，后者提供底层图形 API 事件、资源与 GPU 计时。两者当前没有共同帧标识，分别触发时不能保证描述同一帧。

本设计新增 Android 专用的“严格综合抓帧”能力，同时保留两个独立入口。严格综合抓帧只有在能够建立同一帧证据链时才成功生成联合结果；无法证明同帧时直接失败，不生成疑似同帧的联合结果。

第一阶段边界：

- 仅支持 Android GLES/Vulkan。
- 严格模式仅支持单帧。
- 目标应用必须接入 PerfCattle Unity Helper，并支持 `pause`、`step 1`、`resume`。
- GPU layer 必须能够捕获恰好一个完整帧，并识别可靠帧结束事件（如 Present）。
- 普通 FrameDebugger 与普通 GPU 抓帧继续保留现有能力，包括各自的多帧模式。
- 不把 Unity `frame_hash` 和 GPU `frame.index` 直接视为同一 ID；联合关系由单步事务和完整性校验共同建立。

## 2. 用户操作

桌面保留三个入口：

- FrameDebugger
- GPU 抓帧
- 严格综合抓帧（需要 Helper）

严格综合模式采用“Arm 后单次触发当前帧”路径。应用在 GPU layer 下重启并进入目标场景后，用户点击一次“综合抓当前帧”。工具暂停应用，推进一次 `step 1`，在该单步窗口内完成 GPU capture 与 Unity FrameDebugger 采集，然后恢复应用。

严格模式不提供 2–10 帧选项。普通两个入口的帧数能力不改变。

## 3. 采集事务

新增 Android 专用严格综合抓帧协调器，负责状态机、底层调用顺序、证据收集、失败恢复和归档。UI 不直接编排 GPU 与 Unity 两套底层流程。

建议状态机：

```text
created
  → validating
  → gpu_armed
  → unity_paused
  → frame_step_started
  → frame_step_confirmed
  → gpu_captured
  → frame_debugger_captured
  → validating_exact_match
  → archived
```

任意状态可进入：

```text
failed
  → restore_helper
  → restore_gpu_device
  → preserve_diagnostics
```

采集顺序：

1. 验证 Helper 已接入并支持 `pause/step/resume`。
2. 验证 Android API 为 GLES 或 Vulkan，且 GPU layer 支持等待触发和单帧捕获。
3. 创建唯一 `capture_token` 与事务目录。
4. 启动 GPU layer 等待触发的单帧捕获，不立即触发。
5. 调用 Helper `pause`，确认应用进入暂停状态。
6. 准备 Unity PlayerConnection FrameDebugger 采集。
7. 调用 Helper `step 1`，必须收到明确的单步完成确认。
8. 在单步窗口内触发 GPU capture，并等待 sidecar 完成。
9. FrameDebugger 等待事件列表和全部事件详情，要求详情来自同一 `frame_hash`。
10. 校验 GPU 侧恰好一个完整帧、存在可靠帧结束事件、`complete=true` 且无截断或多帧污染。
11. 校验 Unity 侧 `details_complete=true`、事件详情的 `frame_hash` 一致且没有帧变化造成的旧详情混入。
12. 两侧通过后生成联合索引并归档。
13. 无论成功或失败，都尝试恢复 Helper 和 Android GPU 设备状态。

该方案不依赖按时间近似匹配；单步窗口用于缩小帧边界，GPU 完整单帧与 FrameDebugger 完整稳定帧共同构成严格证据。

## 4. 严格失败条件

以下任一条件直接失败，不生成可用的 `perfcattle-unified-frame`：

- Helper 不存在，或不支持 `pause/step/resume`。
- 严格模式请求帧数不是 1。
- GPU layer 不支持等待触发或单帧捕获。
- GPU 捕获到 0 帧或超过 1 帧。
- GPU 缺少可靠的帧结束事件。
- GPU sidecar `complete=false`、截断或校验失败。
- FrameDebugger 详情不完整。
- FrameDebugger 采集期间 `frame_hash` 变化，导致详情不能证明来自同一帧。
- `step 1` 未确认完成。
- 采集超时、取消、ADB 失败、应用退出、应用重启或 PlayerConnection 断开。
- 设备设置或 Helper 状态恢复失败；此时需要升级错误等级并提示手动恢复。

失败事务仍保留原始产物和诊断，但不进入综合帧结果列表。

## 5. 文件与数据模型

不改写现有 FrameDebugger 与 GPU 原始格式。在同一事务下保留双方原始文件，并新增联合索引：

```text
unity/
  unified_frame_<token>.frame-debugger.raw
  unified_frame_<token>.frame-debugger.json
  unified_frame_<token>.screenshot.png

gpu/
  unified_frame_<token>/
    capture.pccap
    capture.json
    replay.json
    thumbnail.png

unified/
  unified_frame_<token>.json
```

联合索引建议结构：

```json
{
  "format": "perfcattle-unified-frame",
  "schema_version": 1,
  "capture_token": "uuid",
  "platform": "android",
  "api": "gles",
  "device": "serial",
  "package": "com.example.game",
  "created_at": "...",
  "sync": {
    "mode": "strict_single_step",
    "status": "exact",
    "helper": {
      "available": true,
      "paused": true,
      "step_count": 1,
      "step_confirmed": true
    },
    "unity": {
      "frame_hash": 123456,
      "event_count": 218,
      "detail_count": 218,
      "details_complete": true
    },
    "gpu": {
      "frame_index": 7,
      "frame_count": 1,
      "complete": true,
      "end_event": "present"
    }
  },
  "unity": {
    "json": "unity/...",
    "raw": "unity/...",
    "screenshot": "unity/..."
  },
  "gpu": {
    "capture_json": "gpu/.../capture.json",
    "capture_binary": "gpu/.../capture.pccap",
    "replay": "gpu/.../replay.json",
    "thumbnail": "gpu/.../thumbnail.png"
  },
  "analysis": {
    "unity": "...",
    "gpu": "...",
    "correlation": "..."
  }
}
```

`analysis.correlation` 只能展示有明确证据的跨层关联。无法证明 Unity Draw/Pass 与 GPU API draw 一一对应时，只展示并列时间线，不制作虚假映射。

## 6. 报告展示

综合帧详情页以“同一帧”为主视图，包含：

1. **同帧校验卡片**：模式、单步次数、GPU 帧数、Unity `frame_hash`、GPU `frame.index`、帧结束事件和校验结果。
2. **Unity 渲染语义**：复用现有 FrameDebugger 详情，展示 Draw/Pass/Shader/Mesh/纹理/渲染状态、当前帧截图和事件缩略图。
3. **GPU API 时间线**：复用现有 GPU 详情，展示 GLES/Vulkan 的 Draw/Clear/Dispatch/Resolve/Present、资源、GPU timing 和 backbuffer。
4. **跨层关联**：只展示可证明的关联；否则显示并列时间线及证据不足说明。

失败事务不进入综合帧列表，只显示失败诊断并保留原始文件。

## 7. 模块边界

建议新增或扩展以下边界：

```text
perfcattle/unity/unified_capture.py
    严格综合抓帧状态机与证据校验

perfcattle/application/service.py
    unified_android_frame_capture() 对外服务入口

perfcattle/desktop/service.py
    桌面桥接

perfcattle/desktop/pages/live_page.py
    综合抓帧按钮、进度、错误和结果展示

perfcattle/unity/helper protocol
    pause / step 的可确认返回值

perfcattle/gpu/android_controller.py
    单帧触发约束与帧边界校验

perfcattle/report/unified_frames.py
    联合索引、归档、加载和导出
```

协调层应复用现有 Android GPU controller、Unity manager/PlayerConnection 和报告归档能力，不复制底层协议解析或设备恢复逻辑。

## 8. 错误恢复

- Helper `pause` 成功后，无论后续结果如何都必须尝试 `resume`。
- GPU layer 无论成功、超时、取消或异常，都必须恢复 Android 原始设置。
- 事务目录保留 `session.json`、GPU sidecar/binary、FrameDebugger raw/json、`failure.json`、恢复结果和错误阶段。
- 恢复动作必须幂等。
- 恢复失败需要在 UI 和报告中明确提示，不能静默吞掉。
- 不把失败事务归档为可用联合帧。

## 9. 测试计划

### 单元测试

- 无 Helper 或不支持 pause/step 时拒绝严格模式。
- 严格模式拒绝 `frames != 1`。
- GPU 0 帧、多帧、无 Present、`complete=false` 均失败。
- FrameDebugger 详情不完整或 `frame_hash` 变化均失败。
- 成功路径生成完整联合索引及正确相对路径。
- 任一步骤异常后 Helper 与 GPU 状态均恢复。
- 恢复失败被明确记录。

### 集成测试

- GLES 严格单帧成功。
- Vulkan 严格单帧成功。
- GLES/Vulkan 设备设置恢复。
- Android 应用重启、Helper 重连和 PlayerConnection 重连。
- 触发超时、ADB 中断、应用退出和取消。
- GPU layer 捕获多次 Present。
- FrameDebugger 在 step 后持续变化。
- 报告详情与 ZIP 导出包含联合索引和双方原始文件。

### 回归测试

- FrameDebugger 独立抓帧保持不变。
- GPU 独立抓帧保持不变。
- GPU 多帧抓取保持不变。
- FrameDebugger 1–10 帧抓取保持不变。
- 旧报告、旧 JSON/raw 和旧 GPU capture 仍可加载、归档和导出。
