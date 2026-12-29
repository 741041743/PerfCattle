"""Analysis page: archived report metric charts, tree and capture timeline."""
from __future__ import annotations

import json
import math
import os
from dataclasses import asdict

from logzero import logger
from PySide6.QtCore import QThreadPool, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop import i18n, icons
from perfcattle.desktop.model_utils import field as _field, format_size as _fmt_size
from perfcattle.desktop.series_data import (
    METRIC_SPECS,
    extract_metric,
    format_compare_delta,
    format_compare_value,
    format_number,
    log_tree,
    metric_spec,
    series_stats,
)
from perfcattle.desktop.theme import (
    COLORS,
    Card,
    PageHeader,
    set_status_pill,
    status_state,
)
from perfcattle.desktop.widgets.charts import LineChartWidget
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.workers import ServiceWorker, format_exception
from perfcattle.report.captures import capture_path, frame_summary
from perfcattle.report.presentation import build_presentation, compare_kpis

_KIND_TITLES = {"frame": "帧调试器", "memory": "内存快照", "other": "其他"}
_PK_MODELS = {"pk", "2-devices", "2-app"}
_PK_STATUS_LABELS = {
    "improvement": "改善",
    "regression": "退化",
    "unchanged": "未变化",
    "changed": "变化",
    "not_available": "未采集",
}


def _parse_pk_log(path):
    """Parse a PK log file (``HH:MM:SS=value`` lines) into point dicts."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return []
    points = []
    for line in lines:
        line = line.strip()
        if not line or "=" not in line:
            continue
        _timestamp, _sep, raw = line.partition("=")
        try:
            value = float(raw.strip())
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        points.append({"x": float(len(points)), "y": value})
    return points


def _pk_logs_points(report, logs, filename):
    stem = filename[:-4] if filename.endswith(".log") else filename
    if isinstance(logs, dict):
        for key in (stem, filename):
            value = logs.get(key)
            if isinstance(value, dict):
                value = value.get("points") or value.get("data")
            if isinstance(value, list) and value:
                points = []
                for index, item in enumerate(value):
                    if isinstance(item, dict):
                        y = item.get("y", item.get("value"))
                        x = item.get("x", index)
                    elif isinstance(item, (list, tuple)) and len(item) >= 2:
                        x, y = item[0], item[1]
                    else:
                        x, y = index, item
                    if isinstance(y, bool):
                        continue
                    try:
                        number = float(y)
                        x_value = float(x)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(number):
                        points.append({"x": x_value, "y": number})
                if points:
                    return points
    path = str(_field(report, "path", "") or "")
    if not path:
        return []
    candidate = os.path.join(path, filename)
    if not os.path.isfile(candidate):
        scene_name = str(_field(report, "scene", "") or "")
        if scene_name and os.path.basename(os.path.normpath(path)) != scene_name:
            candidate = os.path.join(path, scene_name, filename)
    if not os.path.isfile(candidate):
        return []
    return _parse_pk_log(candidate)


def _pk_source_exists(report, logs, filename):
    stem = filename[:-4] if filename.endswith(".log") else filename
    if isinstance(logs, dict):
        for key in (stem, filename):
            value = logs.get(key)
            if isinstance(value, dict):
                value = value.get("points") or value.get("data")
            if value:
                return True
    path = str(_field(report, "path", "") or "")
    if not path:
        return False
    candidate = os.path.join(path, filename)
    if os.path.isfile(candidate):
        return True
    scene_name = str(_field(report, "scene", "") or "")
    if scene_name and os.path.basename(os.path.normpath(path)) != scene_name:
        return os.path.isfile(os.path.join(path, scene_name, filename))
    return False


def _has_pk_pairs(report, logs):
    """Detect PK reports by their paired target log files."""
    pairs = (
        ("cpu_app1.log", "cpu_app2.log"),
        ("mem1.log", "mem2.log"),
        ("fps1.log", "fps2.log"),
        ("network1.log", "network2.log"),
        ("file_read1.log", "file_read2.log"),
    )
    for left, right in pairs:
        if _pk_source_exists(report, logs, left) and _pk_source_exists(
            report, logs, right
        ):
            return True
    return False


def _pk_target_reports(report):
    """Build two synthetic target reports from a PK-mode report.

    Real archived PK reports use ``model`` values ``"2-devices"`` and
    ``"2-app"`` (plus historical ``"pk"``); paired target log files are also
    accepted as a fallback when the model metadata is missing/unknown.  Both
    targets are mapped onto the normal report presentation model so the
    shared :func:`compare_kpis` function produces the diff table.
    """
    result = _field(report, "result", {}) or {}
    metadata = _field(report, "metadata", {}) or {}
    if not isinstance(result, dict):
        result = {}
    if not isinstance(metadata, dict):
        metadata = {}
    model = str(result.get("model") or metadata.get("model") or "").strip().lower()
    logs = _field(report, "logs", {}) or {}
    if not isinstance(logs, dict):
        logs = {}
    if model in _PK_MODELS:
        is_pk = True
    else:
        is_pk = _has_pk_pairs(report, logs)
    if not is_pk:
        return None
    if model == "2-devices":
        labels = ("设备 1", "设备 2")
    elif model == "2-app":
        labels = ("应用 1", "应用 2")
    else:
        labels = ("目标 1", "目标 2")

    def points(filename):
        return _pk_logs_points(report, logs, filename)

    targets = []
    any_data = False
    for index, label in zip((1, 2), labels):
        target_logs = {}
        cpu = points("cpu_app{}.log".format(index))
        if cpu:
            target_logs["cpu"] = {"cpuAppData": cpu}
            any_data = True
        mem = points("mem{}.log".format(index))
        if mem:
            target_logs["mem"] = {"memTotalData": mem}
            any_data = True
        fps = points("fps{}.log".format(index))
        if fps:
            target_logs["fps"] = {"fps": fps}
            any_data = True
        network = points("network{}.log".format(index))
        if network:
            target_logs["flow"] = {"upFlow": network}
            any_data = True
        read = points("file_read{}.log".format(index))
        write = points("file_write{}.log".format(index))
        if read or write:
            target_logs["file_io"] = {"read": read, "write": write}
            any_data = True
        thermal = {}
        for sensor in ("cpu", "gpu", "memory", "battery"):
            sensor_points = points("thermal_{}{}.log".format(sensor, index))
            if sensor_points:
                thermal[sensor.upper()] = sensor_points
        if thermal:
            target_logs["thermal"] = {"thermal": thermal}
            any_data = True
        target_metadata = {
            "app": metadata.get("app") or result.get("app") or "",
            "platform": metadata.get("platform") or result.get("platform") or "",
            "model": "normal",
            "devices": metadata.get("devices") or result.get("devices") or "",
        }
        targets.append(
            {
                "scene": label,
                "metadata": target_metadata,
                "result": dict(target_metadata),
                "logs": target_logs,
                "captures": [],
                "time_range": {"min": 0.0, "max": 0.0},
            }
        )
    if not any_data:
        return None
    return targets


def _build_pk_comparison(report):
    """Build PK presentations and diff rows off the GUI thread."""
    targets = _pk_target_reports(report)
    if not targets or len(targets) < 2:
        return None
    for target in targets:
        try:
            target["presentation"] = asdict(build_presentation(target))
        except Exception as exc:
            logger.warning("build PK target presentation failed: %s", exc)
            target["presentation"] = {}
    try:
        rows = compare_kpis(
            targets, baseline_scene=targets[0].get("scene")
        )
    except Exception as exc:
        logger.warning("compare PK targets failed: %s", exc)
        return None
    return {
        "baseline_scene": targets[0].get("scene") or "",
        "rows": rows,
    }


def _format_pk_value(value, unit=""):
    text = format_compare_value(value, unit)
    if text is None:
        return i18n.translate_text("未采集")
    return i18n.translate_text(text)


def _format_pk_delta(value, unit=""):
    text = format_compare_delta(value, unit)
    if text is None:
        return i18n.translate_text("未采集")
    return i18n.translate_text(text)


def _capture_overview(report):
    """Collect capture rows and frame event counts for the timeline table."""
    captures = _field(report, "captures", []) or []
    scene = str(_field(report, "scene", "") or "")
    path = str(_field(report, "path", "") or "")
    root = None
    if scene and path:
        absolute = os.path.abspath(path)
        if os.path.basename(absolute) == scene:
            root = os.path.dirname(absolute)
        elif os.path.isdir(os.path.join(absolute, scene)):
            root = absolute
        else:
            root = os.path.dirname(absolute)
    rows = []
    for entry in captures:
        name = str(_field(entry, "name", "") or "")
        if not name:
            continue
        kind = str(_field(entry, "kind", "") or "other")
        size = _field(entry, "size", None)
        events = None
        if kind == "frame" and root:
            try:
                capture_file = capture_path(root, scene, name)
                if capture_file is not None:
                    with open(capture_file, encoding="utf-8-sig") as handle:
                        document = json.load(
                            handle, parse_constant=lambda _value: None
                        )
                    if isinstance(document, dict):
                        events = frame_summary(document).get("event_count")
            except Exception:
                events = None
        rows.append(
            {"name": name, "kind": kind, "size": size, "events": events}
        )
    return rows


class AnalysisPage(QWidget):
    """Browse archived report logs as charts, hierarchy and captures."""

    reportLoaded = Signal(str)

    def __init__(self, service, parent=None, worker_runner=None, log_panel=None):
        super().__init__(parent)
        self.setObjectName("analysisPage")
        self._service = service
        self._worker_runner = worker_runner
        self._workers = set()
        self._log_panel = log_panel
        self._closed = False
        self._loaded = False
        self._syncing = False
        self._list_seq = 0
        self._load_seq = 0
        self._list_token = None
        self._load_token = None
        self.reports = []
        self.current_report = None
        self.current_overview = []
        self.stats = {}
        self._pending_scene = None
        self.pk_rows = []
        self._pk_comparison = None

        self._build_ui()
        self._connect_controls()
        self._set_status("就绪")

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(12)

        header = PageHeader(
            "分析",
            "按指标查看归档报告的时间序列、日志结构与抓取时间线",
            self,
        )
        self.status_label = QLabel("就绪", header)
        self.status_label.setObjectName("analysisStatusLabel")
        set_status_pill(self.status_label, "就绪", "idle")
        header.actions.addWidget(self.status_label)
        root.addWidget(header)

        toolbar_card = Card(self, margins=(12, 9, 12, 9), spacing=0)
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)
        scene_label = QLabel("报告", toolbar_card)
        scene_label.setProperty("role", "fieldLabel")
        toolbar.addWidget(scene_label)
        self.scene_combo = QComboBox(toolbar_card)
        self.scene_combo.setObjectName("analysisSceneCombo")
        self.scene_combo.setMinimumWidth(260)
        self.reload_button = QPushButton(
            icons.icon("refresh", COLORS["text_secondary"], 15), "刷新", toolbar_card
        )
        self.reload_button.setObjectName("analysisReloadButton")
        toolbar.addWidget(self.scene_combo, 1)
        toolbar.addWidget(self.reload_button)
        toolbar.addSpacing(12)
        metric_label = QLabel("指标", toolbar_card)
        metric_label.setProperty("role", "fieldLabel")
        toolbar.addWidget(metric_label)
        self.metric_combo = QComboBox(toolbar_card)
        self.metric_combo.setObjectName("analysisMetricCombo")
        self.metric_combo.setMinimumWidth(190)
        for key, title, unit in METRIC_SPECS:
            title_text = i18n.translate_text(title)
            label = (
                "{} ({})".format(title_text, unit)
                if unit
                else title_text
            )
            self.metric_combo.addItem(label, key)
        toolbar.addWidget(self.metric_combo)
        toolbar_card.layout().addLayout(toolbar)
        root.addWidget(toolbar_card)

        self.scene_meta_label = QLabel("", self)
        self.scene_meta_label.setObjectName("analysisMetaLabel")
        self.scene_meta_label.setWordWrap(True)
        root.addWidget(self.scene_meta_label)

        self.chart = LineChartWidget(self)
        self.chart.setObjectName("analysisChart")
        self.chart.set_x_label("时间 (s)")
        root.addWidget(self.chart, 3)

        self.stats_label = QLabel("暂无数据", self)
        self.stats_label.setObjectName("analysisStatsLabel")
        self.stats_label.setWordWrap(True)
        root.addWidget(self.stats_label)

        self.pk_section = Card(self, margins=(12, 10, 12, 12), spacing=8)
        self.pk_section.setObjectName("analysisPkSection")
        pk_header = QHBoxLayout()
        pk_header.setContentsMargins(0, 0, 0, 0)
        pk_header.setSpacing(8)
        pk_title = QLabel("PK 对比", self.pk_section)
        pk_title.setProperty("role", "sectionTitle")
        self.pk_summary_label = QLabel("", self.pk_section)
        self.pk_summary_label.setProperty("role", "sectionSubtitle")
        pk_header.addWidget(pk_title)
        pk_header.addStretch(1)
        pk_header.addWidget(self.pk_summary_label)
        self.pk_section.layout().addLayout(pk_header)
        self.pk_diff_table = QTableWidget(0, 7, self.pk_section)
        self.pk_diff_table.setObjectName("analysisPkTable")
        self.pk_diff_table.setHorizontalHeaderLabels(
            ["指标", "基线", "当前", "差值", "变化%", "状态", "阈值"]
        )
        self.pk_diff_table.verticalHeader().setVisible(False)
        self.pk_diff_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.pk_diff_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.pk_diff_table.setAlternatingRowColors(True)
        self.pk_diff_table.horizontalHeader().setStretchLastSection(True)
        self.pk_section.layout().addWidget(self.pk_diff_table, 1)
        self.pk_section.setVisible(False)
        root.addWidget(self.pk_section, 1)

        splitter = QSplitter(Qt.Horizontal, self)
        tree_card = Card(splitter, margins=(12, 10, 12, 12), spacing=8)
        tree_title = QLabel("日志结构", tree_card)
        tree_title.setProperty("role", "sectionTitle")
        tree_card.layout().addWidget(tree_title)
        self.tree = QTreeWidget(tree_card)
        self.tree.setObjectName("analysisTree")
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["指标 / 组件", "数据点"])
        self.tree.setAlternatingRowColors(True)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tree_card.layout().addWidget(self.tree, 1)

        timeline_card = Card(splitter, margins=(12, 10, 12, 12), spacing=8)
        timeline_title = QLabel("抓取时间线", timeline_card)
        timeline_title.setProperty("role", "sectionTitle")
        timeline_card.layout().addWidget(timeline_title)
        self.timeline_table = QTableWidget(0, 4, timeline_card)
        self.timeline_table.setObjectName("analysisTimelineTable")
        self.timeline_table.setHorizontalHeaderLabels(["抓取", "类型", "大小", "事件数"])
        self.timeline_table.verticalHeader().setVisible(False)
        self.timeline_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.timeline_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.timeline_table.setAlternatingRowColors(True)
        self.timeline_table.horizontalHeader().setStretchLastSection(True)
        timeline_card.layout().addWidget(self.timeline_table, 1)

        splitter.addWidget(tree_card)
        splitter.addWidget(timeline_card)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([480, 620])
        root.addWidget(splitter, 2)

        self.log_panel = (
            self._log_panel if self._log_panel is not None else LogPanel(self)
        )
        self.log_panel.setMinimumHeight(130)
        root.addWidget(self.log_panel, 1)

    def _connect_controls(self):
        self.reload_button.clicked.connect(self.reload)
        self.metric_combo.currentIndexChanged.connect(self._on_metric_changed)
        self.scene_combo.currentIndexChanged.connect(self._on_scene_changed)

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

    def selected_scene(self):
        data = self.scene_combo.currentData()
        if data:
            return str(data)
        text = self.scene_combo.currentText().strip()
        return text or None

    def select_scene(self, scene):
        index = self.scene_combo.findData(str(scene))
        if index >= 0:
            if index == self.scene_combo.currentIndex():
                self.load_scene(str(scene))
            else:
                self.scene_combo.setCurrentIndex(index)
            return True
        return False

    def open_scene(self, scene):
        """Select and load ``scene`` (reloading the list when necessary)."""
        scene = str(scene or "").strip()
        if not scene or self._closed:
            return
        self._pending_scene = scene
        if self.select_scene(scene):
            self._pending_scene = None
            return
        if self._loaded:
            self.reload()
        else:
            self.ensure_loaded()

    def current_metric_key(self):
        key = self.metric_combo.currentData()
        if key:
            return str(key)
        return str(self.metric_combo.currentText() or "")

    def reload(self):
        """Load the report list and load the first/selected report."""
        if self._reject_if_closed():
            return
        self._list_seq += 1
        token = (self._list_seq,)
        self._list_token = token
        service = self._service
        self._set_status("正在加载报告列表…")
        self._log("加载报告列表…")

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
        previous = self._pending_scene or self.selected_scene()
        self._pending_scene = None
        self._syncing = True
        self.scene_combo.blockSignals(True)
        try:
            self.scene_combo.clear()
            for info in reports:
                scene = str(_field(info, "scene", "") or "")
                if not scene:
                    continue
                app = str(_field(info, "app", "") or "")
                ctime = str(_field(info, "ctime", "") or "")
                label = " · ".join(item for item in (scene, app, ctime) if item)
                self.scene_combo.addItem(label, scene)
            if self.scene_combo.count():
                index = self.scene_combo.findData(previous) if previous else -1
                self.scene_combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.scene_combo.blockSignals(False)
            self._syncing = False

        if self.scene_combo.count():
            self._set_status("共 {} 个报告".format(self.scene_combo.count()))
            self._log("已加载 {} 个报告".format(self.scene_combo.count()))
            scene = self.selected_scene()
            if scene:
                self.load_scene(scene)
        else:
            self._set_status("暂无报告")
            self._log("暂无报告")
            self._clear_report_view()

    def _clear_report_view(self):
        self.current_report = None
        self.current_overview = []
        self.stats = {}
        self.scene_meta_label.setText("")
        self.chart.set_series([])
        self.stats_label.setText("暂无数据")
        self.tree.clear()
        self.timeline_table.setRowCount(0)
        self._render_pk_comparison(None)

    def load_scene(self, scene):
        """Load one report scene off the GUI thread and render it."""
        if self._reject_if_closed():
            return
        scene = str(scene or "").strip()
        if not scene:
            return
        self._load_seq += 1
        token = (self._load_seq, scene)
        self._load_token = token
        service = self._service
        self._set_status("正在加载报告 {}…".format(scene))
        self._log("加载报告: {}".format(scene))

        def task():
            try:
                report = service.load_report(scene)
                overview = _capture_overview(report)
                pk_comparison = _build_pk_comparison(report)
                return token, True, (report, overview, pk_comparison)
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_load_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_load_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._load_token:
            return
        if not ok:
            self._set_status("加载报告失败")
            self._log("[错误] 加载报告失败: {}".format(payload))
            self._clear_report_view()
            return
        report, overview = payload[0], payload[1]
        pk_comparison = payload[2] if len(payload) > 2 else None
        self._apply_report(report, overview, pk_comparison)

    def _apply_report(self, report, overview, pk_comparison=None):
        self.current_report = report
        self.current_overview = list(overview or [])
        scene = str(_field(report, "scene", "") or "")
        metadata = _field(report, "metadata", {}) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        time_range = _field(report, "time_range", {}) or {}
        if not isinstance(time_range, dict):
            time_range = {}
        parts = [scene]
        for key in ("app", "platform", "devices", "ctime"):
            value = metadata.get(key)
            if value:
                parts.append(str(value))
        try:
            maximum = float(time_range.get("max", 0.0) or 0.0)
        except (TypeError, ValueError):
            maximum = 0.0
        if maximum > 0:
            parts.append("{:.2f} 秒".format(maximum))
        self.scene_meta_label.setText(" · ".join(item for item in parts if item))
        self._populate_tree(_field(report, "logs", {}) or {})
        self._populate_timeline(self.current_overview)
        self._set_status("已加载报告: {}".format(scene))
        self.reportLoaded.emit(scene)
        self.render_metric()
        self._render_pk_comparison(pk_comparison)

    def _render_pk_comparison(self, pk_comparison):
        self._pk_comparison = pk_comparison
        self.pk_rows = []
        self.pk_diff_table.setRowCount(0)
        if not isinstance(pk_comparison, dict):
            self.pk_summary_label.setText("")
            self.pk_section.setVisible(False)
            return
        rows = list(pk_comparison.get("rows") or [])
        baseline_scene = pk_comparison.get("baseline_scene") or ""
        self.pk_rows = rows
        self.pk_summary_label.setText(
            "{}{}{} · {} {}".format(
                i18n.translate_text("基线"),
                ": ",
                i18n.translate_text(str(baseline_scene)),
                len(rows),
                i18n.translate_text("项"),
            )
        )
        self.pk_diff_table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            label = i18n.translate_text(
                str(row.get("label") or row.get("metric") or "")
            )
            unit = str(row.get("unit") or "")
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
            delta = row.get("delta")
            percent = row.get("delta_percent")
            status_source = _PK_STATUS_LABELS.get(
                row.get("status"), str(row.get("status") or "")
            )
            values = [
                label,
                _format_pk_value(row.get("baseline"), unit),
                _format_pk_value(row.get("current"), unit),
                _format_pk_delta(delta, unit),
                "--"
                if percent is None
                else "{}{}%".format(
                    "+" if float(percent) > 0 else "",
                    format_number(percent, 2),
                ),
                i18n.translate_text(status_source),
                threshold_text,
            ]
            for column, value in enumerate(values):
                self.pk_diff_table.setItem(
                    row_index, column, QTableWidgetItem(str(value))
                )
        self.pk_diff_table.resizeColumnsToContents()
        self.pk_section.setVisible(True)

    def _populate_tree(self, logs):
        self.tree.clear()
        for title, total, children in log_tree(logs if isinstance(logs, dict) else {}):
            top = QTreeWidgetItem([str(title), str(total)])
            for label, count in children:
                top.addChild(QTreeWidgetItem([str(label), str(count)]))
            self.tree.addTopLevelItem(top)
        self.tree.expandToDepth(0)

    def _populate_timeline(self, overview):
        self.timeline_table.setRowCount(len(overview))
        for row, item in enumerate(overview):
            kind = item.get("kind", "other")
            events = item.get("events")
            values = [
                str(item.get("name", "")),
                i18n.translate_text(_KIND_TITLES.get(kind, str(kind))),
                _fmt_size(item.get("size")),
                str(events) if events is not None else "--",
            ]
            for column, value in enumerate(values):
                self.timeline_table.setItem(row, column, QTableWidgetItem(value))
        self.timeline_table.resizeColumnsToContents()

    # -------------------------------------------------------------- rendering

    def _on_scene_changed(self, _index):
        if self._syncing or self._closed:
            return
        scene = self.selected_scene()
        if scene:
            self.load_scene(scene)

    def _on_metric_changed(self, _index):
        if self._closed:
            return
        self.render_metric()

    @staticmethod
    def _stats_text(label, stats, unit):
        suffix = " {}".format(unit) if unit and unit != "%" else ("%" if unit == "%" else "")
        return (
            "{label}: 点数 {count} · 最小 {minimum}{suffix} · 最大 {maximum}{suffix}"
            " · 平均 {average}{suffix} · 最新 {latest}{suffix}"
        ).format(
            label=label,
            count=stats.get("count", 0),
            minimum=format_number(stats.get("min")),
            maximum=format_number(stats.get("max")),
            average=format_number(stats.get("avg")),
            latest=format_number(stats.get("latest")),
            suffix=suffix,
        )

    def retranslate(self):
        if self.current_report is not None:
            self.render_metric()
        if self._pk_comparison:
            self._render_pk_comparison(self._pk_comparison)

    def render_metric(self):
        key = self.current_metric_key()
        _key, title, unit = metric_spec(key)
        report = self.current_report
        if report is None:
            self.chart.set_series([])
            self.stats = {}
            self.stats_label.setText("暂无数据")
            return
        logs = _field(report, "logs", {}) or {}
        series = extract_metric(logs, key)
        scene = str(_field(report, "scene", "") or "")
        title_text = i18n.translate_text(title)
        self.chart.set_title(
            "{} · {}".format(scene, title_text) if scene else title_text
        )
        self.chart.set_x_label("时间 (s)")
        self.chart.set_y_label(unit or title_text)
        self.chart.set_series(series)
        stats_map = {}
        for label, points in series:
            stats_map[label] = series_stats(points)
        self.stats = stats_map
        if not stats_map:
            self.stats_label.setText("无数据")
            return
        self.stats_label.setText(
            "\n".join(
                self._stats_text(label, stats, unit)
                for label, stats in stats_map.items()
            )
        )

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
