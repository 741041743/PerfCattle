"""Compare page: cross-scene metric summary table and multi-series chart."""
from __future__ import annotations

from logzero import logger
from PySide6.QtCore import QThreadPool, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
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
        self.stats = {}
        self.comparable = []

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

        table_card = Card(right, margins=(12, 10, 12, 12), spacing=8)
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
        right_layout.addWidget(table_card, 2)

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

    def compare(self, scenes=None, metric=None):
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
        self._compare_seq += 1
        token = (self._compare_seq,)
        self._compare_token = token
        service = self._service
        self._set_status("正在对比 {} 个报告…".format(len(cleaned)))
        self._log("开始对比: {}".format(", ".join(cleaned)))

        def task():
            reports = {}
            errors = {}
            for scene in cleaned:
                try:
                    reports[scene] = service.load_report(scene)
                except Exception as exc:
                    errors[scene] = format_exception(exc)
            return token, True, (list(cleaned), reports, errors)

        worker = self._run_worker(task, on_result=self._on_compare_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_compare_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._compare_token:
            return
        if not ok:
            self._set_status("对比失败")
            self._log("[错误] 对比失败: {}".format(payload))
            return
        scenes, reports, errors = payload
        self._compare_scenes = list(scenes)
        self._reports = dict(reports)
        self._errors = dict(errors)
        for scene in scenes:
            message = errors.get(scene)
            if message:
                self._log("[错误] 场景 {} 加载失败: {}".format(scene, message))
        self._update_comparable()
        self._render_compare()
        valid = [scene for scene in scenes if scene in self._reports]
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

    # --------------------------------------------------------------- closing

    @property
    def is_closed(self):
        return self._closed

    def mark_closed(self):
        self._closed = True

    def close(self):
        self.mark_closed()
        return super().close()

    def closeEvent(self, event):  # noqa: N802 - Qt override
        self.mark_closed()
        super().closeEvent(event)
