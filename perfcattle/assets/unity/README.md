# PerfCattle Unity capture

> 完整技术文档（版本注册表、线协议、扩展新 Unity 版本/新功能的步骤）见仓库
> `docs/UNITY_CAPTURE.md`；从界面下载的 ZIP 中也附带了一份 `UNITY_CAPTURE.md`。

PerfCattle 可离线解析新格式快照；Protocol 模式会解析原始 profiler
流中的计数器，脚本模式则通过 `ProfilerRecorder` 上报同一组计数器。支持两种接入方式，
启动时按顺序自动尝试：

## 1. 协议模式（无需改 Unity 工程）

PerfCattle 直接以 Unity Editor 的身份连接 Player 的 PlayerConnection 端口，完成握手后：

* 发送 `kProfilerEnableCapture` 开启 profiler，接收原始 profiler 数据流
* 接收 `FABCED01` v16 协议流，由性能牛本机转换为 `.snap`。无需 Unity Editor 或 Helper。标签归属和调用栈取决于实际捕获的章节。

当前已在 **Unity 2022.3.62f2（PlayerConnection version 1048832，Android IL2CPP）** 上实测通过：
2 秒约 10 MB profiler 数据，协议快照约 160 MB / 3～4 秒（旧格式，仅作协议说明）。

### 前提

* **Development Build**，且 Player 开启了 PlayerConnection 监听（默认 55000 起）。
* MemoryProfiler 快照要求包里包含 `com.unity.memoryprofiler`（`Unity.MemoryProfiler.dll`）。
  没有该包时 profiler 流仍然可用，快照请求不会返回数据。
* 目前只支持 Unity 2022.3 的协议表。其他版本会被识别出来并拒绝，而不是盲目发送消息。

### 协议要点（用于后续版本适配）

```text
每帧 24 字节头：
  uint32 magic = 0x67a54e8f
  uint8[16] message GUID
  uint32 payload length
  uint8[payload]
```

Unity 的消息 GUID 由 32 位十六进制字符串经 `UnityGUID::Generate` 生成；它不是按文本顺序落盘，
而是每 8 个字符打包成一个 little-endian uint32（等价于每 4 字节组反序）。已用 PlayerInfo
握手帧验证过这一变换，见 `perfcattle/assets/unity_protocol.py` 里的 `guid_from_hex`。

```text
开启 profiler:  kProfilerEnableCapture + uint32 1   （uint32 0 关闭）
profiler 数据:  kProfilerDataMessage 的 payload 顺序拼接
内存快照:       kMessageSnapshotRequest + uint32 CaptureFlags
                回复 kMessageSnapshotDataBegin / Chunk / End
```

### 体积与开销

* profiler 流约 5～6 MB/s（每帧约 16 KB），几分钟就是几百 MB，注意磁盘空间。
* 快照体积随项目增长，这个测试工程约 160 MB。
* 开启 profiler 会给游戏带来额外开销，APM 指标会受到影响，分析时需要注意。

## 2. 脚本模式（兼容性最好）

在 Unity 工程里放两个脚本，由脚本在设备上写 profiler 二进制日志并接受命令：
这种方式不依赖协议表，适用于其他 Unity 版本。

| 文件 | 作用 |
| --- | --- |
| `PerfCattleCapture.cs` | 自动挂载、开启 profiler 二进制日志、监听本机命令端口 |
| `PerfCattleCaptureRunner.cs` | 把需要主线程执行的命令（Memory Profiler 快照）排队到 `Update()` |

拷到 Unity 工程的任意目录（例如 `Assets/PerfCattle/`）即可，**不需要挂到场景**：
`[RuntimeInitializeOnLoadMethod]` 会在播放器启动时自动运行，编辑器里不生效。

脚本模式下抓到的文件在 `persistentDataPath/perfcattle/`，PerfCattle 通过 `adb pull` 归档；
协议模式下 PerfCattle 直接写本地文件，不需要设备侧目录。

### 暂停 / 单步抓帧

Helper 额外提供三个本机命令（Unity 2019.3+，通过 PlayerLoop 过滤游戏逻辑更新、保留渲染）：

```text
pause        -> ok paused     暂停游戏逻辑 / 动画，保留渲染
resume       -> ok resumed    恢复原始 PlayerLoop
step [count] -> ok step       暂停时推进 count 帧渲染，然后再次暂停
```

工程里放入 Helper 后，PerfCattle 的 FrameDebugger 抓取会自动调用：

```text
pause → 抓第 1 帧 → step 1 → 抓第 2 帧 → ... → resume
```

这样即使画面正在滑动，也是逐帧推进渲染后再抓取详情；未安装 Helper 时仍走纯协议模式，滑动期间只能返回事件列表 + warning。

### 新格式 Memory Profiler 快照

要让 Memory Profiler 的 **Native Allocations / Memory Labels** 生效，可选择免脚本协议模式或 Helper：
Helper 会调用 Unity 2022.2+ 的
`Unity.Profiling.Memory.MemoryProfiler.TakeSnapshot(path, callback, CaptureFlags)`
生成新格式 `.snap`（文件头 `CD CD AB AE`），默认 flags 为 31：

```text
ManagedObjects(1) | NativeObjects(2) | NativeAllocations(4) |
NativeAllocationSites(8) | NativeStackTraces(16) = 31
```

如果只需要 Memory Labels、不在意 native callstack，可以只传 12
（`NativeAllocations | NativeAllocationSites`），快照体积会小很多。
`/apm/unity/snapshot?flags=12` 或 helper 命令 `snapshot <name> 12` 可覆盖默认值。
注意带 `NativeStackTraces` 的快照可能数 GB，确认设备存储空间。

前提：**Development Build**，工程包含 `com.unity.memoryprofiler`（1.1+），
且使用 Unity 2022.2 或更新版本。

### 游戏面板指标

实时页的 **Unity 游戏面板** 在两种模式下都能工作：

* **Protocol 模式**：PerfCattle 直接解析原始 profiler 流，支持 Unity 2022.2+。
* **脚本模式**：通过 `ProfilerRecorder` 提供计数器（`stats` 命令），
  适合更老的 Unity 版本或需要与游戏逻辑同源的数据。

指标包括：

* CPU 帧耗时（`CPU Main Thread Frame Time`）
* GPU 帧耗时（`GPU Frame Time`）
* Draw Calls / SetPass Calls / Batches / Triangles / Vertices
* GC Alloc/帧、Unity 已用内存

采集期间每秒写入 `report/unity_stats.log`，报告和分析页会显示 Unity 指标
以及「系统 CPU 与 Unity 指标」的统一时间轴对照图。脚本模式需要 Unity
2019.3+，缺失的计数器会自动跳过。

## 输出

```text
report/apm_<时间>/unity/
    profiler.raw              原始 profiler 数据（二进制日志流）
    memory_<时间>.snap        新格式 Memory Profiler 快照（Protocol v16 或 Helper）
    memory_<时间>.snap.json   PerfCattle 解析的快照 JSON（导出/解析接口生成）
    memory_<时间>.snapshot    协议原始流（历史/转换失败）
    meta.json                 设备、包名、Unity 版本、模式、快照格式、字节数
```

`.snap` 用 Unity Memory Profiler 1.1+ 打开，包含 Native Allocations / Memory Labels；
`.snap.json` 由 PerfCattle 自己解析（`perfcattle/unity/snapshot_parser.py`），
包含 Memory Label 汇总、分配区域/根引用、调用栈、原生对象类型与系统内存摘要，不需要 Unity。
`.snapshot` 是协议原始流，支持转换 v16。`.raw` 是 profiler 原始数据流/二进制日志，
用对应的 profiler 二进制日志解析工具打开；PerfCattle 不做调用树解析。
