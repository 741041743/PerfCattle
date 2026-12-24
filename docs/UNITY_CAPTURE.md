# Unity Profiler / MemoryProfiler 采集技术文档

本文档说明 PerfCattle 的 Unity 采集链路、当前兼容版本、协议格式、Deep Profiler 与
Profiler Modules 的实现方式、HTTP/UI 用法、真机实测结果，以及如何扩展新的
Unity 版本或新的 Profiler 功能。

> 结论先说：**原始 profiler / snapshot 文件仍按原样归档；PerfCattle 另外解析
> Protocol 流里的计数器和新格式 `.snap` 快照（Native Allocations / Memory Labels /
> 调用栈 / 根引用 / 系统内存摘要），均不依赖 Unity。**
> 采集到的原始文件也可以继续用 Unity Profiler / Memory Profiler 打开。
> 另外，两种模式都会额外提供一组实时计数器（CPU/GPU 帧耗时、Draw Calls、
> 三角面、顶点数等）：Helper 模式来自游戏内 `ProfilerRecorder`，Protocol
> 模式直接解析原始 profiler 流。

---

## 1. 功能概览

### 1.1 能力矩阵

| 功能 | Protocol 模式 | Helper 模式 | UI 入口 | HTTP 入口 |
| --- | --- | --- | --- | --- |
| Profiler 原始流 | 支持 | 支持 | Unity Profiler 开关 + **开始** | `/apm/unity/start` |
| MemoryProfiler 快照 | 支持（Unity 2022.3 v16，无脚本） | 支持（新格式 `.snap`） | Unity 菜单 → MemoryProfiler → 抓取 | `/apm/unity/snapshot`（可选 `flags`） |
| MemoryProfiler 快照解析 | 支持新格式 `.snap`（报告导出/HTTP） | 支持新格式 `.snap`（报告导出/HTTP） | 导出 ZIP 内置 `memory_*.snap.json` | `/apm/unity/snapshot/summary` |
| Deep Profiler | 支持 | 不支持 | Unity 菜单 → Profiler 模块 → Deep Profiler | `start` / `options` 的 `deep_profiling` |
| Profiler Modules 勾选 | 支持 | 不支持 | Unity 菜单 → Profiler 模块 | `start` / `options` 的 `areas` |
| 采集中热切换 | 支持 | 不支持 | 模块弹窗 → 应用 | `/apm/unity/options` |
| 随 APM 自动开始/停止 | 支持 | 支持 | 随 Unity Profiler 开关 + **开始** | — |
| 随报告归档 | 支持 | 支持 | 测试报告导出 ZIP / 分析页下载 | `/apm/export/report` / `/apm/unity/files` / `download` |
| 游戏面板实时指标 | 支持（2022.2+ 流解析） | 支持 | 实时页 → Unity 游戏面板 | `/apm/unity/stats` |

### 1.2 已验证环境

| 项目 | 值 |
| --- | --- |
| 设备 | Samsung Galaxy S24+（`R5CX21L23NE`），Android 15 |
| Unity | 2022.3.62f2，Android IL2CPP Player |
| 工程 | `com.QiHuan.FishingGame`（巅峰钓鱼_每日构建） |
| PlayerConnection Version | `1048832` |
| 验证内容 | 握手、Profiler 流、Deep Profiler 热切换、Module 子集、MemoryProfiler 快照 |
| 验证日期 | 2026-10-22 |

> 红米 SM8735 / MTK 设备也可用于普通 APM 采集；本文的 Unity 协议数据以
> S24+ 为准。

### 1.3 默认行为

- Profiler Modules：**14 个全部勾选**。
- Deep Profiler：**默认关闭**。
- 用户的选择会保存在浏览器 `localStorage`：
  - `perfcattle.unity.areas`：JSON 数组，例如 `["CPU","GPU"]`
  - `perfcattle.unity.deep`：`"1"` / `"0"`
- 选择只对下一次或当前采集生效，不影响已经采集到的原始数据。
- 勾选 Unity Profiler 后立即尝试连接；游戏稍后启动时后台轮询（约 2 秒起，
  失败后退避到 5 秒）自动补连，不会额外启动高频采集。
- **连接不等于录制**：连上后只刷新 Unity 游戏面板的实时数字，实时曲线、
  `report/unity_stats.log` 和 `unity/profiler.raw` 都要等点击 **开始** 后才
  开始写入，时间轴与系统指标从同一刻起算。

---

## 2. 快速使用

### 2.1 UI 使用步骤

1. 启动 PerfCattle：

   ```bash
   python -m perfcattle
   ```

   默认端口 `50003`，按启动日志打开：

   ```text
   http://<host>:50003/?platform=Android&lan=cn
   ```

2. 连接 Android 设备，选择 App 与进程。

3. 打开指标菜单，确认 **Unity Profiler** 开关已打开。

4. 点击 **Profiler 模块**：

   - 14 个 Module 默认全选；
   - 可以全选 / 全不选 / 单独勾选；
   - 需要方法级采样时打开 **Deep Profiler**；
   - 点击 **应用**。

5. 点击开始监控。Unity 连接成功后，点击 **开始** 才正式录制：
   Unity 曲线、`unity_stats.log` 与 `profiler.raw` 和 CPU/内存/FPS 等系统
   指标同时开始；开始前面板只显示实时数字。

6. 需要内存快照时，点击 **MemoryProfiler → 抓取**。Unity 2022.3 v16 的 Development Build 可直接走 Protocol，无需在工程添加脚本，也不需要安装 Editor。要同时抓帧，请使用 Protocol 模式。点击 **FrameDebugger** 时可选择抓取帧数（1–10），每帧会生成独立的 `.frame-debugger.raw/.json` 并在渲染抓帧报告中单独列出。

   **原生帧抓取增强（性能牛内部实现，无外部依赖）**：FrameDebugger 抓取完成后，PerfCattle 直接在本地解析事件详情并生成增强产物（写入 `frame_debugger_*.frame-debugger.json` 及同目录 PNG，旧文件在打开报告时自动补算分析）：

   - **帧截图与逐事件缩略图**：解析 FrameDebugger 详情里的 RGBA 渲染目标预览，纯标准库编码 PNG；保存当前帧截图 `frame_debugger_*.screenshot.png` 与逐事件缩略图 `frame_debugger_*.event_0001.png`，报告详情页直接展示并在离线 HTML 中内嵌；单帧/事件数量有上限，避免抓取文件膨胀。
   - **Pass 分组**：按渲染目标名称/尺寸/格式/load-store、深度纹理和后缓冲标志的变化划分连续渲染区间；清屏计入所在 Pass，SetRenderTarget 作为边界；Compute Dispatch 单独成组。
   - **资源汇总**：按 Shader、渲染目标、纹理绑定和网格聚合事件数、Draws、顶点/索引/实例数、Pass 列表、关键字、Shader 属性名（float/int/vector/matrix）、纹理属性与子网格信息；解析 Mesh 顶点位置并计算包围盒；只统计 FrameDebugger 实际上报的字段，不估算 GPU 字节数。
   - **逐事件标注**：为每个事件补充 `kind`（draw/clear/dispatch/target/...）、`pass`、`shader`、`shader_name`、`pass_name`、`render_target`、`mesh_name`、`texture_names`、预览文件与 draw 计数，保留完整原始 `detail`。
   - **报告与导出**：渲染抓帧详情新增帧截图、Pass 分组表（可点击筛选）、纹理绑定表、Pass 列、事件缩略图与 Mesh 包围盒；离线 HTML 导出保留截图/缩略图，JSON 与报告 ZIP 同时包含增强 JSON 和 PNG 资产。
   - 这些统计只代表 FrameDebugger 事件语义，不等同于 Vulkan/GLES API 调用流，也不提供 GPU 计时或 Shader 字节码反汇编；事件详情不完整时会明确标注 `details_complete=false` 与缺失事件数量。

   **测试报告** 分为性能录制、内存数据和渲染抓帧三个分页。每个快照或帧单独列出，无需先生成性能录制报告。可从实时页保持连接，在新标签打开报告进行抓取；详情支持导出独立 HTML、JSON 及原件。系统饼图优先使用采集前的 Android App Summary PSS，缺失时使用快照的驻留区域，不与 Unity 标签统计相加。帧报告按绘制事件的 Draws 汇总，清屏不算绘制；Pass 切换不是 SetPass，事件数也不是 GPU 耗时。

   **FrameDebugger 抓取耗时与帧稳定性**：Unity Player 的 FrameDebugger 只在连续两帧的事件哈希一致时，才发送当前选中事件的详情；每条详情还携带整屏 RGBA 预览（2340×1080 约 10 MB/事件），因此完整抓取 200+ 事件通常需要 1–3 分钟。Unity Editor 原版窗口只拉取事件列表和当前选中事件的详情，所以看起来很快。抓取多帧时如果工程已放入 PerfCattle Helper，PerfCattle 会先 `pause` 游戏、每两帧之间 `step 1` 推进一帧、结束后 `resume`，所以滑动过程中的连续帧也能稳定拿到完整详情。未安装 Helper 时，Player 在镜头或场景持续变化期间不会发送任何详情：PerfCattle 会等待最多约 3 秒让画面稳定，超过等待时间仍持续变化时，返回最新事件列表并附带 `warning` / `details_complete=false`（不报错）。

7. 停止监控并生成报告。分析页可以单独下载：

   - `unity/profiler.raw`
   - `unity/memory_*.snap`（新格式）/ `unity/memory_*.snapshot`（协议原始流）
   - `unity/meta.json`

   在测试报告页点击 **导出** 时，如果该报告包含 Unity 采集，会生成一个 ZIP，
   把上面的原始文件、性能数据 Excel 和离线 JSON 一起打包，不需要再逐个下载：

   ```text
   report/apm_<时间>/apm_<时间>_export.zip
       apm_<时间>_export/            包内根目录，解压后自带一层文件夹
           apm_<时间>.xls            性能数据
           result.json               报告元信息
           manifest.json             包内清单：路径（相对 ZIP 根）、大小
           unity/profiler.raw        Unity Profiler 原始二进制流
           unity/profiler.json       Unity Profiler 离线 JSON（不依赖 Unity）
           unity/memory_*.snap       新格式 Memory Profiler 快照（含 Native Allocations）
           unity/memory_*.snapshot   PlayerConnection 原始流
           unity/meta.json           Unity 采集元信息
           EXPORT_README.txt         包内文件说明
   ```

   `manifest.json` 以 `root` 记录根目录，`files[].path` 是相对 ZIP 根的完整
   路径，因此导出包可以独立于 PerfCattle 复核报告曲线与聚合结果。Unity
   `meta.json` 额外记录 `raw_complete`（原始流是否完整结束）与
   `stream_error`（断流原因）。

   对比分析页的 **导出对比报告** 会生成一个包含对比汇总和各报告原始文件的
   ZIP（位置在当前工作目录的 `report/` 下），同样自带与 ZIP 同名的根目录：

   ```text
   report/compare_<app>_<时间>.zip
       compare_<app>_<时间>/                     包内根目录
           compare.xls                           对比汇总（指标为行，报告为列）
           compare.json                          对比汇总的机器可读版本
           scenes/<scene>/<scene>.xls            该报告的性能数据
           scenes/<scene>/result.json            该报告的元信息
           scenes/<scene>/manifest.json          该报告的包内清单
           scenes/<scene>/unity/...              该报告的 Unity 原始文件与离线 JSON
           README.txt                            包内文件说明
   ```

   每份报告的内容与单报告导出完全一致，因此对比包可以脱离 PerfCattle
   离线查看或二次分析。

### 2.1.1 采样状态与数据完整性

- 每个采样值带显式状态：`ok` / `cached` / `unsupported` /
  `permission_denied` / `timeout` / `disconnected` / `invalid` /
  `truncated` / `missing`。采集失败不会再被伪装成 0 或旧缓存值。
- 数值 0 是合法值；只有 `status` 非 `ok/cached` 时才表示缺失或失败。
- Unity Protocol 流在 socket 中途断开或 payload 截断时，`meta.json` 会标记
  `raw_complete=false` 并写入 `stream_error`；报告与导出包据此提示数据不完整，
  不会把截断文件当作完整采集。

### 2.2 采集中修改 Module / Deep Profiler

- 采集已经开始时，打开 **Profiler 模块**，修改后点击 **应用**：
  - Module 选择立即发送给 Player；
  - Deep Profiler 立即切换，但只影响后续帧。
- 未开始采集时点击 **应用**：只保存设置，下一次开始时生效。
- Helper 模式会提示 `ignored_options`，表示 Deep Profiler / Module 选择未生效。

### 2.3 API 快速示例

```bash
# 开始：只采集 CPU + GPU，并开启 Deep Profiler
curl "http://127.0.0.1:50003/apm/unity/start?platform=Android&device=<device>&pkgname=com.example.game&deep_profiling=1&areas=CPU,GPU"

# 采集中切换：全部 14 个 Module，关闭 Deep Profiler
curl "http://127.0.0.1:50003/apm/unity/options?areas=%5B%22CPU%22%2C%22GPU%22%2C%22Rendering%22%2C%22Memory%22%2C%22Audio%22%2C%22Video%22%2C%22Physics%22%2C%22Physics2D%22%2C%22NetworkMessages%22%2C%22NetworkOperations%22%2C%22UI%22%2C%22UIDetails%22%2C%22GlobalIllumination%22%2C%22VirtualTexturing%22%5D&deep_profiling=0"

# 抓取快照
curl "http://127.0.0.1:50003/apm/unity/snapshot"

# 查看状态
curl "http://127.0.0.1:50003/apm/unity/status"

# 停止
curl "http://127.0.0.1:50003/apm/unity/stop"
```

### 2.4 Unity 游戏面板

Unity Profiler 开关打开后，实时页顶部会出现 **Unity 游戏面板**。
连接成功后面板立即显示实时数字；曲线和报告数据要等点击 **开始** 后才记录。
两种模式都能提供数据：

- **Helper 模式**：游戏内脚本用 `ProfilerRecorder` 采样，每 0.5 秒更新。
- **Protocol 模式**：`perfcattle/unity/raw_reader.py` 直接解析原始 profiler 流
  （`PD3U` block），支持 Unity 2022.2+，当前在 2022.3.62f2 上验证。

| 面板字段 | Unity 计数器 | 上报线程 | 单位 |
| --- | --- | --- | --- |
| CPU 帧耗时 | `CPU Main Thread Frame Time` | Main Thread | ms |
| GPU 帧耗时 | `GPU Frame Time` | Main Thread | ms |
| 渲染线程耗时 | `CPU Render Thread Frame Time` | Main Thread | ms |
| Draw Calls | `Draw Calls Count` | Render Thread | 次 |
| SetPass Calls | `SetPass Calls Count` | Render Thread | 次 |
| Batches | `Batches Count` | Render Thread | 次 |
| 静态合批 | `Static Batches Count` | Render Thread | 次 |
| 动态合批 | `Dynamic Batches Count` | Render Thread | 次 |
| 实例化合批 | `Instanced Batches Count` | Render Thread | 次 |
| 静态合批 Draw Calls | `Static Batched Draw Calls Count` | Render Thread | 次 |
| 动态合批 Draw Calls | `Dynamic Batched Draw Calls Count` | Render Thread | 次 |
| 实例化合批 Draw Calls | `Instanced Batched Draw Calls Count` | Render Thread | 次 |
| 三角面 | `Triangles Count` | Render Thread | 个（界面/报告展示为 k） |
| 顶点数 | `Vertices Count` | Render Thread | 个（界面/报告展示为 k） |
| GC Alloc/帧 | `GC Allocated In Frame` | Main Thread | KB |
| Unity 已用内存 | `Total Used Memory` | Main Thread | MB |
| Render Textures | `Render Textures Count` / `Render Textures Bytes` | Render Thread | 个 / MB |
| Render Textures 切换 | `Render Textures Changes Count` | Render Thread | 次 |
| Used Buffers | `Used Buffers Count` / `Used Buffers Bytes` | Render Thread | 个 / MB |
| 顶点缓冲上传/帧 | `Vertex Buffer Upload In Frame Count` / `... Bytes` | Render Thread | 次 / KB |
| 索引缓冲上传/帧 | `Index Buffer Upload In Frame Count` / `... Bytes` | Render Thread | 次 / KB |

同时会用折线图展示 CPU/GPU 帧耗时、Draw Calls、三角面和顶点数的变化。
`/apm/unity/stats` 还会返回 `cpu_total_ms`、`shadow_casters`、
`gc_used_memory_mb` 等字段。报告里的图表拆成四张：**帧耗时（CPU/GPU）**、**Draw Calls**、
**几何（三角面 / 顶点）** 和 **渲染资源与上传**，各自使用独立坐标轴。三角面和顶点在实时面板、
分析页、对比页和导出报告中统一按 **k（千）** 展示，保留 1 位小数；
原始日志与 `/apm/unity/stats` 仍返回完整计数。

报告与分析页的 **Memory Usage (MB)** 曲线会叠加 Unity 侧内存：

| 曲线 | 来源 | 说明 |
| --- | --- | --- |
| Unity Heap | `used_memory_mb`（`Total Used Memory`） | Unity 统计的总已用内存 |
| Native | `native_memory_mb`（派生） | Total Used Memory − GC Used Memory |
| Mono | `gc_used_memory_mb`（`GC Used Memory`） | 托管堆（Mono / IL2CPP GC）已用量 |

`native_memory_mb` 不是新增的采集项：它由同一条 `unity_stats.log` 样本里的
`used_memory_mb` 和 `gc_used_memory_mb` 逐点相减得到，两个计数器都在时才出一个
点，因此旧报告重新导出也能直接看到这三条曲线；没有 Unity 采集或字段缺失时曲线
不显示，不会画成 0。

渲染资源类计数器同样以“数量 / 内存”成对采集并写入 `unity_stats.log`：
`render_textures` + `render_textures_mb`、`render_textures_changes`、
`used_buffers` + `used_buffers_mb`、`vertex_upload` + `vertex_upload_kb`、
`index_upload` + `index_upload_kb`。实时面板按 Unity Profiler 的格式显示为
`55 / 48.1 MB`；分析页与报告页新增“渲染资源与上传”卡片（内存 MB 与上传
KB 双坐标轴）；对比页新增对应汇总行和 Render Textures / Used Buffers /
VB 上传 / IB 上传四张对比曲线；对比导出的 `compare.xls/json` 同时保留
数量与内存值。

**对比报告的字段覆盖**

对比页与对比导出现在覆盖 `unity_stats.log`、`gpu_stats.log` 里的全部已采集
计数器，不再只挑其中一部分：

- Unity：CPU/GPU/渲染线程/总耗时、Draw Calls、SetPass Calls、Batches、
  Static/Dynamic/Instanced Batches、三种合批 Draw Calls、Shadow Casters、
  三角面/顶点、GC Alloc、Unity/GC/Native 内存，以及渲染资源与上传类计数器。
  其中 **Mono 内存** 就是 Unity 的 `GC Used Memory`（`gc_used_memory_mb`，
  托管堆已用量），对比页/导出中显示为 “Mono / GC 已用内存”；Native 则是
  `Total Used Memory − GC Used Memory` 的派生值。
- GPU：占用率之外，补充温度、频率、总线、应用/总显存、读/写带宽（MB/帧）。
- 对比页的补充指标按“Unity 帧耗时 / Unity 批处理 / Unity 内存 / GC /
  GPU 扩展”分组给出摘要行和曲线；`compare.xls` 的 `Unity`、`GPU Stats`
  两张表与页面同源。
- 指标目录集中在 `perfcattle/report/metric_catalog.py`。采集端新增计数器时
  只在该文件登记一次，对比页和对比导出自动生效；没采集到的指标不会生成
  0 值行。
- 对比页的「导出 HTML」生成自包含的 `compare_<app>_<time>.html`：摘要表与
  所有曲线数据在导出时内嵌，离线用浏览器打开即可查看，字段与对比页相同；
  曲线按“系统指标 / Unity 帧耗时 / Unity 批处理 / Unity 几何 / Unity 内存 /
  GC / Unity 渲染资源 / GPU 扩展”分组，空数据的分组不会出现。

**分析页与导出 HTML**

单报告分析页和导出的 `report.html` 也补齐了同样的字段，不再只有 CPU/GPU
帧耗时和 Draw Calls：

- 顶部 KPI 卡片：Unity 总帧耗时、渲染线程、SetPass Calls、Batches、
  GC Alloc/帧、Unity 已用内存、Mono/GC 内存、Native 内存。
- Unity 引擎卡片：汇总行补充渲染线程、CPU 总耗时、Batches、Shadow Casters、
  GC Alloc 与三项内存；帧耗时曲线增加渲染线程 / CPU 总耗时（ms 轴）和
  GC Alloc（KB 轴），Draw Calls 曲线增加 Shadow Casters。
- 导出的 HTML 使用与在线分析页相同的字段和曲线；没有采集到的指标卡片和
  曲线都不会出现。

**时间对齐与报告**

- 开始监控后每秒把最新计数器写入 `report/unity_stats.log`，时间戳使用本机
  `HH:MM:SS.mmm`，与 `cpu_app.log`、`mem_total.log` 等系统指标一致。
- 日志以开始监控时写入的 `report/apm_session.json` 为共同原点：系统图表和
  Unity 图表都以该时刻为 `x=0`，不是各自第一条样本，所以同一秒的数据落在
  同一刻度上。
- 连接阶段（尚未点开始）只轮询 `/apm/unity/stats` 刷新面板，不写日志、
  不画曲线；连接期间产生的原始 profiler 数据也不会进入报告。
- 报告和分析页新增 Unity 指标卡片，以及「系统 CPU 与 Unity 指标对照」卡片；
  后者把 CPU 应用/整机占用率与 Draw Calls / 三角面放在同一个时间轴，方便
  定位「CPU 90% 时对应多少 DC/三角面」。
- 报告不再只按秒采样：归档的 `unity/profiler.raw` 里每个计数器本来就是逐帧的
  （1 帧 1 个样本），报告优先用它出图并做峰值统计，详见 2.5。

注意事项：

- Helper 模式需要 Unity **2019.3+**；Protocol 模式解析需要 **2022.2+**。
- 不同 Unity 版本、不同构建配置下可用的计数器不同；缺失字段会在面板提示中列出。
- Protocol 解析遇到未知消息或跨 block 的半条样本时会跳过当前 block，
  不影响后续数据；解析统计在 `/apm/unity/stats` 的 `stats` 字段中。
- 原始 profiler 数据仍按原有方式归档在 `unity/profiler.raw`。

### 2.5 报告中的逐帧计数器与峰值统计

`unity_stats.log` 每秒只记录“当时最新的一帧”，短时尖峰很容易被整段错过。
归档的 `unity/profiler.raw` 里每个计数器都是逐帧的，报告因此优先解析它：

- 首次打开报告时在后台把整条 raw 流扫一遍（约 100 MB/s，324 MB 约 3 秒），
  结果缓存到 `unity/frame_counters.json`（约 300–400 KB）。缓存按 raw 的
  `size` + `mtime` 校验，重新采集才会失效，不会每次打开都重新解析。
- 缓存缺失时页面照常打开，先用 1 秒日志兜底，并在生成完成后自动补一次。
  导出（Excel / ZIP）会等待最多 30 秒，保证导出与分析页口径一致。
- 缓存生成失败或采集中断都不影响报告：解析只读 raw，缓存原子写入
  （`.tmp` + `os.replace`），截断的数据会在页面上标注“采集不完整”。
- 图表默认画出**全部帧**（x 轴保留毫秒精度，同一时刻的多帧不会重叠），
  这样峰谷不会被抹平，点击曲线也能精确选中某一帧去对照热点函数。只有超过
  2 万帧的超长采集才按桶降采样，并保留每桶的最慢/最快帧。
- 平均值改为逐帧加权，并新增 `peaks`：`max` / `p50` / `p95` / `p99`、
  `low1_ms` / `low1_fps`（1% low）、`low01_*`（0.1% low），以及
  `hitch`（单帧耗时超过两倍中位数的帧数、占比和前 10 个最差帧）。
- 时间轴仍以 `apm_session.json` 为共同原点：先用 `unity_stats.log` 的
  `(frame, 时间)` 中位数偏移对齐 raw 的帧时间，再换算成相对秒数。

### 2.6 报告中的 Unity 热点函数

分析页的 **Unity 热点函数** 卡片直接读取报告归档的
`unity/profiler.raw`，不需要游戏内脚本，也不需要 Protocol 连接：

- **Timeline**：横轴是帧内时间，纵轴按线程分行（Main Thread、Render
  Thread、Job/Worker、Audio、Socket 等）。每个 marker 是一个色块，
  宽度为耗时；悬停显示名称、耗时和 GC。
- **Hierarchy**：按完整调用路径合并相同调用，显示
  Total / Self / Calls / GC Alloc，支持按 Total、Self、Calls、GC 排序和
  逐层展开。
- **Raw Hierarchy**：不合并调用路径，每个实际调用单独一行，Calls 通常为 1，
  用于查看某次具体调用或重复调用的分布。
- 可以输入帧号、上一帧/下一帧，以及选择具体线程。
- **点击上方 Unity 引擎指标曲线的任意位置**，会按该时间点找到最近帧号，
  在曲线上画出 “Frame N” 标注，并让下方热点卡片加载该帧；分析页 URL 也支持
  `&frame=N` 直接打开指定帧。

帧的划分使用主线程 `kFrame` 标记：**标记 N 表示第 N 帧结束**，因此第 N 帧
对应 `[标记 N-1, 标记 N]` 区间。Render Thread 的数据通常在这个区间的
前半段，和主线程数据一起展示。

实现与性能：

- 第一次打开需要扫描整个 raw 文件建立帧索引和 marker/线程表
  （137 MB 约 4 秒，1.1 GB 约半分钟），之后索引和单帧结果缓存在进程内。
- 单帧解析按上一帧标记开始，只重建目标帧附近的采样，通常很快。
- 原始流里跨 block 的 metadata blob 或未知消息会被跳过，可能丢掉少量
  采样；Timeline 和 Hierarchy 仍能反映主要热点。
- 热点数据来自 marker 采样，不解析 Deep Profiler 的 Callstack；需要调用栈
  时仍需在 Unity Profiler 中打开原始文件。

---

## 3. 当前兼容版本与采集后端

### 3.1 版本判断

版本判断依据是 Player 握手里的 `[Version]`（PlayerConnection 协议版本号），
不是 `Application.unityVersion` 字符串。

| PlayerConnection Version | Unity 版本 | 采集方式 | 真机验证 |
| --- | --- | --- | --- |
| `1048832` | Unity 2022.3 | 协议模式（无需改游戏）+ 可选脚本模式 | 是，2022.3.62f2 / Android IL2CPP |

版本注册表在 [`perfcattle/unity/profiles.py`](../perfcattle/unity/profiles.py)：

```python
PROFILES = {
    1048832: UNITY_2022_3,
}
```

界面上的“支持版本”提示来自 `GET /apm/unity/versions`，请以该接口返回为准。
未在注册表中的版本会被明确拒绝（`UnsupportedUnityVersion`），不会盲目发送消息。

### 3.2 两种采集后端

| 后端 | 前提 | 适用场景 | Deep / Modules |
| --- | --- | --- | --- |
| `protocol` | Development Build，Player 监听 55000+ | 不想改游戏；已适配的 Unity 版本 | 支持 |
| `helper` | 工程内放入 `perfcattle/assets/unity/PerfCattleCapture.cs` | 其他 Unity 版本；最稳定的落盘方式 | 不支持 |

管理器按 **protocol → helper** 顺序尝试：2022.3 等已适配版本优先走协议（完整支持 FrameDebugger / Deep / Modules）；协议不可用时回退到 Helper。安装 Helper 后，协议模式也会通过 Helper 控制通道调用 `pause` / `resume` / `step`，用于静止帧抓取和滑动过程逐帧抓取；二者都不可用时只提示，不中断 APM 采集。

Helper 额外命令（`PerfCattleCapture.cs`）：

```text
pause        -> ok paused     暂停游戏逻辑/动画更新，保留渲染循环
resume       -> ok resumed    恢复原始 PlayerLoop
step [count] -> ok step       暂停状态下推进 count 帧渲染后再次暂停
```

抓 FrameDebugger 时：点击抓取会先 `pause`，抓完自动 `resume`；抓取多帧时每两帧之间 `step 1`，从而得到滑动过程中的连续渲染帧，并避免播放器只在相邻两帧事件哈希一致时才发送详情的限制。

Helper 模式没有 PlayerConnection 通道，因此无法发送 `set_deep_profiler` /
`set_enabled_categories`；接口会在 `ignored_options` 中列出被忽略的选项。

---

## 4. 代码分层

```text
perfcattle/unity/
    __init__.py       导出注册表
    profiles.py       ★ 版本 / 消息 GUID / 能力位 / ProfilerArea 注册中心
    protocol.py       ★ 线协议：帧编解码、PlayerConnection 会话、控制消息
    backends.py       ★ HelperBackend / ProtocolBackend
    frame_analysis.py ★ 原生帧分析：Pass 分组、Shader/渲染目标/纹理/网格聚合
    manager.py        ★ 会话管理、选项、暂存目录、meta.json、报告归档
perfcattle/view/unity_api.py       HTTP 接口
perfcattle/templates/index.html    实时页：开关、模块勾选、Deep Profiler、快照按钮
perfcattle/templates/analysis.html 分析页：原始文件下载
perfcattle/assets/unity/           C# helper 与使用说明
docs/UNITY_CAPTURE.md           本文档
```

依赖方向是单向的：

```text
manager → backends → protocol → profiles
   │                    │
   └── 报告归档          └── 只依赖版本能力，不依赖具体 Unity 版本
```

### 4.1 关键函数

| 层 | 函数 | 作用 |
| --- | --- | --- |
| `profiles.py` | `PROFILER_AREAS` | Area → Category 映射表 |
| `profiles.py` | `UnityProfile.normalize_areas()` | 校验 / 去重 Module 名称 |
| `profiles.py` | `UnityProfile.categories_for_areas()` | 把 Area 转成待发送的 Category |
| `protocol.py` | `set_deep_profiling()` | 发送 Deep Profiler 开关 |
| `protocol.py` | `set_enabled_categories()` | 整体替换 Category 集合 |
| `protocol.py` | `set_areas()` | Area → Category 后发送 |
| `protocol.py` | `start_profiler()` | 开流、启动 reader、第一帧后重发 Category |
| `backends.py` | `ProtocolBackend.set_options()` | 采集中热更新 |
| `manager.py` | `UnityCapture.start()` | 统一入口，protocol → helper |
| `manager.py` | `UnityCapture.apply_options()` | 采集中修改选项 |
| `view/unity_api.py` | `/apm/unity/start` / `options` | HTTP 参数解析 |

### 4.2 扩展原则

- **新增 Unity 版本**：只改 `profiles.py`。
- **新增传输方式**：在 `backends.py` 增加一个后端，实现
  `start / snapshot / stop / close / status / set_options`。
- **新增 Profiler 功能**：在 `profiles.py` 增加能力位和消息 ID，在
  `protocol.py` 增加发送方法，再逐层透出。

---

## 5. 线协议

### 5.1 帧格式

```text
uint32 magic = 0x67a54e8f
uint8[16] message GUID
uint32 payload length
uint8[payload]
```

### 5.2 消息 GUID 编码

Unity 内部的 32 位十六进制字符串不是按文本顺序落盘的：

```text
"2257466d0e0e47da89826cf04e68135c"
  ↓ 每 8 个字符打包成一个 little-endian uint32（等价于每 4 字节组反序）
22 75 64 d6 e0 e0 74 ad 98 28 c6 0f e4 86 31 c5
```

实现见 `perfcattle/unity/protocol.py::guid_from_hex`。该变换已用 Player 主动发送的
PlayerInfo 帧验证：

```text
"94d3ae57ca4b4ed98408b827f180853d"
  → 49 3d ea 75 ac b4 e4 9d 48 80 8b 72 1f 08 58 d3
  → 与真机握手帧完全一致
```

### 5.3 握手

连接 PlayerConnection 后，Player 会主动发送：

1. PlayerInfo（31 字节）
2. TargetInfo（ASCII，包含 `[IP] [Port] [Version] [Id] [PackageName] [ProjectName]`）

采集端解析 `[Version]`，到 `PROFILES` 中查表，决定后续使用哪套消息 GUID。

### 5.4 控制消息总览

| 消息 | payload | 作用 | 状态 |
| --- | --- | --- | --- |
| `enable_capture` | `uint32` 0/1 | 开 / 关 Profiler 流 | 已实现 |
| `set_deep_profiler` | `uint32` 0/1 | Deep Profiler 开关 | 已实现 |
| `set_enabled_categories` | NUL 分隔的 Category 名 | 整体替换启用的 Category | 已实现 |
| `set_memory_record_mode` | `uint32` | Memory 记录模式 | 已登记，待接线 |
| `set_marker_filtering` | 待确认 | Marker 过滤 | 已登记，待接线 |
| `set_audio_capture_flags` | `uint32` | Audio 采集标志 | 已登记，待接线 |
| `functions_data` | 待确认 | Functions 数据 | 已登记，待接线 |
| `object_memory_profile_snapshot` / `data` | 待确认 | Object memory profile | 已登记，待接线 |
| `query_instrumentable_functions` / `function_callees` | 待确认 | 可插桩函数查询 | 已登记，待接线 |

### 5.5 Profiler 流

```text
enable_capture + uint32 1     开启
enable_capture + uint32 0     关闭
profiler.data                 后续数据帧
```

`profiler.data` 的 payload 按顺序拼接即为 `profiler.raw`。第一条 payload 以
`PD3U` 开头（流头），后续数据块以 `ad7e0cb1` 开头。

采集顺序（Protocol 模式）：

```text
attach
  → set_deep_profiler(0/1)
  → set_enabled_categories(...)        # 先发一次，best effort
  → enable_capture(1)
  → 收到第一帧 profiler.data
  → set_enabled_categories(...)        # 再发一次，确保 Category 已注册
  → profiler.data ...（持续）
  → enable_capture(0)
  → close
```

### 5.6 Deep Profiler

**payload**

```text
uint32 enabled    # 0 = 关闭，非 0 = 开启
```

Player 的消息处理函数只读取第一个 `uint32`，非 0 即开启。

**要求**

- Player Settings → **Deep Profiling Support** 必须在构建时开启；
- 未开启的 Player 会忽略该消息，通常只在 logcat 里能看到提示；
- 开启后 profiler 流会包含每个方法调用的采样，`profiler.raw` 体积显著增大。

**发送时机**

- 建议在 `enable_capture` 之前发送；PerfCattle 的 `start` 就是这个顺序。
- 采集中也可以切换（`/apm/unity/options?deep_profiling=1`），但只影响后续帧。
- 实测切换后数据量会立即大幅上升，说明 Player 接受了该消息。

### 5.7 Profiler Modules（ProfilerArea）

#### 5.7.1 为什么需要映射

Unity 编辑器里的 Profiler Modules 勾选项对应 `ProfilerArea` 枚举。Player 侧没有
`ProfilerArea` 这个概念，只有 `ProfilerCategory`，所以 PerfCattle 在发送前先做
Area → Category 映射。映射参考 `LegacyProfilerAreaUtility` /
`ProfilerCategoryActivator`，并以 Player profiler 流里实际注册的 Category
名称为准（例如 `Virtual Texturing` 带空格）。

| ProfilerArea | 界面名称 | 发送的 Category |
| --- | --- | --- |
| `CPU` | CPU Usage | `Scripts` |
| `GPU` | GPU Usage | `GPU` |
| `Rendering` | Rendering | `Render` |
| `Memory` | Memory | `Memory` |
| `Audio` | Audio | `Audio` |
| `Video` | Video | `Video` |
| `Physics` | Physics | `Physics` |
| `Physics2D` | Physics 2D | `Physics2D` |
| `NetworkMessages` | Network Messages | `Network` |
| `NetworkOperations` | Network Operations | `Network Operations` |
| `UI` | UI | `Gui` |
| `UIDetails` | UI Details | `Gui` |
| `GlobalIllumination` | Global Illumination | `Lighting` |
| `VirtualTexturing` | Virtual Texturing | `Virtual Texturing` |

#### 5.7.2 payload 格式

`set_enabled_categories` 的 payload 不是位图，而是 **NUL 分隔的
`ProfilerCategory.Name` 字符串列表**（带结尾 NUL）：

```text
"Scripts\0GPU\0Render\0"
```

Player 侧的处理流程：

```text
读取 payload
  → 按 \0 切出每个 Category 名称
  → 放入 hash_set
  → 遍历 Player 已注册的所有 Category
  → 命中 hash_set 的 Category：profiler_set_category_enable(id, true)
  → 未命中的 Category：profiler_set_category_enable(id, false)
```

因此它是**整体替换**语义：

- 调用方必须一次发送完整的目标集合；
- 空 payload 表示关闭全部 Category；
- 多个 Area 共享同一个 Category 时，协议层会去重；
- 名称必须与 Player 实际注册的名称完全一致，否则不会命中。

#### 5.7.3 2022.3 Player 实际 Category 表

从真机 profiler 流头解析出的 Category 名称（顺序即流中的注册顺序）：

```text
Render
Scripts
Managed Jobs
Burst Jobs
Gui
Physics
Animation
Ai
Audio
Audio Job
Audio Update Job
Video
Particles
Lighting
Network
Loading
Other
GC
VSync
Overhead
PlayerLoop
Director
Vr
Memory
Internal
FileIO
UI Layout
UI Render
VFX
Build Interface
Input
Virtual Texturing
GPU
Physics2D
Network Operations
UI Details
Debug
```

几个容易写错的名字：

| 常见写法 | 2022.3 Player 实际名称 |
| --- | --- |
| `VirtualTexturing` | `Virtual Texturing`（带空格） |
| `NetworkOperations` | `Network Operations`（带空格） |
| `UIDetails` | Category 使用 `Gui`；`UI Details` 是另一个独立 Category |
| `Physics2D` | `Physics2D` |

#### 5.7.4 发送时机与重发

Player 在 attach 时 Category 注册表可能还是空的；第一帧 profiler 数据到达后，
内置 Category 才会注册完成。因此 PerfCattle：

1. `enable_capture` 之前先发一次（best effort）；
2. 收到第一帧 `profiler.data` 后自动重发一次；
3. 采集过程中用户修改勾选时立即重发。

对应实现：`UnityProtocolSession._apply_areas_when_ready()`。

#### 5.7.5 效果范围与注意点

- Category 状态与 Unity 编辑器的 `ProfilerDriver.SetCategoryEnabled` 语义一致，
  影响 Player 侧 Category / Counter 的采集状态。
- 主 profiler 流里已经产生的 marker 是否被完全过滤取决于 Unity 版本；
  **不能仅凭 `profiler.raw` 大小判断勾选是否生效**。请以 Unity Profiler
  打开后的 Module 状态为准。
- 全部取消勾选时发送空 payload，Player 会关闭所有 Category；此时仍可抓快照，
  但 Module / Counter 数据几乎为空。
- 默认不发送该消息时，Player 使用自己的默认 Category 集合。PerfCattle 界面默认
  勾选全部 14 个 Module，因此会显式发送这些 Module 对应的 Category 并集，
  而不是 Player 的全部内置 Category。
- Helper 模式不支持该功能。

### 5.8 MemoryProfiler 快照

**新格式（Helper 模式）**

要让 Unity Memory Profiler 1.1+ 的 Native Allocations / Memory Labels 生效，
必须使用新格式 `.snap`。Helper 在 Unity 2022.2+ 上直接调用：

```csharp
Unity.Profiling.Memory.MemoryProfiler.TakeSnapshot(
    path,
    callback,
    (Unity.Profiling.Memory.CaptureFlags)flags);
```

- 默认 `flags = 31`：`ManagedObjects(1) | NativeObjects(2) | NativeAllocations(4) |
  NativeAllocationSites(8) | NativeStackTraces(16)`
- 只看 Memory Label、不需要 native callstack 时可用 `flags = 12`
  （`NativeAllocations | NativeAllocationSites`），快照体积会小很多
- 文件扩展名 `.snap`，首字节 `CD CD AB AE`（magic `0xAEABCDCD`）
- 需要 Development Build 且工程包含 `com.unity.memoryprofiler` 1.1+
- `meta.json` 的 `snapshots[]` 记录每个快照的 `name/format/flags`，格式按文件头校验

**免脚本路径（Protocol，Unity 2022.3 v16）**

PlayerConnection 返回的是 `FABCED01` 序列化流，而不是最终文件。性能牛分块接收，在本机通过 `snapshot_stream.convert_snapshot(source, target)` 校验并重排为 `AEABCDCD` 容器。转换失败保留 `.snapshot` 和警告；历史 v16 文件也可以直接查看。其他流版本不做猜测性转换。转换期间需要额外内存和磁盘空间。请求 flags 不代表实际采集结果，报告以文件内的 flags 和章节为准。


---

## 6. UI 行为

### 6.1 入口

- 实时页指标菜单 → **Unity Profiler** 后面的开关；
- 开关下方显示支持的 Unity 版本；
- **Profiler 模块**：打开 14 个 Module 的勾选弹窗；
- **MemoryProfiler**：抓取快照；
- **采集脚本（可选）**：下载 helper ZIP。

### 6.2 模块弹窗

```text
┌──────────────────────────────────────────────┐
│ Unity Profiler 模块                    [x]   │
├──────────────────────────────────────────────┤
│ Deep Profiler                     [switch]   │
│ 需要构建时开启 Deep Profiling Support；       │
│ 切换只影响后续帧，建议开始采集前设置。          │
│                                              │
│ Profiler 模块                 全选   全不选    │
│ [x] CPU Usage       [x] GPU Usage            │
│ [x] Rendering       [x] Memory               │
│ [x] Audio           [x] Video                │
│ [x] Physics         [x] Physics 2D           │
│ [x] Network Messages[x] Network Operations   │
│ [x] UI              [x] UI Details           │
│ [x] Global Illum.   [x] Virtual Texturing    │
│                                              │
│ 发送给 Player 的 Category：Scripts, GPU, ...  │
├──────────────────────────────────────────────┤
│                            取消      应用     │
└──────────────────────────────────────────────┘
```

### 6.3 行为细节

- 默认全选；`localStorage` 会记住上次选择。
- 顶部菜单右侧的 badge 显示摘要，例如 `14/14 · Deep OFF`。
- 未开始采集时点击 **应用**：只保存，下一次开始生效。
- 采集中点击 **应用**：调用 `/apm/unity/options` 立即热更新。
- Helper 模式：提示 `Helper 模式不支持：deep_profiling, areas`。
- 全部取消勾选：badge 变为警告色，发送空 Category 集合。
- 页面刷新后，如果接口返回的 Module 列表发生变化，会过滤掉无效名称。

### 6.4 自动连接与开始门禁

- 勾选开关且已选择设备/应用后，前端调用 `/apm/unity/arm`，后端立即尝试
  Helper → Protocol；失败后保持后台轮询。
- 游戏在页面打开后才启动、或 device 稍后才可用时，无需手动刷新：
  轮询发现 Player 后自动连接，游戏面板随即出现实时指标。
- 勾选开关后点击 **开始**：所有采集（CPU/内存/FPS/录屏等）都会先等待
  Unity 连接，默认最多 15 秒；连接成功后才调用 `/apm/initialize` 并开始
  采样。
- **连接与录制分离**：`/apm/unity/arm` 只建立会话并让面板能读实时指标；
  点开始后调用 `/apm/unity/start?record=1`，此时 helper 会轮转并删除连接
  期的设备日志，protocol 模式会重开一次 profiler 流（从新的 `PD3U` 流头和
  marker 元数据开始），`unity_stats.log` 也会清空重写。因此报告里的 Unity
  数据和系统指标从同一个起点开始。
- 录制过程中才勾选开关时，`arm` 会带 `record=1`，连上即开始写入本次报告。
- 超时仍未连接：弹出错误提示并显示最近一次失败原因（helper 未找到、
  PlayerConnection 不可达、Unity 版本不支持等），本次不进行任何录制。
- 取消勾选或停止任务会调用 `/apm/unity/disarm`，避免后台轮询继续重连。

### 6.5 报告时间轴对齐

- 每次开始采集时写入 `report/apm_session.json`（采集起点时钟）。
- 报告页所有图表（系统指标、GPU 扩展指标、Unity 计数器、Unity 相关性图）
  都以该起点为 `x=0`；没有该文件的旧报告回退到场景内最早日志时间。
- 前后端统一使用同一段 x 轴范围，Unity 第一帧与系统指标在同一刻度上，
  不会再出现“选中 Unity 第一帧，其它曲线却相差 1 秒”的情况。
- 时间换算支持跨零点。

---

## 7. HTTP 接口

| 路由 | 说明 |
| --- | --- |
| `GET /apm/unity/versions` | 支持的 Unity 版本、能力位、Area/Category 清单、默认勾选 |
| `GET /apm/unity/start` | 连接 Player 并开始录制；参数 `platform/device/pkgname/process/deep_profiling/areas`，`record` 默认 `1`；已连接时只切换为录制状态 |
| `GET /apm/unity/arm` | 勾选开关后调用：立即尝试连接并在后台轮询；参数同上，`record` 默认 `0`（只刷新面板），录制中打开开关时传 `1` |
| `GET /apm/unity/wait` | 点击开始前调用：等待 Unity 连接，`timeout` 默认 15 秒；返回 `available` 与失败原因 |
| `GET /apm/unity/disarm` | 取消轮询；`stop=1` 同时关闭采集，`discard=1` 丢弃未归档的暂存目录 |
| `GET /apm/unity/options` | 采集中修改 `deep_profiling` / `areas`（不传的字段保持不变） |
| `GET /apm/unity/snapshot` | 抓取 MemoryProfiler 快照（Protocol v16 和 Helper；可选 `flags=15` 请求不带栈） |
| `GET /apm/unity/captures?kind=memory` | 内存列表；`kind=frame` 为抓帧列表。子路径 `view`、`export`、`data` 传 `scene` 和 `file` 查看、导出或读取 JSON。 |
| `GET /apm/unity/snapshot/summary` | 解析报告场景内的新格式 `.snap`：参数 `scene` / `file` / `top_n`（默认 50），返回 Native Allocations / Memory Labels / 调用栈等 JSON |
| `GET /apm/unity/status` | 当前模式、版本、字节数、`recording` 状态、Deep Profiler / Module 状态 |
| `GET /apm/unity/stop` | 停止采集并完成文件 |
| `GET /apm/unity/files?scene=` | 列出场景下的 unity 文件 |
| `GET /apm/unity/download?scene=&file=` | 下载原始文件 |
| `GET /apm/unity/helper` | 下载 Unity 侧脚本 ZIP |
| `GET /apm/export/report?scene=&platform=` | 导出报告包：Excel + Unity 原始文件 + Unity Profiler JSON；可选 `unity_frames` / `unity_top_markers` / `unity_slow_frames` |
| `GET /apm/export/compare?scenes=&scenes=&platform=` | 导出对比报告包：`compare.xls` / `compare.json` + 每份报告的原始文件与 Unity JSON/二进制；支持 2-6 份同一 App、同一平台的 normal 报告，可选参数同上 |

### 7.1 `areas` 参数

支持三种写法：

```text
areas=["CPU","GPU"]     JSON 数组
areas=CPU,GPU           逗号分隔
areas=CPU&areas=GPU     重复参数
```

- 省略 `areas`：保留 Player 默认值，不发送 `set_enabled_categories`；
- 空数组 / 空字符串：发送空集合，关闭全部 Category；
- 非法名称：返回错误，不会静默忽略。

### 7.2 `deep_profiling` 参数

接受 `1/0`、`true/false`、`on/off`、`yes/no`。

### 7.3 `/apm/unity/versions` 返回

```json
{
  "status": 1,
  "versions": [
    {
      "connection_version": 1048832,
      "label": "2022.3",
      "verified": true,
      "deep_profiling": true,
      "enabled_categories": true,
      "areas": [
        {"name": "CPU", "label": "CPU Usage", "category": "Scripts", "default_enabled": true}
      ]
    }
  ],
  "areas": [ ... ],
  "default_areas": ["CPU", "GPU", "..."],
  "default_deep_profiling": false
}
```

### 7.4 `/apm/unity/start` 返回

```json
{
  "status": 1,
  "available": true,
  "mode": "protocol",
  "unity_version": "2022.3",
  "product_name": "巅峰钓鱼_每日构建",
  "deep_profiling": false,
  "areas": ["CPU", "GPU"],
  "enabled_categories": ["Scripts", "GPU"],
  "ignored_options": [],
  "supported_versions": [ ... ]
}
```

### 7.5 `/apm/unity/options` 返回

与 `status` 相同。Helper 模式会返回：

```json
{"status": 0, "msg": "helper backend cannot change deep profiling or profiler modules"}
```

### 7.6 不可用时的返回

```json
{"status": 1, "available": false, "msg": "helper ...; protocol: ..."}
```

### 7.7 `/apm/unity/stats` 返回

计数器可用时（Protocol / Helper 两种模式结构相同）：

```json
{
  "status": 1,
  "available": true,
  "mode": "helper",
  "unity_version": "2022.3",
  "debug_build": true,
  "frame": 15230,
  "values": {
    "cpu_frame_ms": 8.42,
    "render_frame_ms": 4.17,
    "gpu_frame_ms": 6.03,
    "draw_calls": 326,
    "setpass_calls": 41,
    "batches": 298,
    "triangles": 184320,
    "vertices": 185120,
    "used_memory_mb": 412.6
  },
  "markers": {"cpu_frame_ms": "PlayerLoop", "draw_calls": "Draw Calls Count"},
  "missing": ["shadow_casters"]
}
```

不可用时：

```json
{"status": 1, "available": false, "mode": "protocol", "reason": "no_markers"}
```

常见 `reason`：

| reason | 含义 |
| --- | --- |
| `no_markers` | 已连接，等待 Unity Profiler 计数器 |
| `parse_error` | raw profiler 流解析失败 |
| `unsupported_version` | Profiler 流版本暂不支持（当前支持 2022.2+） |
| `helper_outdated` | 游戏内脚本没有 `stats` 命令，需要更新脚本 |
| `not_started` | 刚连接，游戏还没采样到第一帧 |
| `not_running` | Unity 采集没有运行 |
| `unsupported_unity_version` | Helper 模式低于 Unity 2019.3 |

---

## 8. 采集产物与 meta.json

```text
report/apm_<时间>/unity/
    profiler.raw              原始 profiler 流 / 二进制日志
    profiler.json             离线导出的 Profiler JSON（导出时生成）
    memory_<时间>.snap        新格式 Memory Profiler 快照（Protocol v16 或 Helper）
    memory_<时间>.snap.json   PerfCattle 解析的新格式快照 JSON（导出时生成）
    memory_<时间>.snapshot    原始流（历史/转换失败）
    meta.json                 设备、包名、模式、Unity 版本、Deep Profiler、
                              Profiler Modules、实际发送的 Category、快照格式、字节数
```

### 8.1 `profiler.json`

`profiler.json` 由 PerfCattle 直接解析 `profiler.raw` 生成，不依赖 Unity，
用于在没有 Unity 环境的机器上做初步分析。核心字段：

| 字段 | 说明 |
| --- | --- |
| `format` / `format_version` | 固定为 `perfcattle-unity-profiler-json` / `1` |
| `capture` | 来自 `meta.json`（Unity 版本、模式、Modules 等） |
| `stream` | 原始流版本、帧数、marker 数、线程列表 |
| `summary.frame_count` | 原始流中的总帧数 |
| `summary.exported_frame_count` | 实际写入 JSON 的帧数 |
| `summary.sampled` | 帧数超过上限时是否等间隔抽样 |
| `summary.markers` | 导出区间内按 marker 聚合的 calls / total_us / self_us / gc_bytes |
| `frames[]` | 每帧 `duration_us`、`main_thread_total_us`、`gc_bytes`、线程耗时、Top markers |
| `slow_frames[]` | 最慢若干帧的完整 Merged Hierarchy |
| `limitations` | 离线解析的能力边界 |

默认最多导出 1000 帧；`/apm/export/report` 和 `/apm/export/compare` 都支持
`unity_frames`、`unity_top_markers`、`unity_slow_frames` 三个可选参数覆盖
默认值。对比导出会为该对比范围内的每份报告各生成一份 profiler JSON。
JSON 不包含 Unity Counters、Callstack 和对象元数据，需要这些信息时请使用
原始 `profiler.raw`。

### 8.2 `memory_*.snap.json`

PerfCattle 的 `perfcattle/unity/snapshot_parser.py` 直接读取新格式 `.snap`
（`AEABCDCD` / `QueriedSnapshot` 容器，按文件记录的 chunk 大小定位，不会把 3 GB 快照整体读入内存），
不依赖 Unity Editor / Memory Profiler。报告详情及导出缓存 JSON；`/apm/unity/snapshot/summary` 按指定 top_n 直接解析。

核心字段：

| 字段 | 说明 |
| --- | --- |
| `format` / `format_version` | 固定为 `perfcattle-unity-memory-snapshot` / `2` |
| `source` | 文件名、大小、新格式版本（如 16）、entry 数 |
| `capture` | Unity 版本、产品名、平台、CaptureFlags 及能力位、SessionGUID、抓取时间 |
| `memory_stats` | ProfileTargetMemoryStats：TotalUsed/Reserved/Graphics/GC/Audio 等，bytes + MB |
| `native_allocations` | 原生分配数量、Size / Overhead / Padding / Full 总量；`by_area` / `by_root` / `top_allocations`；`allocation_sites_captured` / `stack_traces_captured` |
| `memory_labels` | 每个 Memory Label 的 `label_size_bytes`（NativeMemoryLabels_Size）；捕获了 NativeAllocationSites 时还有按分配聚合的 `allocation_count` / `allocated_bytes` / `full_bytes` |
| `native_allocations.top_allocation_sites` | 按分配站点聚合的大小、次数、Memory Label 与解析后的可读调用栈（需 NativeStackTraces） |
| `native_roots` / `native_areas` | Native Root References 的累计大小 + 关联分配量，`Unity Subsystems` / `Objects` / `FMOD` 等定位依赖这里 |
| `native_objects` / `native_object_types` | Texture2D / Mesh / AudioClip 等原生对象数量与大小 |
| `allocators` | NativeAllocatorInfo：Used / Reserved / Overhead / Peak / AllocationCount |
| `memory_regions` | Native Memory Regions 名称、地址范围、分配数与分配总量 |
| `system_memory` | SystemMemoryRegions 按 Type / Name 聚合的 Virtual / Resident（Android Native Heap / scudo 等） |
| `gfx_resources` | NativeGfxResourceReferences 数量与总大小 |
| `warnings` / `limitations` | 例如缺少 `NativeAllocationSites` 时的提示 |

CaptureFlags 与解析结果的关系：

- `flags=31`（Helper 默认）：ManagedObjects / NativeObjects / NativeAllocations /
  NativeAllocationSites / NativeStackTraces，若玩家构建支持且实际包含相关章节，可得到按 Memory Label 的分配量、
  分配站点和调用栈；
- `flags=12`（NativeAllocations | NativeAllocationSites，可加 Managed/NativeObjects）：
  保留 Memory Label 归属，省略 native 栈，快照更小，`top_allocation_sites` 无调用栈；
- `flags=7`（仅 ManagedObjects | NativeObjects | NativeAllocations）：没有
  NativeAllocationSites，`memory_labels` 只有 `label_size_bytes`，
  按分配的 `allocated_bytes` / 调用栈为空，`warnings` 会明确提示。

`meta.json` 示例：

```json
{
  "app": "com.QiHuan.FishingGame",
  "device": "R5CX21L23NE",
  "pid": "29278",
  "mode": "protocol",
  "unity_version": "2022.3",
  "product_name": "巅峰钓鱼_每日构建",
  "deep_profiling": true,
  "areas": ["CPU", "GPU"],
  "enabled_categories": ["Scripts", "GPU"],
  "ignored_options": [],
  "profiler_log": "F:\\PerfCattle\\report\\unity_20261022_170613\\profiler.raw",
  "started_at": "2026-10-22 17:06:13",
  "stopped_at": "2026-10-22 17:06:20",
  "files": [
    {"name": "profiler.raw", "size": 96245489}
  ]
}
```

---

## 9. 真机实测记录

### 9.1 环境

- 设备：S24+（`R5CX21L23NE`），Android 15
- Unity：2022.3.62f2，IL2CPP
- 工程：`com.QiHuan.FishingGame`
- 采集方式：Protocol

### 9.2 Deep Profiler

| 阶段 | 时间 | 数据量 |
| --- | --- | --- |
| 普通采集（CPU + GPU） | 1 s | 6.9 MB |
| 切到 Deep Profiler | +2 s | +81.3 MB（约 40 MB/s） |

结论：

- `set_deep_profiler` 被 Player 接受；
- 开启后数据量立即大幅上升；
- 该构建已开启 Deep Profiling Support。

### 9.3 Module 子集

```text
areas = ["CPU", "GPU"]
enabled_categories = ["Scripts", "GPU"]
```

- 开始采集后 `status.enabled_categories` 与选择一致；
- 采集过程中调用 `/apm/unity/options` 切换 Deep Profiler，状态立即更新；
- 原始文件首字节为 `50 44 33 55`（`PD3U`）。

### 9.4 完整会话

```text
start(areas=[CPU, GPU], deep=False)
  4 s → 36.2 MB
apply_options(deep=True)
  2 s → 累计 78.4 MB
stop
  最终 profiler.raw = 96.2 MB
meta.json 正确记录 deep_profiling / areas / enabled_categories
```

### 9.5 数据量参考

- 普通采集：约 5–10 MB/s，取决于场景、Module 和加载阶段；
- 开流后的第一段数据可能包含 Player 的初始缓冲，速率会偏高；
- Deep Profiler：约 20–40 MB/s，几分钟即可达到数 GB；
- MemoryProfiler 快照：测试工程约 160 MB（历史测试）。

---

## 10. 限制与排错

### 10.1 已知限制

| 限制 | 说明 |
| --- | --- |
| 仅 Android | 当前协议/helper 只支持 Android |
| Deep Profiler 需要构建支持 | 未开启 Deep Profiling Support 时消息无效 |
| Helper 模式不支持 Deep / Modules | 没有 PlayerConnection 通道 |
| 原始文件不完整解析 | 调用树、Callstack、GPU 采样等仍需 Unity Profiler / Memory Profiler 打开 |
| Category 过滤范围 | 不同 Unity 版本对 marker 的过滤行为不同，不能只看 raw 大小 |
| 快照依赖包 | 需要 `com.unity.memoryprofiler` |
| 数据量 | Deep Profiler 会产生非常大的文件，注意磁盘 |
| 游戏面板 Protocol 解析版本 | 目前支持 Unity 2022.2+ 的 raw stream；旧版本需补充解析分支 |
| 游戏面板精度 | 报告优先用 `profiler.raw` 逐帧解析（缓存 `unity/frame_counters.json`）；raw 缺失时退回 1 秒采样 |
| 游戏面板依赖可用计数器 | 不同 Unity 版本/构建配置下部分计数器可能缺失 |

### 10.2 常见问题

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `helper` 不可用 / `protocol: cannot connect` | 非 Development Build / 端口未开 / 游戏未启动 | 使用 Development Build，启动游戏，检查 55000+；老 Unity 版本可放入 Helper 脚本 |
| `no PlayerInfo received` / handshake timeout | Player 还在加载，或 PlayerConnection 监听队列被上一次大流量连接占满 | 等待几秒；必要时 `adb shell am force-stop <pkg>` 后重启游戏 |
| `Unsupported Unity version` | `PROFILES` 没有该 `[Version]` | 按第 11 节新增 profile |
| Deep 开关无效果 | 构建未开启 Deep Profiling Support | 重新构建 Player |
| Module 勾选后 raw 大小没变 | marker 流与 Category/Counter 采集是两套语义 | 用 Unity Profiler 打开确认 Module 状态 |
| 快照失败 | 包里没有 MemoryProfiler / Player 未连接 | 检查包与连接状态 |
| 页面没有新入口 | 服务还是旧进程 | 重启 `python -m perfcattle` |

### 10.3 大流量后的连接问题

实测在短时间抓取约 95 MB 后，Player 的 PlayerConnection 监听队列可能出现
`CLOSE_WAIT`，新的握手会超时。处理方式：

```bash
adb shell am force-stop com.QiHuan.FishingGame
# 重新启动游戏，等待 PlayerConnection 重新监听
```

采集大流量场景时建议：

- 不要频繁 start/stop；
- 停止后等待 1–2 秒再关闭连接；
- 需要重新连接时先确认游戏进程和 55000+ 端口状态。

---

## 11. 适配新的 Unity 版本

### 11.1 判断协议版本

先正常启动游戏，连接 PlayerConnection 抓握手：

```python
from perfcattle.unity.protocol import read_frame
# 连上 adb forward 后的本地端口，读取前两帧
# 第二帧是 ASCII，形如：
# [Port] 55000 [Version] 1048832 [Id] AndroidPlayer(...) ...
```

`[Version]` 就是 `PlayerConnection` 协议版本号，也是 `PROFILES` 的 key。

### 11.2 从 libunity.so 提取消息 GUID

需要目标版本的 `lib/arm64-v8a/libunity.so`（或对应 ABI）。Unity 的 Profiler /
MemorySnapshot 消息表在静态初始化时由 `UnityGUID::Generate(string_ref)` 生成，
输入是 32 位十六进制字符串。

定位方法：

1. 先确认 `.so` 是否带符号表：

   ```bash
   readelf -s libunity.so | grep ProfilerConnection
   ```

   2022.3 的符号可见，例如：

   ```text
   HandleSetDeepProfilerModeMessage
   HandleSetEnabledCategoriesMessage
   EnableProfilerMessage
   kProfilerSetDeepProfilerModeMessage
   kProfilerSetEnabledCategoriesMessage
   ```

2. 在静态初始化函数中找 `UnityGUID::Generate` 调用链，形如：

   ```asm
   adrp x8, #0x2cc5000
   add  x8, x8, #0x2f0        ; 目标 GUID 槽位
   adrp x9, #0x36a000
   add  x9, x9, #0x66d        ; 32 字符十六进制字符串
   stp  x0, x1, [x8]          ; 上一次 Generate 的结果
   mov  x0, sp
   stp  x9, x22, [sp]
   bl   UnityGUID::Generate
   ```

3. 把字符串按 8 字符一组、以 little-endian uint32 打包，即得到线上 GUID
   （可直接调用 `perfcattle.unity.protocol.guid_from_hex` 验证）。
4. 用同样的方法处理 `MemorySnapshotManager` 的 `kMessageSnapshotRequest`、
   `kMessageSnapshotDataBegin`、`Chunk`、`End`、`Terminate`。

> 注意：`.bss` 里的符号在文件里是空的，真正的 GUID 来自静态初始化时
> `UnityGUID::Generate` 解析的 32 位字符串。不要直接读 `.bss`。

### 11.3 确认控制消息的 handler

如果符号表可用，直接按符号名定位：

```text
ProfilerConnection::HandleSetDeepProfilerModeMessage
ProfilerConnection::HandleSetEnabledCategoriesMessage
ProfilerConnection::EnableProfilerMessage
```

如果符号被裁剪，可以通过 `kProfiler*Message` 全局变量的交叉引用定位静态初始化，
再找对应的 handler 注册。

### 11.4 确认 Category 名称

不同版本的 Category 名称可能不同。最可靠的方法是抓一段 profiler 流，解析流头
中的 Category 名称表（UTF-8 名称 + 长度前缀），例如 2022.3 的：

```text
Render, Scripts, Gui, Physics, ..., Virtual Texturing, GPU, Physics2D,
Network Operations, UI Details
```

把新版本的名称补进 `PROFILER_AREAS`，不要直接复用旧版本的名称。

### 11.5 新增 profile

在 `profiles.py` 中增加一个 `UnityProfile`：

```python
UNITY_2023_1 = UnityProfile(
    connection_version=1050000,          # 握手里的 [Version]
    label="2023.1",
    verified=True,                        # 真机验证后才置 True
    features=frozenset({
        FEATURE_PROFILER_STREAM,
        FEATURE_MEMORY_SNAPSHOT,
        FEATURE_DEEP_PROFILING,
        FEATURE_ENABLED_CATEGORIES,
        # 只填实际提取到的能力
    }),
    profiler={...},                        # 见 2022.3 的键名
    snapshot={...},
    notes="Verified on 2023.1.x, Android IL2CPP.",
    areas=PROFILER_AREAS,                  # 如名称不同则单独定义
)

PROFILES[UNITY_2023_1.connection_version] = UNITY_2023_1
```

键名保持与 2022.3 一致：

```text
profiler: player_info, data, enable_capture, set_deep_profiler,
          set_memory_record_mode, set_audio_capture_flags,
          object_memory_profile_snapshot, object_memory_profile_data,
          query_instrumentable_functions, query_function_callees,
          functions_data, set_marker_filtering, set_enabled_categories
snapshot: request, begin, chunk, end, terminate
```

缺失的消息不要编造：能力位不加入，`protocol.py` 会在调用时返回明确错误。

### 11.6 验证清单

```text
[ ] GET /apm/unity/versions 能看到新版本，verified 正确
[ ] Start 后 status.bytes 持续增长
[ ] Stop 后 unity/profiler.raw 大小正常，首字节是 PD3U
[ ] Helper 模式 CAPTURE 后 unity/memory_*.snap 大小正常，首字节 CD CD AB AE
[ ] Memory Profiler 1.1 打开 .snap 后 Summary 无 "Native Allocations were not captured" 警告
[ ] 协议模式 CAPTURE 生成可读 .snap，转换失败保留原始流并明确提示
[ ] 生成报告后分析页能下载 unity/ 下的文件
[ ] 游戏进程在采集/快照后仍然存活
[ ] Deep Profiler 开关发送后流仍在增长（构建需开启 Deep Profiling Support）
[ ] 只勾选部分 Module 后，status.enabled_categories 与选择一致，流仍在增长
[ ] 从流头解析出的 Category 名称与 PROFILER_AREAS 一致
[ ] 至少在一台真机上验证，再置 verified=True
```

---

## 12. 扩展新的 Profiler 功能

目前 2022.3 的消息表里已经包含以下能力：

| 能力位 | 消息 | 状态 |
| --- | --- | --- |
| `profiler_stream` | `enable_capture` + `data` | 已实现 |
| `memory_snapshot` | `snapshot.*` | 已实现 |
| `deep_profiling` | `set_deep_profiler` | 已实现（UI 开关 + HTTP 参数） |
| `enabled_categories` | `set_enabled_categories` | 已实现（Module 勾选 + 热更新） |
| `memory_record_mode` | `set_memory_record_mode` | 消息已登记，待接线 |
| `marker_filtering` | `set_marker_filtering` | 消息已登记，待接线 |
| `functions_data` | `functions_data` | 消息已登记，待接线 |
| `object_memory_profile` | `object_memory_profile_*` | 消息已登记，待接线 |
| `instrumentable_functions` / `function_callees` | `query_*` | 消息已登记，待接线 |
| `audio_capture_flags` | `set_audio_capture_flags` | 消息已登记，待接线 |

### 12.1 扩展步骤

1. 在 `profiles.py` 确认能力位与消息存在。
2. 在 `UnityProtocolSession` 增加一个方法，用 `self.profile.message(group, name)`
   取 GUID，`build_packet()` 发消息。
3. 在 `ProtocolBackend` / `UnityCapture` 增加对外的动作。
4. 在 `perfcattle/view/unity_api.py` 增加 HTTP 路由。
5. 在 `index.html` / `analysis.html` 增加入口。
6. 在 profile 的 `features` 中声明能力，调用方先做能力检查。

### 12.2 示例：新增一个 uint32 参数的消息

```python
def set_memory_record_mode(self, mode):
    if not self.profile.supports(FEATURE_MEMORY_RECORD_MODE):
        raise UnityProtocolError("memory record mode is not supported")
    self._send(build_packet(
        self.profile.message("profiler", "set_memory_record_mode"),
        struct.pack("<I", int(mode)),
    ))
```

### 12.3 示例：验证新消息

```text
1. 发送消息前抓 2 秒流，记录稳态字节速率
2. 发送消息后再抓 2 秒流
3. 对比速率 / 文件头 / Unity Profiler 打开后的状态
4. 确认游戏进程存活，没有断流
```

Deep Profiler 和 Category 都是按这个流程验证的。

---

## 13. 参考实现位置

| 内容 | 文件 |
| --- | --- |
| 版本注册表 / Area 映射 | `perfcattle/unity/profiles.py` |
| 帧格式 / GUID 编码 / 控制消息 | `perfcattle/unity/protocol.py` |
| helper / protocol 后端 | `perfcattle/unity/backends.py` |
| Protocol raw 流计数器解析 | `perfcattle/unity/raw_reader.py` |
| 单帧热点 / Timeline / Hierarchy | `perfcattle/unity/hotspots.py` |
| 会话、选项、meta、归档 | `perfcattle/unity/manager.py`（含 `unity_stats.log` 采样线程） |
| HTTP 接口 | `perfcattle/view/unity_api.py`（含 `/apm/unity/stats`） |
| Unity 脚本 | `perfcattle/assets/unity/PerfCattleCapture.cs`（含 `stats` 命令与 `ProfilerRecorder` 采样） |
| 实时页入口 | `perfcattle/templates/index.html`（Unity 游戏面板） |
| 分析页下载 | `perfcattle/templates/analysis.html` |
| 兼容层 shim | `perfcattle/service/unity_capture.py` / `unity_protocol.py` |

---

## 14. 附录

### A. Unity 2022.3 消息 GUID

Profiler：

| 名称 | GUID |
| --- | --- |
| `player_info` | `94d3ae57ca4b4ed98408b827f180853d` |
| `data` | `c58d77184f4b4b59b3fffc6f800ae10e` |
| `enable_capture` | `2257466d0e0e47da89826cf04e68135c` |
| `set_deep_profiler` | `bf0c550cd24d498cbb28380a8467622d` |
| `set_memory_record_mode` | `c48d097f8fea463494b8f08b0b55d05a` |
| `set_audio_capture_flags` | `1e792ecb5c9f4a8381d0d03528b6ae7b` |
| `object_memory_profile_snapshot` | `14473694eb0a4963870aaab63efb7507` |
| `object_memory_profile_data` | `8584ee18ea264718873cd92b109a0761` |
| `query_instrumentable_functions` | `302b3998e168478eb8713b086c7693a9` |
| `query_function_callees` | `d8f38a5539cc4b608792c273efe6a969` |
| `functions_data` | `e2acb618e8c8465a901eb7b6f667cc41` |
| `set_marker_filtering` | `18207525e148469ea059ec2cdfb026a5` |
| `set_enabled_categories` | `77a4016e6b86420b8ede43de4e66a3f5` |

Memory snapshot：

| 名称 | GUID |
| --- | --- |
| `request` | `4b9386de901a4ae2bb70084edca4c7f4` |
| `begin` | `c626f85c1d3492369e59250f015f8129` |
| `chunk` | `edcadf462a69df81547ff4f30a52530c` |
| `end` | `80491b35c7645ea780edbe7c1d834138` |
| `terminate` | `249d2ef8bbc643e1808e45b25a5418b8` |

### B. 2022.3 反汇编要点

以下地址来自 `libunity.so`（2022.3.62f2，arm64），仅用于技术参考；不同版本/Hash
会变化。

| 符号 | 地址 | 说明 |
| --- | --- | --- |
| `HandleSetDeepProfilerModeMessage` | `0x1128b44` | 读取 payload 首 uint32 作为 bool |
| `HandleSetEnabledCategoriesMessage` | `0x1128e30` | 解析 NUL 分隔名称并整体替换 Category |
| `EnableProfilerMessage` | `0x1128ad0` | 读取 payload 首 uint32 启停采集 |
| `profiler_set_category_enable` | `0xeabeb4` | 设置单个 Category 的启用位 |
| `ProfilerManager::GetAllCategories` | `0xea711c` | 获取所有已注册 Category |
| `Profiler::SetCategoryEnabled` | `0x1126dac` | 修改 Category flags |
| `profiler_is_category_enabled` | `0xeabb10` | 读取 Category 启用位 |
| `Profiler::StartNewFrame` | `0x1126aac` | 每帧检查 Category 状态 |

Deep Profiler handler 的核心逻辑：

```asm
ldr x8, [x0, #0x10]    ; payload
ldr w20, [x8]          ; enabled
cmp w20, #0
cset w1, ne
bl  SetDeepProfilerEnabled
```

Category handler 的核心逻辑：

```text
payload size = [x19 + 0x18]
payload ptr  = [x19 + 0x10]
逐字节扫描，遇到 \0 就生成一个 string_ref 并插入 hash_set
GetAllCategories() → 对每个 Category 执行 hash_set::find
命中 → profiler_set_category_enable(id, true)
未命中 → profiler_set_category_enable(id, false)
```

GUID 全局变量（`.bss`，运行时由静态初始化生成）：

```text
kProfilerSetDeepProfilerModeMessage    0x2cc52f0
kProfilerSetEnabledCategoriesMessage   0x2cc5380
kProfilerEnableCaptureMessage          0x2cc52e0
kProfilerDataMessage                   0x2cc52d0
```

### C. 术语

| 术语 | 说明 |
| --- | --- |
| PlayerConnection | Unity Player 与 Editor/工具之间的 TCP 协议 |
| ProfilerArea | Unity 编辑器侧 Profiler Module 的枚举 |
| ProfilerCategory | Player 侧实际用于采集/计数的 Category |
| Deep Profiler | 方法级采样模式，需要构建支持 |
| helper | 游戏内集成的 C# 采集脚本 |
| protocol | 直接模拟 Unity Editor 的 PlayerConnection 协议 |
