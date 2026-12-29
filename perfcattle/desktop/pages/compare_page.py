"""Compare page: cross-scene metric summary table and multi-series chart."""
from __future__ import annotations

from logzero import logger
from PySide6.QtCore import QThreadPool, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop import i18n, icons
from perfcattle.desktop.model_utils import field as _field
from perfcattle.desktop.series_data import (
    METRIC_SPECS,
    extract_metric,
    format_compare_delta,
    format_compare_value,
    format_number,
    metric_spec,
    metric_title,
    series_stats,
)
from perfcattle.desktop.theme import (
    COLORS,
    Card,
    PageHeader,
    set_status_pill,
    set_variant,
    status_state,
)
from perfcattle.desktop.widgets.charts import LineChartWidget
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.workers import ServiceWorker, format_exception
from perfcattle.report.presentation import compare_hotspots, compare_kpis

_STATUS_LABELS = {
    "improvement": "改善",
    "regression": "退化",
    "unchanged": "未变化",
    "changed": "变化",
    "not_available": "未采集",
}
_STATUS_COLORS = {
    "improvement": COLORS["success"],
    "regression": COLORS["danger"],
    "unchanged": COLORS["muted"],
    "changed": COLORS["primary"],
    "not_available": COLORS["subtle"],
}
_HOTSPOT_TYPE_LABELS = {
    "slow_frame": "低帧率帧",
    "jank": "Jank",
    "thermal": "温度",
    "report": "报告状态",
    "memory_growth": "内存增长",
    "memory": "内存",
    "gpu": "GPU",
    "unity": "Unity",
    "frame": "帧",
    "event": "事件",
    "capture": "捕获",
    "anomaly": "异常",
}
_RISK_LABELS = {
    "critical": "严重",
    "warning": "警告",
    "info": "提示",
    "good": "正常",
    "ok": "正常",
}


def _report_app_platform(report):
    for name in ("metadata", "result"):
        source = _field(report, name, {}) or {}
        if not isinstance(source, dict):
            continue
        app = str(source.get("app") or "").strip()
        platform = str(source.get("platform") or "").strip()
        if app or platform:
            return app, platform
    return "", ""


def _with_scene(report, scene):
    if isinstance(report, dict):
        if str(report.get("scene") or "") == scene:
            return report
        copy = dict(report)
        copy["scene"] = scene
        return copy
    if str(getattr(report, "scene", "") or "") == scene:
        return report
    to_dict = getattr(report, "to_dict", None)
    if callable(to_dict):
        try:
            data = dict(to_dict())
            data["scene"] = scene
            return data
        except Exception:
            pass
    presentation = getattr(report, "presentation", None)
    if presentation:
        return {"scene": scene, "presentation": presentation}
    return {"scene": scene}


def _compare_worker_task(cleaned, service, token, preferred_baseline):
    """Worker-side report loading, validation and comparison computation."""
    try:
        reports = {}
        errors = {}
        for scene in cleaned:
            try:
                reports[scene] = service.load_report(scene)
            except Exception as exc:
                errors[scene] = format_exception(exc)
        valid_reports = {}
        mismatched = set()
        reference = None
        for scene in cleaned:
            report = reports.get(scene)
            if report is None:
                continue
            app, platform = _report_app_platform(report)
            if reference is None and (app or platform):
                reference = (app, platform)
            if reference is not None:
                ref_app, ref_platform = reference
                if (
                    ref_app and app and app != ref_app
                ) or (
                    ref_platform and platform and platform != ref_platform
                ):
                    errors[scene] = "应用或平台不一致，已跳过"
                    mismatched.add(scene)
                    continue
            valid_reports[scene] = report
        valid_scenes = [
            scene for scene in cleaned if scene in valid_reports
        ]
        baseline_scene = (
            preferred_baseline
            if preferred_baseline and preferred_baseline in valid_scenes
            else (valid_scenes[0] if valid_scenes else "")
        )
        entries = [
            (scene, _with_scene(valid_reports[scene], scene))
            for scene in valid_scenes
        ]
        diff_rows = []
        hotspot_rows = []
        cache_key = None
        if baseline_scene:
            diff_rows = compare_kpis(entries, baseline_scene)
            hotspot_rows = compare_hotspots(entries, baseline_scene)
            cache_key = (
                tuple(scene for scene, _report in entries),
                baseline_scene,
            )
        return token, True, {
            "scenes": list(cleaned),
            "reports": reports,
            "errors": errors,
            "mismatched": sorted(mismatched),
            "valid_reports": valid_reports,
            "valid_scenes": valid_scenes,
            "preferred": preferred_baseline,
            "baseline": baseline_scene,
            "diff_rows": diff_rows,
            "hotspot_rows": hotspot_rows,
            "cache_key": cache_key,
        }
    except Exception as exc:
        return token, False, format_exception(exc)


class _DiffCard(QFrame):
    """Compact KPI diff tile with a plain-text summary for tests/a11y."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._labels = []

    def add_label(self, text, role=None, style=""):
        label = QLabel(str(text), self)
        if role:
            label.setProperty("role", role)
        if style:
            label.setStyleSheet(style)
        self._labels.append(label)
        return label

    def text(self):
        return "\n".join(label.text() for label in self._labels)


class ComparePage(QWidget):
    """Compare 2-8 archived reports on one metric."""

    compared = Signal(object)

    def __init__(self, service, parent=None, worker_runner=None, log_panel=None):
        super().__init__(parent)
        self.setObjectName("comparePage")
        self._service = service
        self._worker_runner = worker_runner
        self._workers = set()
        self._log_panel = log_panel
        self._closed = False
        self._loaded = False
        self._syncing = False
        self._list_seq = 0
        self._compare_seq = 0
        self._list_token = None
        self._compare_token = None
        self.reports = []
        self._compare_scenes = []
        self._reports = {}
        self._errors = {}
        self._pending_baseline = None
        self.stats = {}
        self.comparable = []
        self.diff_rows = []
        self.kpi_diff_rows = []
        self.hotspot_rows = []
        self.regression_hotspot_rows = []
        self.not_available_hotspot_rows = []
        self.hotspot_display_rows = []
        self.kpi_diff_cards = []
        self.diff_cards = []
        self._comparison_cache = {}
        self._pending_comparison_key = None
        self.HOTSPOT_TOP_N = 10
        self.DIFF_CARD_LIMIT = 12

        self._build_ui()
        self._connect_controls()
        self._set_status("就绪")

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(12)

        header = PageHeader(
            "对比",
            "选择 2-8 个归档报告，在同一指标下对比趋势与统计",
            self,
        )
        self.status_label = QLabel("就绪", header)
        self.status_label.setObjectName("compareStatusLabel")
        set_status_pill(self.status_label, "就绪", "idle")
        header.actions.addWidget(self.status_label)
        root.addWidget(header)

        toolbar_card = Card(self, margins=(12, 9, 12, 9), spacing=0)
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)
        self.reload_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15), "刷新", toolbar_card
        )
        self.reload_button.setObjectName("compareReloadButton")
        toolbar.addWidget(self.reload_button)
        toolbar.addSpacing(8)
        metric_label = QLabel("指标", toolbar_card)
        metric_label.setProperty("role", "fieldLabel")
        toolbar.addWidget(metric_label)
        self.metric_combo = QComboBox(toolbar_card)
        self.metric_combo.setObjectName("compareMetricCombo")
        self.metric_combo.setMinimumWidth(200)
        for key, title, unit in METRIC_SPECS:
            title_text = i18n.translate_text(title)
            label = (
                "{} ({})".format(title_text, unit)
                if unit
                else title_text
            )
            self.metric_combo.addItem(label, key)
        toolbar.addWidget(self.metric_combo)
        toolbar.addSpacing(8)
        baseline_label = QLabel("基线", toolbar_card)
        baseline_label.setProperty("role", "fieldLabel")
        toolbar.addWidget(baseline_label)
        self.baseline_combo = QComboBox(toolbar_card)
        self.baseline_combo.setObjectName("compareBaselineCombo")
        self.baseline_combo.setMinimumWidth(160)
        self.baseline_combo.setEnabled(False)
        toolbar.addWidget(self.baseline_combo)
        self.baseline_selector = self.baseline_combo
        self.compare_button = QPushButton(
            icons.icon("compare", "#ffffff", 15), "对比", toolbar_card
        )
        self.compare_button.setObjectName("compareButton")
        set_variant(self.compare_button, "primary")
        toolbar.addWidget(self.compare_button)
        toolbar.addStretch(1)
        hint = QLabel("勾选报告后点击“对比”", toolbar_card)
        hint.setProperty("role", "sectionSubtitle")
        toolbar.addWidget(hint)
        toolbar_card.layout().addLayout(toolbar)
        root.addWidget(toolbar_card)

        self.diff_cards_card = Card(self, margins=(12, 8, 12, 8), spacing=6)
        diff_header = QHBoxLayout()
        diff_header.setContentsMargins(0, 0, 0, 0)
        diff_header.setSpacing(8)
        diff_title = QLabel("KPI 差异", self.diff_cards_card)
        diff_title.setProperty("role", "sectionTitle")
        self.diff_cards_hint = QLabel(
            "对比后显示 KPI 差异", self.diff_cards_card
        )
        self.diff_cards_hint.setProperty("role", "sectionSubtitle")
        diff_header.addWidget(diff_title)
        diff_header.addStretch(1)
        diff_header.addWidget(self.diff_cards_hint)
        self.diff_cards_card.layout().addLayout(diff_header)
        self.diff_cards_scroll = QScrollArea(self.diff_cards_card)
        self.diff_cards_scroll.setObjectName("compareDiffCardsScroll")
        self.diff_cards_scroll.setWidgetResizable(True)
        self.diff_cards_scroll.setFrameShape(QFrame.NoFrame)
        self.diff_cards_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.diff_cards_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.diff_cards_scroll.setMinimumHeight(96)
        self.diff_cards_scroll.setMaximumHeight(120)
        self.diff_cards_widget = QWidget(self.diff_cards_scroll)
        self.diff_cards_widget.setObjectName("compareDiffCards")
        self.diff_cards_layout = QHBoxLayout(self.diff_cards_widget)
        self.diff_cards_layout.setContentsMargins(0, 0, 0, 0)
        self.diff_cards_layout.setSpacing(8)
        self.diff_cards_layout.addWidget(
            QLabel("对比后显示 KPI 差异", self.diff_cards_widget)
        )
        self.diff_cards_scroll.setWidget(self.diff_cards_widget)
        self.diff_cards_card.layout().addWidget(self.diff_cards_scroll)
        root.addWidget(self.diff_cards_card)

        splitter = QSplitter(Qt.Horizontal, self)
        left_card = Card(splitter, margins=(12, 10, 12, 12), spacing=8)
        left_header = QHBoxLayout()
        left_header.setContentsMargins(0, 0, 0, 0)
        left_header.setSpacing(6)
        left_title = QLabel("选择报告 (2-8)", left_card)
        left_title.setProperty("role", "sectionTitle")
        self.select_all_button = QPushButton("全选", left_card)
        self.select_all_button.setObjectName("compareSelectAllButton")
        set_variant(self.select_all_button, "link")
        self.clear_selection_button = QPushButton("清空", left_card)
        self.clear_selection_button.setObjectName("compareClearSelectionButton")
        set_variant(self.clear_selection_button, "link")
        left_header.addWidget(left_title)
        left_header.addStretch(1)
        left_header.addWidget(self.select_all_button)
        left_header.addWidget(self.clear_selection_button)
        left_card.layout().addLayout(left_header)
        self.report_list = QListWidget(left_card)
        self.report_list.setObjectName("compareReportList")
        self.report_list.setAlternatingRowColors(True)
        self.report_list.setWordWrap(True)
        self.report_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        left_card.layout().addWidget(self.report_list, 1)
        self.comparable_label = QLabel("可比指标: --", left_card)
        self.comparable_label.setObjectName("compareComparableLabel")
        self.comparable_label.setProperty("role", "sectionSubtitle")
        self.comparable_label.setWordWrap(True)
        left_card.layout().addWidget(self.comparable_label)

        right = QWidget(splitter)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(12)
        self.chart = LineChartWidget(right)
        self.chart.setObjectName("compareChart")
        self.chart.set_x_label("时间 (s)")
        right_layout.addWidget(self.chart, 3)

        self.detail_tabs = QTabWidget(right)
        self.detail_tabs.setObjectName("compareDetailTabs")

        table_card = Card(self.detail_tabs, margins=(12, 10, 12, 12), spacing=8)
        table_title = QLabel("统计汇总", table_card)
        table_title.setProperty("role", "sectionTitle")
        table_card.layout().addWidget(table_title)
        self.table = QTableWidget(0, 7, table_card)
        self.table.setObjectName("compareSummaryTable")
        self.table.setHorizontalHeaderLabels(
            ["场景", "曲线", "点数", "最小", "最大", "平均", "最新"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        table_card.layout().addWidget(self.table, 1)
        self.detail_tabs.addTab(table_card, "统计汇总")

        diff_tab = Card(self.detail_tabs, margins=(12, 10, 12, 12), spacing=8)
        diff_tab_title = QLabel("差异表", diff_tab)
        diff_tab_title.setProperty("role", "sectionTitle")
        diff_tab.layout().addWidget(diff_tab_title)
        self.diff_table = QTableWidget(0, 8, diff_tab)
        self.diff_table.setObjectName("compareDiffTable")
        self.diff_table.setHorizontalHeaderLabels(
            ["场景", "指标", "基线", "当前", "差值", "变化%", "状态", "阈值"]
        )
        self.diff_table.verticalHeader().setVisible(False)
        self.diff_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.diff_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.diff_table.setAlternatingRowColors(True)
        self.diff_table.horizontalHeader().setStretchLastSection(True)
        diff_tab.layout().addWidget(self.diff_table, 1)
        self.diff_table_tab = diff_tab
        self.kpi_diff_table = self.diff_table
        self.detail_tabs.addTab(diff_tab, "KPI 差异")

        hotspot_tab = Card(self.detail_tabs, margins=(12, 10, 12, 12), spacing=8)
        hotspot_header = QHBoxLayout()
        hotspot_header.setContentsMargins(0, 0, 0, 0)
        hotspot_header.setSpacing(8)
        hotspot_title = QLabel("回归热点 TopN", hotspot_tab)
        hotspot_title.setProperty("role", "sectionTitle")
        self.hotspot_summary_label = QLabel("暂无回归热点", hotspot_tab)
        self.hotspot_summary_label.setProperty("role", "sectionSubtitle")
        hotspot_header.addWidget(hotspot_title)
        hotspot_header.addStretch(1)
        hotspot_header.addWidget(self.hotspot_summary_label)
        hotspot_tab.layout().addLayout(hotspot_header)
        self.hotspot_table = QTableWidget(0, 8, hotspot_tab)
        self.hotspot_table.setObjectName("compareHotspotTable")
        self.hotspot_table.setHorizontalHeaderLabels(
            ["场景", "类型", "实例", "基线", "当前", "状态", "风险", "分数"]
        )
        self.hotspot_table.verticalHeader().setVisible(False)
        self.hotspot_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.hotspot_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.hotspot_table.setAlternatingRowColors(True)
        self.hotspot_table.horizontalHeader().setStretchLastSection(True)
        hotspot_tab.layout().addWidget(self.hotspot_table, 1)
        self.hotspot_table_tab = hotspot_tab
        self.hotspots_table = self.hotspot_table
        self.regression_hotspots_table = self.hotspot_table
        self.detail_tabs.addTab(hotspot_tab, "回归热点 TopN")
        right_layout.addWidget(self.detail_tabs, 2)

        splitter.addWidget(left_card)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 4)
        splitter.setSizes([300, 900])
        root.addWidget(splitter, 5)

        self.log_panel = (
            self._log_panel if self._log_panel is not None else LogPanel(self)
        )
        self.log_panel.setMinimumHeight(130)
        root.addWidget(self.log_panel, 1)

    def _connect_controls(self):
        self.reload_button.clicked.connect(self.reload)
        self.compare_button.clicked.connect(lambda: self.compare())
        self.metric_combo.currentIndexChanged.connect(self._on_metric_changed)
        self.report_list.itemChanged.connect(self._on_item_changed)
        self.baseline_combo.currentIndexChanged.connect(
            self._on_baseline_changed
        )
        self.select_all_button.clicked.connect(self._select_all_reports)
        self.clear_selection_button.clicked.connect(
            self._clear_report_selection
        )

    def _select_all_reports(self):
        limit = 8
        checked = 0
        self._syncing = True
        self.report_list.blockSignals(True)
        try:
            for row in range(self.report_list.count()):
                item = self.report_list.item(row)
                if item is None:
                    continue
                if checked < limit:
                    item.setCheckState(Qt.Checked)
                    checked += 1
                else:
                    item.setCheckState(Qt.Unchecked)
        finally:
            self.report_list.blockSignals(False)
            self._syncing = False
        total = self.report_list.count()
        if total > limit:
            message = "最多选择 {} 个报告，已选择前 {} 个".format(
                limit, checked
            )
            self._set_status("最多选择 8 个报告")
            self._log(message)
        else:
            self._set_status("已选择 {} 个报告".format(checked))

    def _clear_report_selection(self):
        self.set_scene_selection([])
        self._set_status("已清空选择")

    # ---------------------------------------------------------------- helpers

    def _set_status(self, text):
        text = str(text)
        set_status_pill(self.status_label, text, status_state(text))

    def _log(self, message):
        self.log_panel.append(i18n.translate_text(str(message)))

    def _pool(self):
        pool = getattr(self._service, "worker_pool", None)
        if pool is None:
            pool = QThreadPool.globalInstance()
        return pool

    def _service_closed(self):
        try:
            closed = getattr(self._service, "is_closed", False)
            if callable(closed):
                closed = closed()
            return bool(closed)
        except Exception:
            return False

    def _reject_if_closed(self):
        if self._closed or self._service_closed():
            self._set_status("服务已关闭")
            self._log("服务已关闭，无法执行操作")
            return True
        return False

    def _run_worker(self, fn, args=(), kwargs=None, *, on_result=None, on_error=None):
        if self._closed or self._service_closed():
            return None
        if self._worker_runner is not None:
            try:
                return self._worker_runner(
                    fn, on_result=on_result, on_error=on_error
                )
            except Exception:
                logger.exception("worker runner failed")
                return None
        worker = ServiceWorker(fn, *(args or ()), **(kwargs or {}))
        try:
            worker.signals.worker = worker
        except Exception:
            pass
        if on_result is not None:
            worker.signals.result.connect(on_result)
        if on_error is not None:
            worker.signals.error.connect(on_error)
        worker.signals.finished.connect(self._on_worker_finished)
        self._workers.add(worker)
        self._pool().start(worker)
        return worker

    def _on_worker_finished(self):
        sender = self.sender()
        worker = getattr(sender, "worker", None)
        if worker is None and sender is not None:
            for item in list(self._workers):
                if item.signals is sender:
                    worker = item
                    break
        if worker is not None:
            self._workers.discard(worker)

    # ---------------------------------------------------------------- public

    def ensure_loaded(self):
        if not self._loaded:
            self._loaded = True
            self.reload()

    def reload(self):
        """Fetch available reports into the checkable list."""
        if self._reject_if_closed():
            return
        self._list_seq += 1
        token = (self._list_seq,)
        self._list_token = token
        service = self._service
        self._set_status("正在加载报告列表…")
        self._log("刷新报告列表…")

        def task():
            try:
                return token, True, service.list_reports()
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_reports_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_reports_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._list_token:
            return
        if not ok:
            self._set_status("加载报告列表失败")
            self._log("[错误] 加载报告列表失败: {}".format(payload))
            return
        reports = list(payload or [])
        self.reports = reports
        self._populate_report_list(reports)
        if reports:
            self._set_status("共 {} 个报告".format(len(reports)))
            self._log("已加载 {} 个报告".format(len(reports)))
        else:
            self._set_status("暂无报告")
            self._log("暂无报告")

    def _populate_report_list(self, reports):
        checked = set(self._selected_scenes())
        self._syncing = True
        self.report_list.blockSignals(True)
        try:
            self.report_list.clear()
            for info in reports:
                scene = str(_field(info, "scene", "") or "")
                if not scene:
                    continue
                app = str(_field(info, "app", "") or "")
                platform = str(_field(info, "platform", "") or "")
                ctime = str(_field(info, "ctime", "") or "")
                parts = [scene]
                if app:
                    parts.append(app)
                if platform:
                    parts.append(platform)
                if ctime:
                    parts.append(ctime)
                item = QListWidgetItem(" · ".join(parts))
                item.setData(Qt.UserRole, scene)
                item.setFlags(
                    Qt.ItemIsUserCheckable
                    | Qt.ItemIsEnabled
                    | Qt.ItemIsSelectable
                )
                item.setCheckState(
                    Qt.Checked if scene in checked else Qt.Unchecked
                )
                self.report_list.addItem(item)
        finally:
            self.report_list.blockSignals(False)
            self._syncing = False

    def _selected_scenes(self):
        scenes = []
        for row in range(self.report_list.count()):
            item = self.report_list.item(row)
            if item is not None and item.checkState() == Qt.Checked:
                scene = item.data(Qt.UserRole)
                if scene:
                    scenes.append(str(scene))
        return scenes

    def set_scene_selection(self, scenes):
        wanted = {str(scene) for scene in (scenes or [])}
        self._syncing = True
        self.report_list.blockSignals(True)
        try:
            for row in range(self.report_list.count()):
                item = self.report_list.item(row)
                if item is None:
                    continue
                scene = str(item.data(Qt.UserRole) or "")
                item.setCheckState(
                    Qt.Checked if scene in wanted else Qt.Unchecked
                )
        finally:
            self.report_list.blockSignals(False)
            self._syncing = False

    def _on_item_changed(self, _item):
        if self._syncing:
            return
        scenes = self._selected_scenes()
        if len(scenes) > 8:
            self._syncing = True
            self.report_list.blockSignals(True)
            try:
                for row in range(self.report_list.count() - 1, -1, -1):
                    item = self.report_list.item(row)
                    if item is not None and item.checkState() == Qt.Checked:
                        scene = str(item.data(Qt.UserRole) or "")
                        if scene not in scenes[:8]:
                            item.setCheckState(Qt.Unchecked)
            finally:
                self.report_list.blockSignals(False)
                self._syncing = False
            self._set_status("最多选择 8 个报告")
            self._log("最多选择 8 个报告")

    def current_metric_key(self):
        key = self.metric_combo.currentData()
        if key:
            return str(key)
        return str(self.metric_combo.currentText() or "")

    def baseline_scene(self):
        data = self.baseline_combo.currentData()
        if data:
            return str(data)
        text = self.baseline_combo.currentText().strip()
        return text or None

    def set_baseline(self, scene):
        scene = str(scene or "").strip()
        if not scene:
            return False
        index = self.baseline_combo.findData(scene)
        if index < 0:
            self._log("[错误] 基线报告不存在: {}".format(scene))
            return False
        if index == self.baseline_combo.currentIndex():
            self._request_comparison_for_baseline()
        else:
            self.baseline_combo.setCurrentIndex(index)
        return True

    def _populate_baseline_combo(self, scenes, preferred=None):
        previous = preferred or self.baseline_scene()
        self._syncing = True
        self.baseline_combo.blockSignals(True)
        try:
            self.baseline_combo.clear()
            for scene in scenes:
                self.baseline_combo.addItem(str(scene), str(scene))
            if self.baseline_combo.count():
                index = (
                    self.baseline_combo.findData(previous)
                    if previous
                    else -1
                )
                self.baseline_combo.setCurrentIndex(
                    index if index >= 0 else 0
                )
            self.baseline_combo.setEnabled(self.baseline_combo.count() > 0)
        finally:
            self.baseline_combo.blockSignals(False)
            self._syncing = False

    def _on_baseline_changed(self, _index):
        if self._syncing or self._closed:
            return
        if self._reports:
            self._request_comparison_for_baseline()

    def _clear_comparison_view(self):
        self.diff_rows = []
        self.kpi_diff_rows = []
        self.hotspot_rows = []
        self.regression_hotspot_rows = []
        self.not_available_hotspot_rows = []
        self.hotspot_display_rows = []
        self._render_diff_cards([])
        self._render_diff_table([])
        self._render_hotspot_table([])

    def _request_comparison_for_baseline(self):
        if self._closed or self._service_closed():
            self._set_status("服务已关闭")
            return
        baseline = self.baseline_scene()
        if not baseline or not self._reports:
            self._clear_comparison_view()
            return
        entries = self._comparison_entries()
        if not entries:
            self._clear_comparison_view()
            return
        cache_key = (
            tuple(scene for scene, _report in entries),
            baseline,
        )
        if cache_key in self._comparison_cache:
            self._render_comparison()
            return
        if (
            self._pending_comparison_key == cache_key
            and self._compare_token is not None
        ):
            return
        self._compare_seq += 1
        token = (self._compare_seq,)
        self._compare_token = token
        self._pending_comparison_key = cache_key

        def task():
            try:
                return token, True, {
                    "baseline": baseline,
                    "cache_key": cache_key,
                    "diff_rows": compare_kpis(entries, baseline),
                    "hotspot_rows": compare_hotspots(entries, baseline),
                }
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(
            task, on_result=self._on_baseline_comparison_result
        )
        if worker is None:
            self._pending_comparison_key = None
            if self._closed or self._service_closed():
                self._set_status("服务已关闭")
                self._log("服务已关闭，无法执行对比")
            else:
                self._set_status("对比失败")
                self._log("[错误] 对比失败")
            return

    def _on_baseline_comparison_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._compare_token:
            return
        self._pending_comparison_key = None
        if not ok:
            self._set_status("对比失败")
            self._log("[错误] 对比失败: {}".format(payload))
            return
        baseline = payload.get("baseline")
        cache_key = payload.get("cache_key")
        if cache_key is not None:
            self._comparison_cache[cache_key] = (
                list(payload.get("diff_rows") or []),
                list(payload.get("hotspot_rows") or []),
            )
        if self.baseline_scene() == baseline:
            self._render_comparison()

    def compare(self, scenes=None, metric=None, baseline=None):
        """Load ``scenes`` and compare them on the selected metric."""
        if self._reject_if_closed():
            return
        if scenes is None:
            scenes = self._selected_scenes()
        cleaned = []
        for scene in scenes or []:
            text = str(scene or "").strip()
            if text and text not in cleaned:
                cleaned.append(text)
        if len(cleaned) < 2 or len(cleaned) > 8:
            message = "请选择 2-8 个报告进行对比"
            self._pending_baseline = None
            self._set_status(message)
            self._log("[错误] {}".format(message))
            return
        if metric is not None:
            index = self.metric_combo.findData(str(metric))
            if index >= 0:
                self._syncing = True
                try:
                    self.metric_combo.setCurrentIndex(index)
                finally:
                    self._syncing = False
        if baseline is not None:
            self._pending_baseline = str(baseline).strip() or None
        preferred_baseline = (
            self._pending_baseline
            if self._pending_baseline is not None
            else self.baseline_scene()
        )
        self._compare_seq += 1
        token = (self._compare_seq,)
        self._compare_token = token
        service = self._service
        self._set_status("正在对比 {} 个报告…".format(len(cleaned)))
        self._log("开始对比: {}".format(", ".join(cleaned)))

        def task():
            return _compare_worker_task(
                cleaned, service, token, preferred_baseline
            )

        worker = self._run_worker(task, on_result=self._on_compare_result)
        if worker is None:
            self._pending_baseline = None
            if self._closed or self._service_closed():
                self._set_status("服务已关闭")
                self._log("服务已关闭，无法执行对比")
            else:
                self._set_status("对比失败")
                self._log("[错误] 对比失败")
            return

    def _on_compare_result(self, outcome):
        if self._closed:
            self._pending_baseline = None
            return
        token, ok, payload = outcome
        if token != self._compare_token:
            return
        if not ok:
            self._pending_baseline = None
            self._set_status("对比失败")
            self._log("[错误] 对比失败: {}".format(payload))
            return
        result = payload if isinstance(payload, dict) else {}
        scenes = list(result.get("scenes") or [])
        reports = result.get("reports") or {}
        errors = dict(result.get("errors") or {})
        mismatched = set(result.get("mismatched") or [])
        valid_reports = dict(result.get("valid_reports") or {})
        if not result:
            scenes, reports, errors = payload
            errors = dict(errors)
            valid_reports = {}
            mismatched = set()
            reference = None
            for scene in scenes:
                report = reports.get(scene)
                if report is None:
                    continue
                app, platform = _report_app_platform(report)
                if reference is None and (app or platform):
                    reference = (app, platform)
                if reference is not None:
                    ref_app, ref_platform = reference
                    if (
                        ref_app and app and app != ref_app
                    ) or (
                        ref_platform and platform and platform != ref_platform
                    ):
                        errors[scene] = "应用或平台不一致，已跳过"
                        mismatched.add(scene)
                        continue
                valid_reports[scene] = report
        self._compare_scenes = scenes
        self._reports = valid_reports
        self._errors = errors
        self._comparison_cache = {}
        self._pending_comparison_key = None
        for scene in scenes:
            message = errors.get(scene)
            if message:
                if scene in mismatched:
                    self._log("[错误] 报告 {} {}".format(scene, message))
                else:
                    self._log("[错误] 场景 {} 加载失败: {}".format(scene, message))
        valid_scenes = [
            scene for scene in scenes if scene in self._reports
        ]
        preferred = result.get("preferred") or self._pending_baseline
        self._pending_baseline = None
        if preferred and preferred not in valid_scenes:
            self._log("[错误] 基线报告不存在: {}".format(preferred))
        if result.get("cache_key") is not None:
            self._comparison_cache[result["cache_key"]] = (
                list(result.get("diff_rows") or []),
                list(result.get("hotspot_rows") or []),
            )
        self._populate_baseline_combo(valid_scenes, preferred=preferred)
        self._update_comparable()
        self._render_compare()
        valid = valid_scenes
        if errors:
            self._set_status(
                "已对比 {} 个报告，{} 个失败".format(len(valid), len(errors))
            )
        else:
            self._set_status("已对比 {} 个报告".format(len(valid)))
        self.compared.emit(valid)

    def _update_comparable(self):
        comparable = []
        for key, _title, _unit in METRIC_SPECS:
            count = 0
            for scene in self._compare_scenes:
                report = self._reports.get(scene)
                if report is None:
                    continue
                logs = _field(report, "logs", {}) or {}
                if extract_metric(logs, key):
                    count += 1
            if count >= 2:
                comparable.append(key)
        self.comparable = comparable
        if comparable:
            self.comparable_label.setText(
                "可比指标: {}".format(
                    ", ".join(metric_title(key) for key in comparable)
                )
            )
        else:
            self.comparable_label.setText("无可比指标")

    def _on_metric_changed(self, _index):
        if self._syncing or self._closed:
            return
        if self._reports:
            self._render_compare()

    def retranslate(self):
        if self._reports:
            self._render_compare()

    def _render_compare(self):
        key = self.current_metric_key()
        _key, title, unit = metric_spec(key)
        chart_series = []
        rows = []
        stats_map = {}
        for scene in self._compare_scenes:
            report = self._reports.get(scene)
            if report is None:
                continue
            logs = _field(report, "logs", {}) or {}
            scene_series = extract_metric(logs, key)
            for label, points in scene_series:
                if not points:
                    continue
                series_name = (
                    scene if len(scene_series) == 1 else "{} · {}".format(scene, label)
                )
                stats = series_stats(points)
                chart_series.append((series_name, points))
                stats_map[series_name] = stats
                rows.append(
                    [
                        scene,
                        i18n.translate_text(label),
                        str(stats["count"]),
                        format_number(stats["min"]),
                        format_number(stats["max"]),
                        format_number(stats["avg"]),
                        format_number(stats["latest"]),
                    ]
                )
        if not chart_series and self.comparable:
            # Default to the first metric every scene shares.
            alternative = self.comparable[0]
            if alternative != key:
                self._syncing = True
                try:
                    index = self.metric_combo.findData(alternative)
                    if index >= 0:
                        self.metric_combo.setCurrentIndex(index)
                finally:
                    self._syncing = False
                self._render_compare()
                return

        self.stats = stats_map
        title_text = i18n.translate_text(title)
        self.chart.set_title(
            i18n.translate_text("对比 · {}".format(title_text))
        )
        self.chart.set_x_label("时间 (s)")
        self.chart.set_y_label(unit or title_text)
        self.chart.set_series(chart_series)
        self.table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            for column, value in enumerate(row):
                self.table.setItem(row_index, column, QTableWidgetItem(value))
        self.table.resizeColumnsToContents()
        if not chart_series:
            self._set_status("无可用数据")
        self._render_comparison()

    # ---------------------------------------------------------- comparison

    def _comparison_entries(self):
        entries = []
        for scene in self._compare_scenes:
            report = self._reports.get(scene)
            if report is None:
                continue
            entries.append((scene, _with_scene(report, scene)))
        return entries

    def _format_kpi_value(self, value, unit=""):
        text = format_compare_value(value, unit)
        if text is None:
            return i18n.translate_text("未采集")
        return i18n.translate_text(text)

    def _format_delta_value(self, value, unit=""):
        text = format_compare_delta(value, unit)
        if text is None:
            return i18n.translate_text("未采集")
        return i18n.translate_text(text)

    def _format_percent(self, value):
        if value is None:
            return "--"
        number = format_number(value, 2)
        if number == "--":
            return "--"
        sign = "+" if float(value) > 0 else ""
        return "{}{}%".format(sign, number)

    def _render_comparison(self):
        baseline = self.baseline_scene()
        if not baseline:
            self._clear_comparison_view()
            return
        entries = self._comparison_entries()
        if not entries:
            self._clear_comparison_view()
            return
        cache_key = (
            tuple(scene for scene, _report in entries),
            baseline,
        )
        cached = self._comparison_cache.get(cache_key)
        if cached is None:
            # Comparison computations run in worker tasks; clear any previous
            # baseline rows first so old results never masquerade as new ones.
            self._clear_comparison_view()
            self._request_comparison_for_baseline()
            return
        diff_rows, hotspot_rows = cached
        self.diff_rows = diff_rows
        self.kpi_diff_rows = self.diff_rows
        self.hotspot_rows = hotspot_rows
        self.regression_hotspot_rows = [
            row
            for row in self.hotspot_rows
            if row.get("status") == "regression"
        ]
        self.not_available_hotspot_rows = [
            row
            for row in self.hotspot_rows
            if row.get("status") == "not_available"
        ]
        self.hotspot_display_rows = (
            self.regression_hotspot_rows[: self.HOTSPOT_TOP_N]
            + self.not_available_hotspot_rows[: self.HOTSPOT_TOP_N]
        )
        self._render_diff_cards(self.diff_rows)
        self._render_diff_table(self.diff_rows)
        self._render_hotspot_table(self.hotspot_display_rows)

    def _clear_cards_layout(self):
        while self.diff_cards_layout.count():
            item = self.diff_cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _render_diff_cards(self, rows):
        self._clear_cards_layout()
        cards = []
        if not rows:
            placeholder = QLabel("暂无差异数据", self.diff_cards_widget)
            placeholder.setProperty("role", "sectionSubtitle")
            self.diff_cards_layout.addWidget(placeholder)
            self.diff_cards_layout.addStretch(1)
            self.kpi_diff_cards = cards
            self.diff_cards = cards
            self.diff_cards_hint.setText("对比后显示 KPI 差异")
            return
        priority = {
            "regression": 0,
            "improvement": 1,
            "changed": 1,
            "unchanged": 2,
            "not_available": 3,
        }

        def sort_key(row):
            magnitude = abs(row.get("delta_percent") or 0.0)
            if not magnitude:
                magnitude = abs(row.get("delta") or 0.0)
            return (priority.get(row.get("status"), 9), -magnitude)

        visible = sorted(rows, key=sort_key)[: self.DIFF_CARD_LIMIT]
        baselines = {row.get("baseline_scene") for row in rows}
        baseline_text = next(iter(baselines)) if len(baselines) == 1 else ""
        for row in visible:
            tile = _DiffCard(self.diff_cards_widget)
            tile.setObjectName("compareDiffCard")
            tile.setProperty("status", row.get("status"))
            tile.setProperty("metric", row.get("metric"))
            tile.setProperty("scene", row.get("scene"))
            tile.setMinimumWidth(168)
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(10, 7, 10, 7)
            tile_layout.setSpacing(2)
            title = i18n.translate_text(str(row.get("label") or row.get("metric")))
            if row.get("scene"):
                title = "{} · {}".format(row["scene"], title)
            title_label = tile.add_label(title, role="fieldLabel")
            value_label = tile.add_label(
                "{} → {}".format(
                    self._format_kpi_value(
                        row.get("baseline"), row.get("unit")
                    ),
                    self._format_kpi_value(row.get("current"), row.get("unit")),
                ),
                style="font-weight: bold;",
            )
            status_source = _STATUS_LABELS.get(
                row.get("status"), str(row.get("status") or "")
            )
            delta_text = self._format_delta_value(
                row.get("delta"), row.get("unit")
            )
            percent_text = self._format_percent(row.get("delta_percent"))
            if row.get("status") == "not_available":
                detail_text = i18n.translate_text(status_source)
            else:
                detail_text = "{} · {} ({})".format(
                    i18n.translate_text(status_source),
                    delta_text,
                    percent_text,
                )
            delta_label = tile.add_label(
                detail_text,
                style="color: {};".format(
                    _STATUS_COLORS.get(row.get("status"), COLORS["muted"])
                ),
            )
            tile_layout.addWidget(title_label)
            tile_layout.addWidget(value_label)
            tile_layout.addWidget(delta_label)
            self.diff_cards_layout.addWidget(tile)
            cards.append(tile)
        self.diff_cards_layout.addStretch(1)
        self.kpi_diff_cards = cards
        self.diff_cards = cards
        hint = "{} {}".format(len(rows), i18n.translate_text("项"))
        if baseline_text:
            hint = "{} {} · {}".format(
                i18n.translate_text("基线"), baseline_text, hint
            )
        self.diff_cards_hint.setText(hint)

    def _render_diff_table(self, rows):
        self.diff_table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            status_source = _STATUS_LABELS.get(
                row.get("status"), str(row.get("status") or "")
            )
            threshold = row.get("threshold")
            if (
                row.get("status") == "not_available"
                or row.get("baseline") is None
                or row.get("current") is None
            ):
                threshold_text = "--"
            elif row.get("baseline_zero") or row.get("threshold_applicable") is False:
                threshold_text = i18n.translate_text("不适用")
            elif threshold is not None:
                threshold_text = "{}%".format(format_number(threshold, 1))
            else:
                threshold_text = "--"
            label = i18n.translate_text(
                str(row.get("label") or row.get("metric") or "")
            )
            values = [
                str(row.get("scene") or ""),
                label,
                self._format_kpi_value(row.get("baseline"), row.get("unit")),
                self._format_kpi_value(row.get("current"), row.get("unit")),
                self._format_delta_value(row.get("delta"), row.get("unit")),
                self._format_percent(row.get("delta_percent")),
                i18n.translate_text(status_source),
                threshold_text,
            ]
            for column, value in enumerate(values):
                self.diff_table.setItem(
                    row_index, column, QTableWidgetItem(str(value))
                )
        self.diff_table.resizeColumnsToContents()

    def _render_hotspot_table(self, rows):
        self.hotspot_table.setRowCount(len(rows))
        regression_count = sum(
            1 for row in rows if row.get("status") == "regression"
        )
        not_available_count = sum(
            1 for row in rows if row.get("status") == "not_available"
        )
        summary_parts = []
        if regression_count:
            summary_parts.append(
                i18n.translate_text(
                    "回归热点 TopN ({})".format(regression_count)
                )
            )
        if not_available_count:
            summary_parts.append(i18n.translate_text("报告未采集/不完整"))
        if not summary_parts:
            summary_parts.append(i18n.translate_text("暂无回归热点"))
        self.hotspot_summary_label.setText(" · ".join(summary_parts))
        for row_index, row in enumerate(rows):
            kind = str(row.get("type") or "")
            type_label = _HOTSPOT_TYPE_LABELS.get(kind, kind)
            status_source = _STATUS_LABELS.get(
                row.get("status"), str(row.get("status") or "")
            )
            risk = str(row.get("risk") or "")
            risk_label = _RISK_LABELS.get(risk, risk)
            baseline_text = self._format_hotspot_side(
                row.get("baseline_count"),
                row.get("baseline_value"),
                row.get("unit"),
                row.get("status"),
            )
            current_text = self._format_hotspot_side(
                row.get("count"),
                row.get("value"),
                row.get("unit"),
                row.get("status"),
            )
            label_source = (
                _HOTSPOT_TYPE_LABELS.get(kind, kind)
                if kind == "report"
                else str(row.get("label") or _HOTSPOT_TYPE_LABELS.get(kind, kind))
            )
            values = [
                str(row.get("scene") or ""),
                i18n.translate_text(type_label),
                i18n.translate_text(label_source),
                baseline_text,
                current_text,
                i18n.translate_text(status_source),
                i18n.translate_text(risk_label) if risk_label else "",
                format_number(row.get("score"), 1)
                if row.get("score") is not None
                else "--",
            ]
            for column, value in enumerate(values):
                self.hotspot_table.setItem(
                    row_index, column, QTableWidgetItem(str(value))
                )
        self.hotspot_table.resizeColumnsToContents()

    def _format_hotspot_side(self, count, value, unit, status):
        if status == "not_available" and count is None and value is None:
            return i18n.translate_text("未采集")
        count_text = (
            i18n.translate_text("未采集")
            if count is None
            else str(int(count))
        )
        if value is None:
            return count_text
        value_text = self._format_kpi_value(value, unit)
        return "{} · {}".format(count_text, value_text)

    # --------------------------------------------------------------- closing

    @property
    def is_closed(self):
        return self._closed

    def mark_closed(self):
        self._closed = True
        self._pending_baseline = None

    def close(self):
        self.mark_closed()
        return super().close()

    def closeEvent(self, event):  # noqa: N802 - Qt override
        self.mark_closed()
        super().closeEvent(event)
