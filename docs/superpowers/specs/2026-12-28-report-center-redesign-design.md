# 报告中心刷新与可视化重构设计

日期：2026-12-28

## 目标

解决桌面端报告列表在采集完成后不及时出现的问题，并将报告详情从粗粒度字段展示升级为按报告类型组织的结论、指标、图表、热点和证据视图。

本设计覆盖：

- 报告完成后的事件驱动刷新；
- 统一报告类型与展示模型；
- 普通性能、内存、Unity 渲染抓帧、GPU 抓帧、严格综合抓帧详情；
- PK 与 2-8 份报告对比的统一表达；
- 桌面端通用 KPI、饼图、趋势图、热点表和证据面板。

## 范围与原则

采用在现有桌面页面上渐进增强的方案，不重写已有路由、导出和报告目录格式。优先复用已有 `ReportData`、报告扫描、日志处理、抓取详情和测试基础。

核心原则：

1. 报告只有在 `result.json` 可读且归档完成后才视为完成；
2. 报告列表由应用事件驱动刷新，手动刷新作为兜底；
3. 图表必须服务于明确问题，并能定位到时间点、实例或证据；
4. 缺失数据显示“未采集 / 不适用 / 不完整”，不伪造 0；
5. 先做结论与定位，再展示原始数据；
6. 每个改动保持现有桌面端风格，避免无关重构。

## 现状与根因

桌面报告列表通过 `ReportsPage.reload()` 异步调用 `DesktopService.list_reports()`，最终扫描报告目录中包含可读 `result.json` 的目录。报告生成由 `stop_apm()` → `finalize_report()` → `ReportStore.make_report()` 完成。

当前 `report_complete` 事件只更新 Live 页状态和日志，`MainWindow` 没有把事件转发给 `ReportsPage`。因此报告已经持久化但列表仍保留首次加载的内存快照，重启后重新扫描才显示。

GPU、Unity 和综合抓帧归档完成事件也只更新 Live 页局部状态，没有触发报告列表刷新。

## 架构设计

### 报告刷新链路

```text
采集完成
  -> finalize_report()
  -> make_report() 移动产物并写 result.json
  -> 验证 result.json 可读
  -> 发布 report_complete
  -> DesktopService.eventReceived
  -> MainWindow 转发 reportChanged
  -> ReportsPage.schedule_reload()
  -> 异步扫描目录并合并当前 UI 状态
```

`ReportsPage.schedule_reload()` 采用短暂防抖，连续完成多个报告时合并扫描。刷新保留搜索关键词、类型筛选、排序、选中项和滚动位置。若目录存在但 `result.json` 暂时不可读，扫描层跳过并按有限次数延迟重试，最终记录原因。

### 统一展示模型

在 `ReportData` 之上增加面向 UI 的展示层，建议命名为 `ReportPresentationModel`，包含：

- `report_type`：performance、memory、unity_frame、gpu_frame、unified_frame；
- `health`：good、warning、critical、incomplete；
- `completeness`：时长、样本数、缺失数、覆盖率和捕获校验；
- `kpis`：首屏指标及分位数、峰值、趋势；
- `charts`：趋势图、参考线、占比数据和异常点；
- `hotspots`：可排序的 TopN 问题实例；
- `evidence`：截图、视频、原始日志、JSON、capture、replay；
- `recommendations`：结构化优化建议。

报告类型判定优先级：严格综合帧、GPU 抓帧、Unity 抓帧、内存快照、普通性能、不完整报告。判定结果同时用于列表标签和详情布局。

## 详情页信息架构

所有报告采用：

```text
标题与元数据
-> 健康度和结论摘要
-> KPI 卡片
-> 主趋势图
-> 构成饼图 / 环图
-> 热点实例
-> 原始数据与证据
```

### 普通性能报告

首屏 KPI：采集时长、样本数/覆盖率、平均 FPS、FPS P50/P95/1% Low、Jank、CPU/GPU/Render P95、内存峰值/增长、GC Alloc、温度峰值和超阈时长、网络/IO 总量。

主图：FPS 与 16.67/33.33ms 参考线、CPU/GPU/Render 帧耗时、分层内存、温度/降频/FPS 联动。构成图：CPU App/System、Java/Native/Graphics/PSS、上行/下行、读/写。实例区：慢帧、Jank、内存增长、热降频和 Unity/GPU 热点。

点击图表异常点或实例行时联动定位相关时间点和证据。

### 内存报告

重点回答占用了什么、增长在哪里、是否存在泄漏候选。KPI 包括 Total PSS、Private Dirty、Java、Native、Graphics、Unity Used/Reserved、分配数、Native Object 数和快照大小。

展示内存分层、Unity Used/Reserved、对象类型构成饼图；多快照 PSS/Native/Graphics/Unity 趋势；前后快照 Delta；增长最多类型、调用栈、最大对象和泄漏候选。单快照不做增长或泄漏结论。

### Unity 渲染抓帧

KPI 包括 Draw Calls、SetPass、Batches、Triangles、Vertices、Render Passes、Shaders、Textures、Render Targets 和 GPU Frame Time。

展示 Draw/Clear/Dispatch/Blit/Pass 类型构成、资源类型占比、帧事件时间线、最慢 Draw/Pass、最大 Mesh/Texture/RenderTarget、Shader 和引用关系。支持按成本排序、事件与截图联动及跨帧差异。

### GPU 抓帧

KPI 包括 GPU Frame Time、Vertex/Fragment/Compute、Draw Count、Texture Reads、Bandwidth、VRAM 和 Overdraw。展示阶段耗时、显存和带宽构成，GPU 时间、阶段、时钟、温度、频率、带宽和 Overdraw 趋势，热点事件、最大带宽事件、最高 Overdraw 区域和显存资源，并关联原始 capture/replay。

### 严格综合抓帧

首屏明确 Unity Frame ID、GPU Frame ID、时间戳、校验结果和完整度。双侧 KPI 之后展示截图、GPU 证据、Unity 事件与 GPU marker、Unity 资源与 GPU 资源的关联，列出双方热点、共同资源和无法关联事件。

状态必须区分：已严格校验、普通综合帧未严格证明同帧、部分缺失、捕获失败或文件不完整。

## 通用桌面组件

### KPI 卡

支持主值、单位、P50/P95/峰值副值、健康状态、缺失状态和点击定位。

### 饼图 / 环图

支持百分比、TopN+其他、点击切换趋势、空数据和单项数据状态，并统一颜色语义。

### 趋势图

在现有 QPainter 图表基础上增加参考线、异常点、区间高亮、tooltip、点击点事件和时间范围联动，按需支持第二纵轴。

### 热点实例表

统一列：时间、类型、实例、主指标、次指标、风险、证据、操作。操作包括定位图表、查看详情、打开截图/原始文件和复制路径。

### 证据面板

统一承载截图、录屏、原始 JSON、capture/replay、日志、导出文件和完整性校验信息。

## 列表页

保留表格作为默认视图，并增加卡片切换。表格新增状态、类型、采集时间、时长、健康度、关键结论、异常数、完整度和操作。顶部支持全部、普通性能、内存、Unity、GPU、综合抓帧、有异常、不完整及时间范围筛选。

刷新时保留筛选、排序、选中项和滚动位置；新报告可显示“新”状态。

## 对比页

统一 PK 和多报告对比模型，支持 2-8 份报告和明确基线。展示整体健康度排名、改善/退化 KPI、差异趋势图、基线值、当前值、绝对差、百分比变化、阈值和回归热点。

趋势使用多线图，构成使用分组柱状图或哑铃图；饼图不作为跨报告精确比较主图。Unity/GPU 支持新增、消失和成本上升的实例筛选。

## 分阶段实现

### P0

1. 接入 `report_complete`、GPU/Unity/综合归档完成事件到报告列表刷新；
2. 增加防抖、重试、状态保留和竞态测试；
3. 统一报告类型判定；
4. 普通报告健康度、完整度、核心 KPI 和慢帧/Jank/热点区；
5. 趋势图参考线与异常点。

### P1

1. CPU、内存、GPU、网络、IO 构成图；
2. 普通报告图表联动；
3. Unity/GPU KPI、热点和资源构成；
4. 严格综合帧同帧校验与双侧关联；
5. 列表类型筛选和摘要视图。

### P2

1. 内存多快照 diff 与泄漏候选；
2. Unity/GPU 跨帧 diff；
3. PK 与多报告统一；
4. 回归阈值、排名和实例差异；
5. 完整导出报告布局。

## 测试策略

- 报告完成事件触发列表刷新；
- 连续完成多个报告只触发合并扫描且不丢报告；
- `result.json` 不完整时延迟重试并保持旧列表；
- 刷新保留筛选、排序、选中项和滚动位置；
- 各类报告类型判定和不完整状态；
- KPI 缺失数据显示非误导状态；
- 图表参考线、异常点和点击联动；
- 热点表排序、定位和证据打开；
- 严格综合帧校验状态正确；
- 既有导出、打开、删除和对比测试继续通过。

## 自检结论

- 未保留 TBD、TODO 或未决选择；
- 刷新架构与页面事件链一致；
- 报告类型、布局和实现优先级一致；
- 设计聚焦报告刷新和展示，不包含无关重构；
- 图表、KPI 和实例均有明确用途与缺失数据策略。
