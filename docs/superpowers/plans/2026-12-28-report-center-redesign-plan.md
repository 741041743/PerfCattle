# 报告中心刷新与可视化重构实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复采集完成后报告列表不刷新问题，并在现有桌面端架构上提供按报告类型组织的 KPI、趋势图、饼图、热点实例和证据视图。

**Architecture:** 先建立应用层的报告刷新事件契约和展示摘要模型，再由桌面页面消费该模型。报告扫描、归档和 `ReportData` 保持兼容；通用图表和热点组件只负责渲染，指标计算集中在纯函数/展示模型中。P0 刷新链路与模型可以并发开发，P1 详情 UI 在模型接口稳定后并发开发，最后由主窗口集成并运行全量回归。

**Tech Stack:** Python 3.13、PySide6、pytest、现有 `QThreadPool`/`ServiceWorker`、QPainter 图表、现有 ReportStore/ReportData。

## Global Constraints

- 采用现有桌面端渐进增强方案，不重写报告目录格式、已有路由或导出流程。
- `result.json` 可读且归档完成才是报告完成边界；不展示尚未完成的报告目录。
- 缺失数据必须显示“未采集 / 不适用 / 不完整”，不得把缺失值伪装成 0。
- 保留现有中英文翻译机制、Tabler 风格和页面异步 worker 模式。
- 每个任务先写失败测试，再写最小实现，再运行针对性测试并提交独立 commit。
- 不引入第三方图表依赖；复用 PySide6/QPainter 和仓库已有数据处理。

---

## 文件结构与职责

### 现有文件

- `perfcattle/application/events.py`：事件契约和事件 payload 文档。
- `perfcattle/application/models.py`：`ReportInfo`、`ReportData` 及展示摘要 DTO。
- `perfcattle/application/service.py`：报告扫描、加载、归档完成事件和摘要数据装配。
- `perfcattle/desktop/service.py`：应用事件到 Qt 信号的桥接。
- `perfcattle/desktop/main_window.py`：页面信号连接和报告列表刷新转发。
- `perfcattle/desktop/pages/reports_page.py`：报告列表、筛选、异步刷新和状态保留。
- `perfcattle/desktop/pages/report_detail_page.py`：报告详情组装。
- `perfcattle/desktop/pages/analysis_page.py`：单指标分析和时间序列复用。
- `perfcattle/desktop/pages/compare_page.py`：2-8 个报告的对比流程。
- `perfcattle/desktop/series_data.py`：日志序列提取和指标规格。
- `perfcattle/desktop/widgets/charts.py`：QPainter 折线图基础组件。
- `perfcattle/desktop/widgets/summary_strip.py`：详情页 KPI 摘要条。
- `perfcattle/desktop/widgets/report_table.py`：报告列表表格。
- `perfcattle/desktop/i18n_texts.py`：中英文界面文案。

### 新文件

- `perfcattle/report/presentation.py`：纯 Python 的报告类型判定、健康度、完整度、KPI、构成数据和热点摘要计算。
- `perfcattle/desktop/widgets/pie_chart.py`：通用饼图/环图 Qt 组件。
- `perfcattle/desktop/widgets/hotspot_table.py`：统一热点实例表。
- `perfcattle/desktop/widgets/report_evidence.py`：截图、视频、原始文件和校验信息面板。
- `tests/test_report_presentation.py`：展示模型纯函数测试。
- `tests/test_desktop_report_widgets.py`：新增 Qt 组件和图表交互测试。

---

## Task 1: 报告完成事件驱动列表刷新（P0）

**可与 Task 2 并发。**

**Files:**
- Modify: `perfcattle/desktop/pages/reports_page.py:34-317`
- Modify: `perfcattle/desktop/main_window.py:163-176`
- Modify: `perfcattle/desktop/service.py:19-100`（仅补充事件桥接文档/辅助读取）
- Modify: `tests/test_desktop_report_pages.py`（报告刷新相关测试段）
- Create: `tests/test_desktop_report_refresh.py`

**Interfaces:**
- `ReportsPage.reportChanged = Signal(object)`：页面接收完成事件 payload。
- `ReportsPage.schedule_reload(delay_ms=150)`：防抖后调用现有 `reload()`。
- `MainWindow._on_service_event(event)`：只对 `report_complete`、`capture_progress` completed/archived 事件转发报告变更。
- 现有 `ReportsPage.reload()`、`_apply_reports()` 和 `ReportTable` API 保持兼容。

- [ ] **Step 1: 写失败测试，验证报告完成事件触发刷新**

在 `tests/test_desktop_report_refresh.py` 构造已有 fake service、`ReportsPage` 和 Qt event loop，定义：

```python
def test_report_complete_schedules_report_reload(qtbot, fake_service):
    page = ReportsPage(fake_service)
    calls = []
    page.reload = lambda: calls.append("reload")
    page._on_report_changed({"scene": "apm_new"})
    qtbot.wait(250)
    assert calls == ["reload"]
```

同时覆盖重复事件：

```python
def test_repeated_report_events_are_debounced(qtbot, fake_service):
    page = ReportsPage(fake_service)
    calls = []
    page.reload = lambda: calls.append("reload")
    page._on_report_changed({"scene": "a"})
    page._on_report_changed({"scene": "b"})
    qtbot.wait(250)
    assert calls == ["reload"]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `pytest tests/test_desktop_report_refresh.py -q`

Expected: FAIL，因为 `ReportsPage._on_report_changed` 和防抖 timer 尚不存在。

- [ ] **Step 3: 实现页面级防抖刷新**

在 `ReportsPage` 增加 `QTimer`、`reportChanged` 信号和方法：

```python
self._reload_timer = QTimer(self)
self._reload_timer.setSingleShot(True)
self._reload_timer.timeout.connect(self.reload)

reportChanged = Signal(object)


def _on_report_changed(self, payload=None):
    if self._closed or self._service_closed():
        return
    self.reportChanged.emit(payload or {})
    self.schedule_reload()


def schedule_reload(self, delay_ms=150):
    if self._closed or self._service_closed():
        return
    self._reload_timer.start(max(0, int(delay_ms)))
```

`_apply_reports()` 刷新前保存 `filter_edit.text()` 和 `table.selected_scene()`，刷新后重新应用筛选并尝试恢复相同场景；不能恢复时保留列表首项行为不变。不要重写 `reload()` 的 worker 逻辑。

- [ ] **Step 4: 在 MainWindow 连接 DesktopService 事件**

在 `_connect_pages()` 中连接 `self.service.eventReceived` 到 `_on_service_event`，实现：

```python
def _on_service_event(self, event):
    kind = getattr(event, "kind", None)
    payload = getattr(event, "payload", None)
    if isinstance(event, dict):
        kind = event.get("kind")
        payload = event.get("payload", event)
    if kind == "report_complete":
        self.reports_page._on_report_changed(payload)
        return
    if kind == "capture_progress" and isinstance(payload, dict):
        phase = payload.get("phase")
        action = str(payload.get("action", ""))
        if phase == "completed" and action in {"archived", "gpu_capture", "unified_capture"}:
            self.reports_page._on_report_changed(payload)
```

只转发报告归档完成事件；普通采样 metric 不得触发扫描。

- [ ] **Step 5: 增加服务关闭和竞态回归测试**

覆盖：关闭页面后事件不刷新；连续报告完成只产生一次 reload；旧 worker 结果不会覆盖新 worker 结果；刷新保留搜索词和当前场景。沿用 `tests/test_desktop_report_pages.py` 的 fake service/worker runner。

- [ ] **Step 6: 运行测试并提交**

Run: `pytest tests/test_desktop_report_refresh.py tests/test_desktop_report_pages.py -q`

Expected: PASS。

```bash
git add perfcattle/desktop/pages/reports_page.py perfcattle/desktop/main_window.py perfcattle/desktop/service.py tests/test_desktop_report_refresh.py tests/test_desktop_report_pages.py
git commit -m "fix: refresh desktop reports after capture completion"
```

---

## Task 2: 统一报告展示模型与类型判定（P0）

**可与 Task 1 并发；Task 3-5 依赖本任务接口。**

**Files:**
- Create: `perfcattle/report/presentation.py`
- Modify: `perfcattle/application/models.py:146-182`
- Modify: `perfcattle/application/service.py:2123-2254`（仅装配展示模型所需原始数据）
- Modify: `perfcattle/desktop/pages/reports_page.py`（类型/摘要列接入）
- Test: `tests/test_report_presentation.py`
- Test: `tests/test_application_service.py`

**Interfaces:**

```python
@dataclass(frozen=True)
class ReportPresentation:
    report_type: str
    health: str
    completeness: dict
    kpis: list[dict]
    charts: dict
    compositions: dict
    hotspots: list[dict]
    evidence: list[dict]
    recommendations: list[str]


def classify_report(report) -> str: ...
def build_presentation(report) -> ReportPresentation: ...
def report_completeness(report) -> dict: ...
def health_state(presentation_data) -> str: ...
```

- [ ] **Step 1: 写失败测试覆盖五种类型和不完整状态**

在 `tests/test_report_presentation.py` 使用最小 dict fixture：

```python
def test_classify_report_prioritizes_strict_unified_frame():
    report = {"captures": [
        {"kind": "unity_frame"},
        {"kind": "gpu", "complete": True},
        {"kind": "unified", "sync_status": "strict"},
    ]}
    assert classify_report(report) == "unified_frame"
```

另测 `gpu_frame`、`unity_frame`、`memory`、`performance`、无可读数据时 `incomplete`，以及缺失指标不生成 0。

- [ ] **Step 2: 运行失败测试**

Run: `pytest tests/test_report_presentation.py -q`

Expected: FAIL，因为展示模块不存在。

- [ ] **Step 3: 实现纯函数和 dataclass**

类型判定只读取 `metadata`、`result` 和 `captures`，优先级固定为 `unified_frame > gpu_frame > unity_frame > memory > performance > incomplete`。健康度根据慢帧/Jank、温度超阈、完整度和抓帧校验生成 `good/warning/critical/incomplete`；无法计算的指标用 `None` 和 `status="not_collected"` 表示。

实现普通性能的核心 KPI：duration、sample_count、coverage、fps_avg、fps_p1、jank_count、cpu_p95、gpu_p95、render_p95、memory_peak、memory_growth、thermal_peak。构成数据至少包含 CPU app/system、内存层、网络上下行、IO 读写；无数据时返回空列表并保留状态字段。

- [ ] **Step 4: 在 `ReportData` 兼容增加 presentation 字段**

给 `ReportData` 增加：

```python
presentation: dict = field(default_factory=dict)
```

`load_report()` 完成原有 logs/captures 装配后调用 `build_presentation(report_data.to_dict())`，将 `asdict()` 结果写入 `presentation`。异常只影响 presentation，不影响原报告加载。

- [ ] **Step 5: 为列表提供轻量摘要**

给 `ReportInfo` 增加兼容字段：`report_type`、`health`、`anomaly_count`、`completeness`、`summary`，`to_dict()` 继续可用。`list_reports()` 从已读 result 和 scene 目录派生这些字段，不重新加载完整日志。

- [ ] **Step 6: 运行服务和纯函数测试并提交**

Run: `pytest tests/test_report_presentation.py tests/test_application_service.py -q`

Expected: PASS。

```bash
git add perfcattle/report/presentation.py perfcattle/application/models.py perfcattle/application/service.py perfcattle/desktop/pages/reports_page.py tests/test_report_presentation.py tests/test_application_service.py
git commit -m "feat: add unified report presentation model"
```

---

## Task 3: 通用饼图、热点表与证据面板（P1）

**依赖 Task 2 的 `ReportPresentation`；饼图、热点表和证据面板可在本任务内部并发实现。**

**Files:**
- Create: `perfcattle/desktop/widgets/pie_chart.py`
- Create: `perfcattle/desktop/widgets/hotspot_table.py`
- Create: `perfcattle/desktop/widgets/report_evidence.py`
- Modify: `perfcattle/desktop/widgets/charts.py:124-240`
- Modify: `perfcattle/desktop/widgets/__init__.py`
- Create: `tests/test_desktop_report_widgets.py`

**Interfaces:**

```python
class PieChartWidget(QWidget):
    def set_data(self, items: list[dict]) -> None: ...
    def data(self) -> list[dict]: ...
    def set_title(self, text: str) -> None: ...
    categorySelected = Signal(str)

class HotspotTable(QTableWidget):
    def set_hotspots(self, hotspots: list[dict]) -> None: ...
    hotspotActivated = Signal(object)

class ReportEvidencePanel(QWidget):
    def set_evidence(self, evidence: list[dict]) -> None: ...
    evidenceActivated = Signal(object)
```

- [ ] **Step 1: 写失败测试**

测试饼图清洗空值、百分比总和、TopN+其他；热点表列和排序；证据面板仅展示存在的路径并发出 activation 信号。

```python
def test_pie_chart_groups_small_items_into_other(qtbot):
    widget = PieChartWidget()
    widget.set_data([
        {"label": "A", "value": 90},
        {"label": "B", "value": 5},
        {"label": "C", "value": 3},
        {"label": "D", "value": 2},
    ])
    assert widget.data()[-1]["label"] == "其他"
    assert sum(item["value"] for item in widget.data()) == 100
```

- [ ] **Step 2: 运行失败测试**

Run: `pytest tests/test_desktop_report_widgets.py -q`

Expected: FAIL，因为组件不存在。

- [ ] **Step 3: 实现 QPainter 饼图**

使用 Qt `QPainter.drawPie` 和中心文本绘制环图，数据使用 label/value/color/status；过滤非有限值和负数；无数据时绘制“未采集”。点击扇区时发出 `categorySelected(label)`，不引入第三方依赖。

- [ ] **Step 4: 实现热点表**

固定列为：时间、类型、实例、主指标、次指标、风险、证据、操作。`set_hotspots()` 清空并填充，保留原始 dict 到 `Qt.UserRole`；双击或回车发出 `hotspotActivated`。

- [ ] **Step 5: 实现证据面板**

按 evidence 的 `kind/label/path/available` 展示按钮；不存在文件显示禁用状态；点击发出原始 evidence dict，实际打开动作交给页面或 `file_actions`。

- [ ] **Step 6: 扩展折线图的参考线和异常点**

在 `LineChartWidget` 增加可选接口：

```python
def set_reference_lines(self, lines: list[dict]) -> None: ...
def set_annotations(self, points: list[dict]) -> None: ...
```

默认空列表不改变现有绘制；绘制参考线、异常点和 tooltip 文本，点击点通过 `pointActivated = Signal(object)` 发出点数据。

- [ ] **Step 7: 运行组件测试并提交**

Run: `pytest tests/test_desktop_report_widgets.py tests/test_live_charts.py -q`

Expected: PASS。

```bash
git add perfcattle/desktop/widgets/pie_chart.py perfcattle/desktop/widgets/hotspot_table.py perfcattle/desktop/widgets/report_evidence.py perfcattle/desktop/widgets/charts.py perfcattle/desktop/widgets/__init__.py tests/test_desktop_report_widgets.py
git commit -m "feat: add report visualization widgets"
```

---

## Task 4: 报告详情页按类型重构（P1）

**依赖 Task 2 和 Task 3。普通性能、内存、Unity/GPU/综合区域可以在同一页面内按纯数据函数并发准备，最后统一接入。**

**Files:**
- Modify: `perfcattle/desktop/pages/report_detail_page.py:69-430`
- Modify: `perfcattle/desktop/widgets/summary_strip.py:1-240`
- Modify: `perfcattle/desktop/series_data.py:12-221`
- Modify: `perfcattle/desktop/i18n_texts.py`
- Modify: `tests/test_desktop_report_pages.py:846-1004`
- Create: `tests/test_report_detail_presentation.py`

**Interfaces:**

```python
ReportDetailPage.set_report(report)
ReportDetailPage._build_presentation_sections(presentation)
ReportDetailPage._on_chart_point_activated(point)
ReportDetailPage._on_hotspot_activated(hotspot)
```

- [ ] **Step 1: 写失败测试验证类型布局和关键摘要**

构造五类最小 `ReportData`，断言 `set_report()` 后存在对应 section objectName 和关键 KPI：

```python
def test_performance_report_shows_fps_and_jank_sections(qtbot, page):
    page.set_report(performance_report())
    assert page.findChild(QWidget, "performanceKpiSection") is not None
    assert page.findChild(QWidget, "hotspotSection") is not None
```

另测 memory 具有 snapshot diff 区、unity/gpu 具有捕获 KPI、unified 具有 sync status、缺失数据显示未采集。

- [ ] **Step 2: 运行失败测试**

Run: `pytest tests/test_report_detail_presentation.py -q`

Expected: FAIL，因为新 section 和数据填充方法不存在。

- [ ] **Step 3: 在详情页增加统一页头和结论区**

在现有 `meta_label` 和 splitter 前加入：健康状态、完整度、结论摘要和报告类型标签。使用 `ReportPresentation` 的 `health`, `completeness`, `summary`，不在页面重复计算业务指标。

- [ ] **Step 4: 接入普通性能布局**

增加 KPI 网格：FPS 平均/P1%、Jank、CPU/GPU/Render P95、内存峰值、温度峰值。增加 FPS+参考线、CPU/GPU/Render、内存、温度四组趋势图；增加 CPU/内存/网络/IO 饼图；增加慢帧、Jank、内存增长和热降频热点表。

- [ ] **Step 5: 接入内存、Unity、GPU 和严格综合布局**

按 `report_type` 只显示适用 section：

- `memory`：PSS/Java/Native/Graphics/Unity KPI、内存分层饼图、快照趋势和增长热点；
- `unity_frame`：DrawCall/SetPass/Triangles/资源 KPI、事件类型饼图、最慢事件和截图；
- `gpu_frame`：GPU Frame/Vertex/Fragment/Compute/Bandwidth/VRAM/Overdraw KPI、阶段构成和 GPU 热点；
- `unified_frame`：Unity/GPU 双侧 KPI、严格校验状态、双侧证据和无法关联事件；
- `incomplete`：展示已有证据和缺失原因，不显示不适用图表。

- [ ] **Step 6: 接入图表、热点和证据联动**

图表点触发 `_on_chart_point_activated`，热点表触发 `_on_hotspot_activated`，统一更新当前时间定位、状态文案和 capture detail；证据按钮调用现有 `file_actions` 或打开默认系统程序。

- [ ] **Step 7: 保持现有报告功能**

确保 back、analyze、HTML export、打开目录、日志表、抓取列表和 `capture_detail` 继续工作。不要删除现有 splitter 中的日志和抓取明细，只在其上方增加摘要区域。

- [ ] **Step 8: 运行测试并提交**

Run: `pytest tests/test_report_detail_presentation.py tests/test_desktop_report_pages.py tests/test_gpu_desktop.py -q`

Expected: PASS。

```bash
git add perfcattle/desktop/pages/report_detail_page.py perfcattle/desktop/widgets/summary_strip.py perfcattle/desktop/series_data.py perfcattle/desktop/i18n_texts.py tests/test_report_detail_presentation.py tests/test_desktop_report_pages.py
git commit -m "feat: redesign desktop report detail views"
```

---

## Task 5: 报告列表摘要、类型筛选与卡片视图（P1）

**可与 Task 4 后半段并发，但依赖 Task 2。**

**Files:**
- Modify: `perfcattle/desktop/pages/reports_page.py`
- Modify: `perfcattle/desktop/widgets/report_table.py`
- Modify: `perfcattle/desktop/i18n_texts.py`
- Modify: `tests/test_desktop_report_pages.py`

**Interfaces:**

```python
ReportsPage.set_type_filter(report_type: str) -> None
ReportsPage.set_health_filter(health: str) -> None
ReportsPage.toggle_view(mode: str) -> None  # "table" | "card"
```

- [ ] **Step 1: 写失败测试**

增加类型、健康度筛选和新列断言：

```python
def test_reports_page_filters_by_report_type(qtbot, fake_service):
    page = ReportsPage(fake_service)
    page._apply_reports([
        {"scene": "a", "report_type": "performance", "health": "good"},
        {"scene": "b", "report_type": "gpu_frame", "health": "warning"},
    ])
    page.set_type_filter("gpu_frame")
    assert [row["scene"] for row in page.table.reports()] == ["b"]
```

- [ ] **Step 2: 运行失败测试**

Run: `pytest tests/test_desktop_report_pages.py -k "report_type or health or card" -q`

Expected: FAIL，因为筛选和视图切换尚不存在。

- [ ] **Step 3: 实现筛选状态和摘要列**

在页面保存 `report_type_filter`、`health_filter`，让 `_filtered_reports()` 同时应用关键词、类型、健康度；保留现有关键词行为。`ReportTable` 增加类型、健康度、异常数、完整度和 summary 列，保留原有 scene 双击打开行为。

- [ ] **Step 4: 实现卡片视图切换**

默认表格；卡片视图复用同一份 `_filtered_reports()`，每张卡显示类型、健康度、FPS P1%、CPU P95、内存峰值和异常数。卡片点击调用现有 `open_report(scene)`，不复制加载逻辑。

- [ ] **Step 5: 运行测试并提交**

Run: `pytest tests/test_desktop_report_pages.py -q`

Expected: PASS。

```bash
git add perfcattle/desktop/pages/reports_page.py perfcattle/desktop/widgets/report_table.py perfcattle/desktop/i18n_texts.py tests/test_desktop_report_pages.py
git commit -m "feat: add report type filters and summaries"
```

---

## Task 6: PK 与 2-8 份报告对比统一（P2）

**依赖 Task 2；可在 Task 4/5 完成后并发实现。**

**Files:**
- Modify: `perfcattle/desktop/pages/compare_page.py`
- Modify: `perfcattle/desktop/pages/analysis_page.py`
- Modify: `perfcattle/report/metric_catalog.py`
- Modify: `perfcattle/report/presentation.py`
- Create: `tests/test_desktop_report_compare_presentation.py`

**Interfaces:**

```python
def compare_kpis(reports, baseline_scene) -> list[dict]: ...
def compare_hotspots(reports, baseline_scene) -> list[dict]: ...
```

- [ ] **Step 1: 写失败测试**

覆盖基线、绝对差、百分比变化、改善/退化判断和缺失值：

```python
def test_compare_kpis_marks_memory_regression():
    rows = compare_kpis([
        report("base", memory_peak=100),
        report("new", memory_peak=125),
    ], baseline_scene="base")
    row = next(item for item in rows if item["metric"] == "memory_peak")
    assert row["delta"] == 25
    assert row["delta_percent"] == 25
    assert row["status"] == "regression"
```

- [ ] **Step 2: 运行失败测试**

Run: `pytest tests/test_desktop_report_compare_presentation.py -q`

Expected: FAIL，因为比较摘要函数不存在。

- [ ] **Step 3: 实现纯比较函数**

对数值 KPI 返回 baseline/current/delta/delta_percent/status/threshold；FPS、CPU、GPU、Render 等指标按方向标记改善或退化，内存、温度、Jank 采用相反方向；缺失数据返回 `status="not_available"`。

- [ ] **Step 4: 接入 ComparePage**

增加基线选择、KPI 差异卡、差异表和回归热点 TopN；保留现有 2-8 报告选择、趋势图、导出和同 app/platform 校验。PK 两报告流程调用同一比较函数，不再维护独立差异算法。

- [ ] **Step 5: 运行测试并提交**

Run: `pytest tests/test_desktop_report_compare_presentation.py tests/test_desktop_report_pages.py -q`

Expected: PASS。

```bash
git add perfcattle/desktop/pages/compare_page.py perfcattle/desktop/pages/analysis_page.py perfcattle/report/metric_catalog.py perfcattle/report/presentation.py tests/test_desktop_report_compare_presentation.py
git commit -m "feat: unify report comparison summaries"
```

---

## Task 7: 全量验证与回归

**依赖 Tasks 1-6。**

**Files:**
- Modify only if failures require narrow fixes in files listed above.
- Test: all existing report/desktop/GPU/unified capture tests.

- [ ] **Step 1: 运行刷新、模型和组件测试**

Run: `pytest tests/test_desktop_report_refresh.py tests/test_report_presentation.py tests/test_desktop_report_widgets.py tests/test_report_detail_presentation.py -q`

Expected: PASS。

- [ ] **Step 2: 运行已有桌面和报告回归**

Run: `pytest tests/test_desktop_report_pages.py tests/test_application_service.py tests/test_report_aggregator.py tests/test_report_manifest.py tests/test_report_quality.py tests/test_gpu_desktop.py tests/test_gpu_report_integration.py tests/test_unified_frames_report.py -q`

Expected: PASS。

- [ ] **Step 3: 运行全量测试**

Run: `pytest -q`

Expected: 全部通过；若环境缺少设备或平台依赖，只允许沿用仓库现有 skip 规则，并记录实际 skip/失败输出。

- [ ] **Step 4: 手工验证报告刷新**

启动桌面端，进入报告列表，开始并完成一次普通采集、一次 Unity/GPU/综合抓帧（环境支持时），确认不重启、不切页即可看到新报告；确认筛选、选中项、详情打开和导出仍然有效。

- [ ] **Step 5: 检查工作树并提交必要的窄修复**

Run: `git status --short`

Expected: 只有计划内变更；不要提交生成的报告、截图、日志或缓存文件。

---

## 并发执行建议

1. **并发批次 A：** Task 1（刷新链路）与 Task 2（展示模型）由两个独立 worker 同时实现。
2. **并发批次 B：** Task 3 的饼图、热点表、证据面板可拆成三个独立 worker；Task 5 列表筛选可与 Task 4 的详情布局准备并发，但两者都要在 Task 2 接口稳定后开始。
3. **并发批次 C：** Task 6 对比功能在 Task 2 完成后可独立开发；Task 4 只依赖 Task 2/3，不依赖 Task 5。
4. 每批次合并前先运行对应测试；合并顺序为 Task 2 → Task 1 → Task 3/5/6 → Task 4 → Task 7，以便页面消费稳定接口。

## 计划自检

- 设计文档中的刷新链路对应 Task 1；
- 统一展示模型、五种报告类型和缺失状态对应 Task 2；
- KPI、饼图、趋势图、热点、证据对应 Tasks 3-4；
- 列表类型筛选、摘要和卡片视图对应 Task 5；
- PK/多报告基线差异和回归热点对应 Task 6；
- 测试策略和全量验证对应 Task 7；
- 未使用 TBD、TODO 或“适当处理”等未定义步骤；
- 所有任务给出文件、接口、失败测试、命令、预期结果和提交点。
