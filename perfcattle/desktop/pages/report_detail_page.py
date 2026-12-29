"""Archived report detail page: metadata, presentation, logs and captures."""
from __future__ import annotations

import inspect
import os
import re

from logzero import logger
from PySide6.QtCore import QThreadPool, Qt, QTimer, Signal, QUrl
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from perfcattle.application.models import ReportData
from perfcattle.desktop import i18n, icons
from perfcattle.desktop.model_utils import field as _field, format_size as _fmt_size
from perfcattle.desktop.file_actions import open_in_file_manager
from perfcattle.desktop.series_data import (
    capture_entries,
    format_measurement,
    format_number,
    gpu_capture_metrics,
    log_point_counts,
    memory_growth_hotspot,
    memory_metrics,
    unified_capture_metrics,
    unity_capture_metrics,
)
from perfcattle.desktop.theme import (
    COLORS,
    Card,
    section_header,
    set_status_pill,
    set_variant,
    status_state,
)
from perfcattle.desktop.widgets.capture_detail import (
    CaptureAccessError,
    CaptureDetail,
    load_capture,
)
from perfcattle.desktop.widgets.charts import LineChartWidget
from perfcattle.desktop.widgets.hotspot_table import HotspotTable
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.pie_chart import PieChartWidget
from perfcattle.desktop.widgets.report_evidence import ReportEvidencePanel
from perfcattle.desktop.widgets.summary_strip import SummaryStrip
from perfcattle.desktop.workers import ServiceWorker, format_exception
from perfcattle.report.presentation import (
    ReportPresentation,
    build_presentation,
    report_summary_text,
)

_CAPTURE_KIND_TITLES = {
    "frame": "帧调试器",
    "memory": "内存快照",
    "gpu": "GPU 抓帧",
    "unified": "综合帧",
    "other": "其他",
}

_REPORT_TYPE_LABELS = {
    "performance": "普通性能",
    "memory": "内存快照",
    "unity_frame": "Unity 抓帧",
    "gpu_frame": "GPU 抓帧",
    "unified_frame": "综合抓帧",
    "incomplete": "不完整",
}

_HEALTH_LABELS = {
    "good": "良好",
    "warning": "警告",
    "critical": "严重",
    "incomplete": "不完整",
}

_LOG_KEY_FILES = {
    "cpu": ("cpu_app.log", "cpu_sys.log"),
    "cpu_core": (),
    "mem": ("mem_total.log", "mem_swap.log"),
    "mem_detail": (
        "mem_java_heap.log",
        "mem_native_heap.log",
        "mem_code_pss.log",
        "mem_stack_pss.log",
        "mem_graphics_pss.log",
        "mem_private_pss.log",
        "mem_system_pss.log",
    ),
    "fps": ("fps.log", "jank.log"),
    "jank": ("jank.log", "fps.log"),
    "gpu": ("gpu.log",),
    "gpu_stats": ("gpu_stats.log",),
    "flow": ("upflow.log", "downflow.log", "pre_net.json", "end_net.json"),
    "network": ("upflow.log", "downflow.log", "pre_net.json", "end_net.json"),
    "file_io": ("file_read.log", "file_write.log"),
    "thermal": (
        "thermal_cpu.log",
        "thermal_gpu.log",
        "thermal_memory.log",
        "thermal_battery.log",
        "init_thermal_temp.json",
        "current_thermal_temp.json",
    ),
    "battery": (
        "battery_level.log",
        "battery_tem.log",
        "battery_current.log",
        "battery_voltage.log",
        "battery_power.log",
    ),
    "disk": (
        "disk_used.log",
        "disk_free.log",
        "initail_disk.log",
        "current_disk.log",
    ),
    "unity_stats": ("unity_stats.log",),
    # Derived from unity_stats.log; there is no standalone report file.
    "unity_correlation": (),
}


def _as_report(report):
    if isinstance(report, ReportData):
        return report
    if isinstance(report, dict):
        return ReportData(
            scene=str(report.get("scene") or ""),
            path=str(report.get("path") or ""),
            metadata=dict(report.get("metadata") or report.get("result") or {}),
            result=dict(report.get("result") or {}),
            logs=dict(report.get("logs") or {}),
            captures=list(report.get("captures") or []),
            time_range=dict(report.get("time_range") or {}),
            presentation=dict(report.get("presentation") or {}),
        )
    return report


def _profile_mapping(value):
    if isinstance(value, dict):
        return value
    try:
        from dataclasses import asdict, is_dataclass

        if is_dataclass(value) and not isinstance(value, type):
            return asdict(value)
    except Exception:
        pass
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            result = to_dict()
        except Exception:
            result = None
        if isinstance(result, dict):
            return result
    return {}


class ReportDetailPage(QWidget):
    """Render one :class:`ReportData` with typed presentation sections."""

    backRequested = Signal()
    reportExported = Signal(str)
    analyzeRequested = Signal(str)

    def __init__(
        self,
        service,
        parent=None,
        worker_runner=None,
        log_panel=None,
        capture_loader=None,
        folder_opener=None,
        path_opener=None,
    ):
        super().__init__(parent)
        self.setObjectName("reportDetailPage")
        self._service = service
        self._worker_runner = worker_runner
        self._workers = set()
        self._log_panel = log_panel
        self._capture_loader = capture_loader
        self._folder_opener = folder_opener
        self._path_opener = path_opener
        self._closed = False
        self._export_seq = 0
        self._export_token = None
        self._capture_seq = 0
        self._capture_token = None
        self.report = None
        self.current_capture_name = None
        self.log_counts = []
        self.current_time = None
        self.current_point = None
        self.current_hotspot = None
        self.current_category = None
        self._capture_documents = {}
        self._capture_paths = {}
        self._capture_kinds = {}
        self._prefetch_seq = 0
        self._pending_capture_seek = None
        self._presentation = None
        self._section_widgets = []
        self._section_context = {}
        self.kpi_tiles = {}
        self.kpi_values = {}
        self.chart_widgets = {}
        self.composition_charts = {}
        self.pie_charts = self.composition_charts
        self.hotspot_tables = []
        self.hotspot_table = None
        self.evidence_panel = None
        self.overview_labels = {}
        self.time_position_label = None
        self.current_time_label = None
        self.kpi_section = None
        self._sections_refresh_timer = QTimer(self)
        self._sections_refresh_timer.setSingleShot(True)
        self._sections_refresh_timer.setInterval(0)
        self._sections_refresh_timer.timeout.connect(
            self._flush_presentation_refresh
        )

        self._build_ui()
        self._connect_controls()
        self.status_label.setText("未加载报告")

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(12)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self.back_button = QPushButton(
            icons.icon("back", COLORS["text_secondary"], 16), "返回报告列表", self
        )
        self.back_button.setObjectName("reportBackButton")
        set_variant(self.back_button, "ghost")
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("reportDetailStatusLabel")
        set_status_pill(self.status_label, "未加载报告", "idle")
        self.export_html_button = QPushButton(
            icons.icon("export", "#ffffff", 15), "导出 HTML", self
        )
        self.export_html_button.setObjectName("exportHtmlButton")
        set_variant(self.export_html_button, "primary")
        self.analyze_button = QPushButton(
            icons.icon("analysis", COLORS["text_secondary"], 15),
            "分析曲线",
            self,
        )
        self.analyze_button.setObjectName("reportAnalyzeButton")
        self.analyze_button.setToolTip("在分析页查看该报告的曲线与日志结构")
        self.analyze_button.setEnabled(False)
        self.open_folder_button = QPushButton(
            icons.icon("folder", COLORS["text_secondary"], 15), "打开目录", self
        )
        self.open_folder_button.setObjectName("reportOpenFolderButton")
        top.addWidget(self.back_button)
        top.addStretch(1)
        top.addWidget(self.status_label)
        top.addWidget(self.analyze_button)
        top.addWidget(self.export_html_button)
        top.addWidget(self.open_folder_button)
        root.addLayout(top)

        self.title_label = QLabel("未加载报告", self)
        self.title_label.setObjectName("reportTitleLabel")
        root.addWidget(self.title_label)

        self.meta_label = QLabel("", self)
        self.meta_label.setObjectName("reportMetaLabel")
        self.meta_label.setWordWrap(True)
        root.addWidget(self.meta_label)

        self.summary_strip = SummaryStrip(self)
        root.addWidget(self.summary_strip)

        self.presentation_scroll = QScrollArea(self)
        self.presentation_scroll.setObjectName("reportPresentationScroll")
        self.presentation_scroll.setWidgetResizable(True)
        self.presentation_scroll.setFrameShape(QFrame.NoFrame)
        self.presentation_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.presentation_scroll.setMaximumHeight(430)
        self.presentation_scroll.setVisible(False)
        self.presentation_content = QWidget()
        self.presentation_content.setObjectName("reportPresentationContent")
        self.presentation_layout = QVBoxLayout(self.presentation_content)
        self.presentation_layout.setContentsMargins(0, 0, 0, 0)
        self.presentation_layout.setSpacing(10)
        self.presentation_layout.setAlignment(Qt.AlignTop)
        self.presentation_scroll.setWidget(self.presentation_content)
        root.addWidget(self.presentation_scroll)

        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setObjectName("reportDetailSplitter")

        left_card = Card(self.splitter, margins=(12, 10, 12, 12), spacing=8)
        left_layout = left_card.layout()
        self.logs_title = QLabel("日志概览", left_card)
        self.logs_title.setProperty("role", "sectionTitle")
        left_layout.addWidget(self.logs_title)
        self.log_table = QTableWidget(0, 2, left_card)
        self.log_table.setObjectName("reportLogTable")
        self.log_table.setHorizontalHeaderLabels(["指标", "数据点"])
        self.log_table.verticalHeader().setVisible(False)
        self.log_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.log_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.log_table.setAlternatingRowColors(True)
        self.log_table.horizontalHeader().setStretchLastSection(True)
        left_layout.addWidget(self.log_table, 1)

        self.captures_label = QLabel("抓取列表", left_card)
        self.captures_label.setProperty("role", "sectionTitle")
        left_layout.addWidget(self.captures_label)
        self.capture_list = QListWidget(left_card)
        self.capture_list.setObjectName("reportCaptureList")
        self.capture_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.capture_list.setWordWrap(True)
        self.capture_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        left_layout.addWidget(self.capture_list, 1)

        detail_card = Card(self.splitter, margins=(12, 10, 12, 12), spacing=6)
        self.capture_detail = CaptureDetail(
            detail_card, loader=self._capture_loader
        )
        detail_card.layout().addWidget(self.capture_detail, 1)

        self.splitter.addWidget(left_card)
        self.splitter.addWidget(detail_card)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setSizes([340, 860])
        root.addWidget(self.splitter, 4)

        self.log_panel = (
            self._log_panel if self._log_panel is not None else LogPanel(self)
        )
        self.log_panel.setMinimumHeight(140)
        root.addWidget(self.log_panel, 1)

    def _connect_controls(self):
        self.back_button.clicked.connect(self.backRequested.emit)
        self.export_html_button.clicked.connect(lambda: self.export_html())
        self.open_folder_button.clicked.connect(lambda: self.open_folder())
        self.capture_list.currentRowChanged.connect(self._on_capture_selected)
        self.analyze_button.clicked.connect(self._emit_analyze)

    def _emit_analyze(self):
        if self.report is None:
            return
        scene = str(_field(self.report, "scene", "") or "").strip()
        if scene:
            self.analyzeRequested.emit(scene)

    # ---------------------------------------------------------------- helpers

    def _set_status(self, text):
        text = str(text)
        set_status_pill(self.status_label, text, status_state(text))

    def retranslate(self):
        if self.log_counts:
            for row, (title, _count) in enumerate(self.log_counts):
                item = self.log_table.item(row, 0)
                if item is not None:
                    item.setText(i18n.translate_text(str(title)))
        if self._presentation is not None and self.report is not None:
            try:
                self._build_presentation_sections(self._presentation)
            except Exception:
                logger.exception("retranslate report presentation failed")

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

    def set_report(self, report):
        """Render ``report`` (metadata, presentation, logs and captures)."""
        report = _as_report(report)
        self.report = report
        self.current_capture_name = None
        self._capture_documents = {}
        self._capture_paths = {}
        self._capture_kinds = {}
        self.current_time = None
        self.current_point = None
        self.current_hotspot = None
        self.current_category = None
        self._capture_seq += 1
        self._capture_token = None
        self._prefetch_seq += 1
        self._pending_capture_seek = None
        try:
            self._sections_refresh_timer.stop()
        except Exception:
            pass
        if report is None:
            self.title_label.setText("未加载报告")
            self.meta_label.setText("")
            self.summary_strip.set_report(None)
            self._build_presentation_sections(None)
            self.analyze_button.setEnabled(False)
            self._populate_logs({})
            self._populate_captures([])
            self.capture_detail.clear()
            self._set_status("未加载报告")
            return

        scene = str(_field(report, "scene", "") or "未命名报告")
        metadata = _field(report, "metadata", {}) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        else:
            metadata = dict(metadata)
        result = _field(report, "result", {}) or {}
        if isinstance(result, dict):
            for key, value in result.items():
                metadata.setdefault(key, value)
        self.title_label.setText(scene)

        time_range = _field(report, "time_range", {}) or {}
        if not isinstance(time_range, dict):
            time_range = {}
        try:
            minimum = float(time_range.get("min", 0.0) or 0.0)
            maximum = float(time_range.get("max", 0.0) or 0.0)
        except (TypeError, ValueError):
            minimum = maximum = 0.0
        if maximum > 0 or minimum != maximum:
            range_text = "{:.2f} – {:.2f} 秒".format(minimum, maximum)
        else:
            range_text = "--"
        fields = [
            ("应用", metadata.get("app")),
            ("平台", metadata.get("platform")),
            ("设备", metadata.get("devices")),
            ("创建时间", metadata.get("ctime")),
        ]
        parts = [
            "{}: {}".format(label, value if value not in (None, "") else "--")
            for label, value in fields
        ]
        parts.append("时间范围: {}".format(range_text))
        self.meta_label.setText(i18n.translate_text("  |  ".join(parts)))

        presentation = self._presentation_for(report)
        self._presentation = presentation
        self.summary_strip.set_report(report, presentation)
        self._build_presentation_sections(presentation)
        self.analyze_button.setEnabled(bool(str(_field(report, "scene", "") or "").strip()))

        self._populate_logs(_field(report, "logs", {}) or {})
        self._populate_captures(_field(report, "captures", []) or [])
        if presentation.report_type == "memory":
            self._prefetch_memory_captures()
        self._set_status("已加载报告: {}".format(scene))

    # -------------------------------------------------------- presentation

    def _presentation_for(self, report):
        if report is None:
            return None
        if isinstance(report, dict):
            raw = report.get("presentation")
        else:
            raw = getattr(report, "presentation", None)
        presentation = self._coerce_presentation(raw)
        if presentation is not None:
            return presentation
        try:
            data = report.to_dict() if hasattr(report, "to_dict") else report
            return build_presentation(data)
        except Exception:
            logger.exception("build report presentation failed")
            return ReportPresentation(
                report_type="incomplete",
                health="incomplete",
                completeness={"status": "incomplete", "missing": [], "missing_count": 0},
                kpis=[],
                charts={},
                compositions={},
                hotspots=[],
                evidence=[],
                recommendations=["报告缺少可读数据，请确认采集是否完整完成"],
                summary="不完整 · 无可读报告数据",
            )

    @staticmethod
    def _coerce_presentation(value):
        if isinstance(value, ReportPresentation):
            return value
        if value is None:
            return None
        if not isinstance(value, dict):
            mapping = _profile_mapping(value)
            if mapping:
                value = mapping
            else:
                return None
        if not value or "report_type" not in value:
            return None
        try:
            report_type = str(value.get("report_type") or "incomplete")
            health = str(value.get("health") or "incomplete")
            completeness = (
                dict(value.get("completeness"))
                if isinstance(value.get("completeness"), dict)
                else {}
            )
            summary = str(value.get("summary") or "")
            if not summary:
                summary = report_summary_text(report_type, completeness, health)
            return ReportPresentation(
                report_type=report_type,
                health=health,
                completeness=completeness,
                kpis=[
                    dict(item)
                    for item in (value.get("kpis") or [])
                    if isinstance(item, dict)
                ],
                charts={
                    str(key): dict(item)
                    for key, item in (value.get("charts") or {}).items()
                    if isinstance(item, dict)
                },
                compositions={
                    str(key): dict(item)
                    for key, item in (value.get("compositions") or {}).items()
                    if isinstance(item, dict)
                },
                hotspots=[
                    dict(item)
                    for item in (value.get("hotspots") or [])
                    if isinstance(item, dict)
                ],
                evidence=[
                    dict(item)
                    for item in (value.get("evidence") or [])
                    if isinstance(item, dict)
                ],
                recommendations=[
                    str(item)
                    for item in (value.get("recommendations") or [])
                    if item not in (None, "")
                ],
                summary=summary,
            )
        except Exception:
            logger.exception("coerce report presentation failed")
            return None

    def _clear_sections(self):
        while self.presentation_layout.count():
            item = self.presentation_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._section_widgets = []
        self._section_context = {}
        self.kpi_tiles = {}
        self.kpi_values = {}
        self.chart_widgets = {}
        self.composition_charts = {}
        self.pie_charts = self.composition_charts
        self.hotspot_tables = []
        self.hotspot_table = None
        self.evidence_panel = None
        self.overview_labels = {}
        self.time_position_label = None
        self.current_time_label = None
        self.kpi_section = None

    def _add_section(self, widget):
        self.presentation_layout.addWidget(widget)
        self._section_widgets.append(widget)
        return widget

    def _new_card(self, object_name, title=""):
        card = Card(
            self.presentation_content, margins=(14, 10, 14, 12), spacing=8
        )
        card.setObjectName(object_name)
        if title:
            card.layout().addWidget(
                section_header(i18n.translate_text(title), parent=card)
            )
        return card

    def _build_presentation_sections(self, presentation):
        """Rebuild all typed presentation sections for ``presentation``."""
        if presentation is None:
            self._clear_sections()
            self._presentation = None
            self.presentation_scroll.setVisible(False)
            return []
        parsed = (
            presentation
            if isinstance(presentation, ReportPresentation)
            else self._coerce_presentation(presentation)
        )
        if parsed is None and self.report is not None:
            parsed = self._presentation_for(self.report)
        if parsed is None or self.report is None:
            self._clear_sections()
            self.presentation_scroll.setVisible(False)
            return []
        self._presentation = parsed
        scroll_bar = self.presentation_scroll.verticalScrollBar()
        scroll_value = scroll_bar.value()
        selected_hotspot = self.current_hotspot
        self._clear_sections()
        report_type = parsed.report_type or "incomplete"
        self._build_overview_section(parsed)
        if report_type == "performance":
            self._build_performance_sections(parsed)
        elif report_type == "memory":
            self._build_memory_sections(parsed)
        elif report_type == "unity_frame":
            self._build_unity_sections(parsed)
        elif report_type == "gpu_frame":
            self._build_gpu_sections(parsed)
        elif report_type == "unified_frame":
            self._build_unified_sections(parsed)
        else:
            self._build_incomplete_sections(parsed)
        self._build_evidence_section(
            parsed, self._section_context.get("extra_evidence") or []
        )
        self._restore_hotspot_selection(selected_hotspot)
        if self.current_time is not None:
            self._update_time_position()
        self.presentation_scroll.setVisible(True)
        self._restore_presentation_scroll(scroll_value)
        QTimer.singleShot(
            0, lambda value=scroll_value: self._restore_presentation_scroll(value)
        )
        return list(self._section_widgets)

    def _schedule_presentation_refresh(self):
        if self._closed:
            return
        if not self._sections_refresh_timer.isActive():
            self._sections_refresh_timer.start(0)

    def _flush_presentation_refresh(self):
        try:
            self._sections_refresh_timer.stop()
        except Exception:
            pass
        if self._closed or self._presentation is None or self.report is None:
            return
        try:
            self._build_presentation_sections(self._presentation)
        except Exception:
            logger.exception("failed to refresh presentation sections")

    def _restore_presentation_scroll(self, value):
        if self._closed:
            return
        bar = self.presentation_scroll.verticalScrollBar()
        bar.setValue(min(max(0, int(value)), bar.maximum()))

    def _restore_hotspot_selection(self, hotspot):
        table = self.hotspot_table
        if table is None or not isinstance(hotspot, dict):
            return
        for row in range(table.rowCount()):
            item = table.hotspot_at(row)
            if not isinstance(item, dict):
                continue
            if item == hotspot:
                table.selectRow(row)
                table.setCurrentCell(row, 0)
                return
            if (
                hotspot.get("event_index") is not None
                and item.get("event_index") == hotspot.get("event_index")
                and item.get("type") == hotspot.get("type")
            ):
                table.selectRow(row)
                table.setCurrentCell(row, 0)
                return

    def _completeness_text(self, completeness):
        completeness = completeness if isinstance(completeness, dict) else {}
        status = str(completeness.get("status") or "")
        labels = {
            "complete": "完整",
            "partial": "部分",
            "incomplete": "不完整",
            "not_collected": "未采集",
        }
        base = labels.get(status, "未采集")
        parts = ["{}: {}".format(i18n.translate_text("完整度"), i18n.translate_text(base))]
        coverage = completeness.get("coverage")
        if coverage is not None:
            try:
                parts.append(
                    "{}: {}%".format(
                        i18n.translate_text("覆盖率"),
                        int(round(float(coverage) * 100)),
                    )
                )
            except (TypeError, ValueError):
                pass
        elif status in ("incomplete", "not_collected"):
            parts.append(i18n.translate_text("未采集"))
        missing_count = completeness.get("missing_count")
        if missing_count:
            parts.append("{}: {}".format(i18n.translate_text("缺失"), missing_count))
        return " · ".join(parts)

    def _build_overview_section(self, presentation):
        card = self._new_card("reportOverviewSection")
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        type_label = QLabel(card)
        type_label.setObjectName("reportTypeLabel")
        type_name = _REPORT_TYPE_LABELS.get(
            presentation.report_type, presentation.report_type or "不完整"
        )
        type_label.setText(
            "{}: {}".format(
                i18n.translate_text("报告类型"),
                i18n.translate_text(type_name),
            )
        )
        health_label = QLabel(card)
        health_label.setObjectName("reportHealthBadge")
        health_name = _HEALTH_LABELS.get(
            presentation.health, presentation.health or "未采集"
        )
        health_label.setText(
            "{}: {}".format(
                i18n.translate_text("健康度"),
                i18n.translate_text(health_name),
            )
        )
        health_colors = {
            "good": COLORS["success"],
            "warning": COLORS["warning"],
            "critical": COLORS["danger"],
            "incomplete": COLORS["subtle"],
        }
        health_label.setStyleSheet(
            "color: {}; font-weight: bold;".format(
                health_colors.get(presentation.health, COLORS["text_secondary"])
            )
        )
        completeness_label = QLabel(card)
        completeness_label.setObjectName("reportCompletenessLabel")
        completeness_label.setText(self._completeness_text(presentation.completeness))
        top.addWidget(type_label)
        top.addWidget(health_label)
        top.addWidget(completeness_label)
        top.addStretch(1)
        card.layout().addLayout(top)

        conclusion_label = QLabel(card)
        conclusion_label.setObjectName("reportConclusionLabel")
        conclusion_label.setWordWrap(True)
        conclusion_label.setText(
            i18n.translate_text(
                presentation.summary
                or report_summary_text(
                    presentation.report_type,
                    presentation.completeness,
                    presentation.health,
                )
            )
        )
        card.layout().addWidget(conclusion_label)

        recommendations_label = QLabel(card)
        recommendations_label.setObjectName("reportRecommendationsLabel")
        recommendations_label.setWordWrap(True)
        if presentation.recommendations:
            separator = i18n.tr("；", "; ")
            recommendations_label.setText(
                "{}: {}".format(
                    i18n.translate_text("建议"),
                    separator.join(
                        i18n.translate_text(str(item))
                        for item in presentation.recommendations
                    ),
                )
            )
        else:
            recommendations_label.setText(i18n.translate_text("暂无建议"))
        card.layout().addWidget(recommendations_label)

        time_label = QLabel(card)
        time_label.setObjectName("reportTimePositionLabel")
        time_label.setText(i18n.translate_text("当前定位: --"))
        card.layout().addWidget(time_label)
        self.time_position_label = time_label
        self.current_time_label = time_label
        self.overview_labels = {
            "type": type_label,
            "health": health_label,
            "completeness": completeness_label,
            "conclusion": conclusion_label,
            "recommendations": recommendations_label,
            "time": time_label,
        }
        self._add_section(card)

    # ------------------------------------------------------------------ KPI

    @staticmethod
    def _finite_value(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number != number or number in (float("inf"), float("-inf")):
            return None
        return number

    def _format_value_text(self, value, unit="", decimals=4):
        if value is None or value == "":
            return i18n.translate_text("未采集")
        unit = str(unit or "").strip()
        if unit == "个":
            unit = i18n.translate_text("个")
        if isinstance(value, bool):
            text = i18n.translate_text("是" if value else "否")
            return "{} {}".format(text, unit) if unit else text
        text = format_measurement(value, unit, decimals)
        if text is None or text == "":
            return i18n.translate_text("未采集")
        return i18n.translate_text(text)

    def _format_kpi_detail(self, detail):
        if not isinstance(detail, dict) or not detail:
            return ""
        parts = []
        for key, label in (
            ("p50", "P50"),
            ("p95", "P95"),
            ("slow_samples", "慢帧样本"),
            ("slow_ratio", "慢帧比例"),
            ("source", "来源"),
            ("read_mb", "读"),
            ("write_mb", "写"),
            ("event_index", "事件"),
        ):
            value = detail.get(key)
            if key in ("raw_value", "slow_ratio_raw") or value is None:
                continue
            if key == "slow_ratio":
                value = self._format_value_text(value, "ratio")
            parts.append("{}: {}".format(i18n.translate_text(label), value))
        return i18n.translate_text(" · ".join(parts))

    def _make_kpi_tile(self, kpi, index=0):
        key = str(kpi.get("key") or "metric_{}".format(index))
        tile = QFrame(self.presentation_content)
        tile.setObjectName("kpiTile")
        tile.setProperty("kpiKey", key)
        layout = QVBoxLayout(tile)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(2)

        title_label = QLabel(tile)
        title_label.setObjectName("kpiLabel_{}".format(key))
        title_label.setProperty("role", "sectionSubtitle")
        raw_label = str(kpi.get("label") or key)
        display_label = i18n.translate_text(raw_label)
        if (
            i18n.current_language() == "cn"
            and display_label != raw_label
            and raw_label.isascii()
        ):
            display_label = "{} ({})".format(display_label, raw_label)
        title_label.setText(display_label)
        value_label = QLabel(tile)
        value_label.setObjectName("kpiValue_{}".format(key))
        status = str(kpi.get("status") or "")
        if status == "not_collected":
            value_text = i18n.translate_text("未采集")
        else:
            value_text = self._format_value_text(
                kpi.get("value"), kpi.get("unit", "")
            )
        value_label.setText(value_text)
        value_label.setStyleSheet(
            "color: {}; font-size: 16px; font-weight: bold;".format(
                COLORS["subtle"]
                if status == "not_collected" or kpi.get("value") is None
                else COLORS["text"]
            )
        )
        layout.addWidget(title_label)
        layout.addWidget(value_label)
        detail = self._format_kpi_detail(kpi.get("detail"))
        if detail:
            detail_label = QLabel(detail, tile)
            detail_label.setObjectName("kpiDetail_{}".format(key))
            detail_label.setStyleSheet(
                "color: {}; font-size: 10px;".format(COLORS["subtle"])
            )
            layout.addWidget(detail_label)
        self.kpi_tiles[key] = tile
        self.kpi_values[key] = value_label
        return tile

    def _make_typed_kpi_section(
        self,
        primary_name,
        title,
        kpis,
        *,
        include_capture_alias=False,
    ):
        card = self._new_card(primary_name, title)
        if include_capture_alias:
            alias = QWidget(card)
            alias.setObjectName("captureKpiSection")
            alias_layout = QVBoxLayout(alias)
            alias_layout.setContentsMargins(0, 0, 0, 0)
            alias_layout.setSpacing(6)
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(8)
            grid.setVerticalSpacing(8)
            alias_layout.addLayout(grid)
            card.layout().addWidget(alias)
        else:
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(8)
            grid.setVerticalSpacing(8)
            card.layout().addLayout(grid)
        for index, kpi in enumerate(kpis):
            tile = self._make_kpi_tile(kpi, index)
            grid.addWidget(tile, index // 4, index % 4)
        self._add_section(card)
        self.kpi_section = card
        return card

    # -------------------------------------------------------------- charts

    def _make_chart(
        self,
        parent,
        key,
        title,
        series,
        references=None,
        annotations=None,
    ):
        frame = QFrame(parent)
        frame.setObjectName("chartCard_{}".format(key))
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        chart = LineChartWidget(frame)
        chart.setObjectName("{}TrendChart".format(key))
        chart.setProperty("chartKey", key)
        chart.set_title(i18n.translate_text(title))
        chart.set_series(series or [])
        if references:
            chart.set_reference_lines(references)
        if annotations:
            chart.set_annotations(annotations)
        chart.pointActivated.connect(self._on_chart_point_activated)
        layout.addWidget(chart, 1)
        if not chart.has_data():
            empty = QLabel(i18n.translate_text("未采集"), frame)
            empty.setObjectName("chartEmptyStatus")
            empty.setAlignment(Qt.AlignCenter)
            layout.addWidget(empty)
        self.chart_widgets[key] = chart
        return frame

    @staticmethod
    def _chart_series(payload):
        if not isinstance(payload, dict):
            return []
        return list(payload.get("series") or [])

    @staticmethod
    def _chart_references(payload):
        if not isinstance(payload, dict):
            return []
        return list(payload.get("references") or [])

    def _series_y_at(self, series, time_value):
        """Return the y value of ``series`` at/near ``time_value`` (any series)."""
        target = self._finite_value(time_value)
        if target is None:
            return None
        best = None
        for item in series or []:
            if not isinstance(item, dict):
                continue
            for point in item.get("points") or []:
                if not isinstance(point, dict):
                    continue
                px = self._finite_value(point.get("x"))
                py = self._finite_value(point.get("y"))
                if px is None or py is None:
                    continue
                diff = abs(px - target)
                if diff <= 1e-6:
                    return py
                if best is None or diff < best[0]:
                    best = (diff, py)
        if best is not None and best[0] <= 0.05:
            return best[1]
        return None

    @staticmethod
    def _axis_annotation(item, x, y, unit=None):
        annotation = dict(item)
        annotation["x"] = x
        annotation["y"] = y
        annotation["value"] = y
        if unit:
            annotation["unit"] = unit
        annotation.pop("time", None)
        return annotation

    def _build_trend_section(self, charts, hotspots):
        section = self._new_card("performanceTrendSection", "趋势图")
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        section.layout().addLayout(grid)

        charts = charts if isinstance(charts, dict) else {}
        fps_payload = charts.get("fps") or {}
        jank_payload = charts.get("jank") or {}
        frame_payload = charts.get("frame_time") or {}
        memory_payload = charts.get("memory") or {}
        thermal_payload = charts.get("thermal") or {}

        fps_series = self._chart_series(fps_payload)
        jank_series = self._chart_series(jank_payload)
        memory_series = self._chart_series(memory_payload)
        thermal_series = self._chart_series(thermal_payload)

        frame_series = self._chart_series(frame_payload)
        frame_fallback = False
        if not frame_series:
            frame_series = self._chart_series(charts.get("cpu")) + self._chart_series(
                charts.get("gpu")
            )
            frame_fallback = bool(frame_series)
        frame_unit = "%" if frame_fallback else (
            str(frame_payload.get("unit") or "ms") if isinstance(frame_payload, dict) else "ms"
        )
        frame_refs = self._chart_references(frame_payload) or self._chart_references(
            charts.get("cpu") or {}
        )
        memory_unit = (
            str(memory_payload.get("unit") or "MB")
            if isinstance(memory_payload, dict)
            else "MB"
        )

        fps_annotations = []
        jank_annotations = []
        frame_annotations = []
        memory_annotations = []
        thermal_annotations = []
        for item in hotspots or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            time_value = self._point_time(item)
            value = self._finite_value(item.get("value"))
            if kind == "slow_frame":
                if time_value is not None and value is not None:
                    fps_annotations.append(
                        self._axis_annotation(item, time_value, value)
                    )
                matched = self._series_y_at(frame_series, time_value)
                if matched is not None:
                    frame_item = self._axis_annotation(
                        item, time_value, matched, frame_unit
                    )
                    # FPS threshold is a different unit; do not show it on ms/%.
                    frame_item.pop("threshold", None)
                    frame_annotations.append(frame_item)
            elif kind == "frame_time":
                if time_value is not None and value is not None:
                    frame_annotations.append(
                        self._axis_annotation(item, time_value, value, frame_unit)
                    )
            elif kind == "jank":
                if time_value is not None and value is not None:
                    jank_annotations.append(
                        self._axis_annotation(
                            item, time_value, value, item.get("unit") or "次"
                        )
                    )
            elif kind == "memory_growth":
                total = self._series_y_at(memory_series, time_value)
                if time_value is not None and total is not None:
                    annotation = self._axis_annotation(
                        item, time_value, total, memory_unit
                    )
                    annotation["growth"] = value
                    memory_annotations.append(annotation)
            elif kind == "thermal":
                if time_value is not None and value is not None:
                    thermal_annotations.append(
                        self._axis_annotation(item, time_value, value)
                    )
        specs = [
            (
                "fps",
                "FPS 趋势",
                fps_series,
                self._chart_references(fps_payload),
                fps_annotations,
            ),
            (
                "jank",
                "Jank 趋势",
                jank_series,
                self._chart_references(jank_payload),
                jank_annotations,
            ),
            (
                "frame_time",
                "CPU / GPU 使用率 (%)"
                if frame_fallback
                else "CPU / GPU / Render 帧耗时",
                frame_series,
                frame_refs,
                frame_annotations,
            ),
            (
                "memory",
                "内存趋势",
                memory_series,
                self._chart_references(memory_payload),
                memory_annotations,
            ),
            (
                "thermal",
                "温度趋势",
                thermal_series,
                self._chart_references(thermal_payload),
                thermal_annotations,
            ),
        ]
        for index, (key, title, series, references, annotations) in enumerate(specs):
            frame = self._make_chart(
                section,
                key,
                title,
                series,
                references=references,
                annotations=annotations,
            )
            grid.addWidget(frame, index // 2, index % 2)
        frame_chart = self.chart_widgets.get("frame_time")
        if frame_chart is not None:
            self.chart_widgets.setdefault("cpu", frame_chart)
            self.chart_widgets.setdefault("gpu", frame_chart)
            self.chart_widgets.setdefault("render", frame_chart)
        self._add_section(section)

    def _build_composition_section(self, specs):
        section = self._new_card("compositionSection", "构成")
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        section.layout().addLayout(grid)
        for index, (key, title, items) in enumerate(specs):
            frame = QFrame(section)
            frame.setObjectName("pieCard_{}".format(key))
            layout = QVBoxLayout(frame)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(4)
            pie = PieChartWidget(frame)
            pie.setObjectName("{}PieChart".format(key))
            pie.setProperty("chartKey", key)
            pie.set_title(i18n.translate_text(title))
            pie.set_data(items or [])
            pie.categorySelected.connect(
                lambda label, chart_key=key: self._on_pie_category_activated(
                    label, chart_key
                )
            )
            layout.addWidget(pie, 1)
            if not pie.data():
                empty = QLabel(i18n.translate_text("未采集"), frame)
                empty.setObjectName("pieEmptyStatus")
                empty.setAlignment(Qt.AlignCenter)
                layout.addWidget(empty)
            self.composition_charts[key] = pie
            grid.addWidget(frame, index // 2, index % 2)
        self.pie_charts = self.composition_charts
        self._add_section(section)

    @staticmethod
    def _composition_items(composition):
        if not isinstance(composition, dict):
            return []
        items = composition.get("items")
        if not isinstance(items, (list, tuple)):
            return []
        result = []
        for item in items:
            if not isinstance(item, dict):
                continue
            value = item.get("value")
            label = item.get("label") or item.get("key") or item.get("name")
            if value is None or not label:
                continue
            result.append(
                {
                    "label": str(label),
                    "value": value,
                    "status": composition.get("status") or "ok",
                }
            )
        return result

    # ------------------------------------------------------------- hotspots

    def _build_hotspot_section(self, hotspots, *, empty_text="未采集"):
        card = self._new_card("hotspotSection", "热点实例")
        table = HotspotTable(card)
        table.set_hotspots(hotspots or [])
        table.hotspotActivated.connect(self._on_hotspot_activated)
        card.layout().addWidget(table, 1)
        if not hotspots:
            empty = QLabel(i18n.translate_text(empty_text), card)
            empty.setObjectName("hotspotEmptyLabel")
            empty.setAlignment(Qt.AlignCenter)
            card.layout().addWidget(empty)
        self.hotspot_table = table
        self.hotspot_tables.append(table)
        self._add_section(card)
        return card

    # ------------------------------------------------------------- evidence

    def _scene_dir(self):
        report = self.report
        if report is None:
            return ""
        scene = str(_field(report, "scene", "") or "")
        path = str(_field(report, "path", "") or "")
        if path:
            absolute = os.path.abspath(path)
            if scene and os.path.basename(absolute) == scene:
                return absolute
            if scene:
                candidate = os.path.join(absolute, scene)
                if os.path.isdir(candidate):
                    return candidate
            if os.path.isdir(absolute):
                return absolute
        report_dir = self._report_dir()
        if report_dir and scene:
            candidate = os.path.join(report_dir, scene)
            if os.path.isdir(candidate):
                return candidate
        return path

    def _safe_scene_path(self, value):
        """Resolve ``value`` inside the report scene directory, or return ""."""
        scene_dir = self._scene_dir()
        if not scene_dir or value is None:
            return ""
        text = str(value).strip()
        if not text:
            return ""
        expanded = os.path.expanduser(text)
        if os.path.isabs(expanded):
            candidate = os.path.abspath(expanded)
        else:
            candidate = os.path.abspath(os.path.join(scene_dir, expanded))
        try:
            scene_real = os.path.realpath(scene_dir)
            candidate_real = os.path.realpath(candidate)
            if os.path.commonpath([scene_real, candidate_real]) != scene_real:
                return ""
        except (OSError, ValueError):
            return ""
        return candidate

    def _guess_evidence_path(self, entry):
        scene_dir = self._scene_dir()
        kind = str(entry.get("kind") or "").strip().lower()
        name = str(
            entry.get("name") or entry.get("label") or entry.get("title") or ""
        ).strip()
        if not name:
            return ""

        def exists(relative):
            safe = self._safe_scene_path(relative)
            return bool(safe and os.path.exists(safe))

        def first_existing(candidates):
            for candidate in candidates:
                if exists(candidate):
                    return candidate
            return ""

        # Prefer explicit capture entries from the current report.
        captures = _field(self.report, "captures", []) or []
        for capture in captures:
            if not isinstance(capture, dict):
                continue
            cap_name = str(capture.get("name") or "").strip()
            if not cap_name or cap_name != name:
                continue
            rel = str(capture.get("path") or "").strip()
            if rel and self._safe_scene_path(rel):
                return rel
            candidates = []
            if kind in ("unified", "unified_frame") or cap_name.startswith(
                "unified_frame_"
            ):
                candidates.extend(
                    [os.path.join("unified", cap_name), cap_name]
                )
            elif kind in ("gpu", "gpu_frame"):
                cap_dir = os.path.join("gpu", cap_name)
                candidates.extend(
                    [
                        os.path.join(cap_dir, "capture.json"),
                        cap_dir,
                    ]
                )
            elif kind in ("memory", "memory_snapshot"):
                candidates.extend(
                    [os.path.join("unity", cap_name), cap_name]
                )
            else:
                candidates.extend(
                    [os.path.join("unity", cap_name), cap_name]
                )
            found = first_existing(candidates)
            if found:
                return found
            if candidates and self._safe_scene_path(candidates[0]):
                return candidates[0]
            return ""

        if kind in ("log", "logs"):
            lower_name = name.lower()
            if lower_name == "cpu_core" and scene_dir:
                try:
                    cpu_files = sorted(
                        filename
                        for filename in os.listdir(scene_dir)
                        if re.fullmatch(r"cpu\d+\.log", filename, re.IGNORECASE)
                    )
                except OSError:
                    cpu_files = []
                found = first_existing(cpu_files)
                return found
            if lower_name in _LOG_KEY_FILES:
                mapped = _LOG_KEY_FILES.get(lower_name) or ()
                found = first_existing(mapped)
                if found:
                    return found
                if lower_name == "thermal" and scene_dir:
                    try:
                        thermal_files = sorted(
                            filename
                            for filename in os.listdir(scene_dir)
                            if filename.lower().startswith("thermal")
                            and filename.lower().endswith(".log")
                        )
                    except OSError:
                        thermal_files = []
                    return first_existing(thermal_files)
                return ""
            if "." in name:
                if exists(name):
                    return name
            lower_dir = os.path.join(scene_dir, name) if scene_dir else ""
            if lower_dir and os.path.isdir(lower_dir):
                return name
            candidates = [name + ".log", name + ".json"]
            found = first_existing(candidates)
            if found:
                return found
            return ""
        if "." in name or "/" in name or "\\" in name:
            if exists(name):
                return name
            return ""
        return ""

    def _collect_evidence(self, presentation, extra_evidence=None):
        raw = list(getattr(presentation, "evidence", []) or [])
        for item in extra_evidence or []:
            if isinstance(item, dict):
                raw.append(item)
        result = []
        seen = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            path = str(entry.get("path") or "").strip()
            if path and not self._safe_scene_path(path):
                # Reject absolute paths or ../ traversal outside the scene.
                path = ""
                entry["path"] = ""
            if not path:
                guessed = self._guess_evidence_path(entry)
                if guessed and self._safe_scene_path(guessed):
                    entry["path"] = guessed
            if not entry.get("path"):
                entry["available"] = False
                if not entry.get("status"):
                    entry["status"] = "unavailable"
            if not entry.get("label"):
                label = (
                    entry.get("name")
                    or entry.get("title")
                    or entry.get("kind")
                    or ""
                )
                if label:
                    entry["label"] = str(label)
            key = (
                str(entry.get("kind") or ""),
                str(entry.get("name") or ""),
                str(entry.get("path") or ""),
                str(entry.get("label") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(entry)
        return result

    def _build_evidence_section(self, presentation, extra_evidence=None):
        card = self._new_card("evidenceSection", "证据与原始数据")
        evidence = self._collect_evidence(presentation, extra_evidence)
        panel = ReportEvidencePanel(card, base_dir=self._scene_dir())
        panel.set_evidence(evidence, base_dir=self._scene_dir())
        panel.evidenceActivated.connect(self._on_evidence_activated)
        card.layout().addWidget(panel)
        self.evidence_panel = panel
        self._section_context["evidence"] = evidence
        self._add_section(card)

    def _resolve_entry_path(self, entry):
        path = str(entry.get("path") or "").strip()
        if not path:
            path = self._guess_evidence_path(entry)
        if not path:
            return ""
        return self._safe_scene_path(path)

    def _open_evidence_file(self, path):
        opener = self._path_opener
        if opener is not None:
            try:
                result = opener(path)
                if result is not False:
                    return True
            except Exception:
                logger.exception("evidence opener failed")
        try:
            opened = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
        except Exception:
            logger.exception("open evidence failed")
            opened = False
        if opened:
            return True
        return open_in_file_manager(path, opener=self._folder_opener)

    def _open_evidence_target(self, path):
        if os.path.isdir(path):
            opener = self._path_opener
            if opener is not None:
                try:
                    result = opener(path)
                    if result is not False:
                        return True
                except Exception:
                    logger.exception("evidence directory opener failed")
            return open_in_file_manager(path, opener=self._folder_opener)
        return self._open_evidence_file(path)

    def _on_evidence_activated(self, entry):
        if not isinstance(entry, dict):
            return
        path = self._resolve_entry_path(entry)
        label = str(
            entry.get("label") or entry.get("name") or entry.get("title") or ""
        ).strip()
        if not path:
            self._set_status("找不到证据文件")
            self._log("[错误] 找不到证据文件: {}".format(label or entry.get("kind")))
            return
        if not os.path.exists(path):
            self._set_status("证据文件不存在")
            self._log("[错误] 证据文件不存在: {}".format(path))
            return
        opened = self._open_evidence_target(path)
        if opened:
            self._set_status("已打开证据: {}".format(os.path.basename(path)))
            self._log("打开证据: {}".format(path))
        else:
            self._set_status("无法打开证据")
            self._log("[错误] 无法打开证据: {}".format(path))

    # -------------------------------------------------------- typed layouts

    def _build_performance_sections(self, presentation):
        kpis = list(presentation.kpis or [])
        self._make_typed_kpi_section(
            "performanceKpiSection", "关键指标", kpis
        )
        charts = presentation.charts if isinstance(presentation.charts, dict) else {}
        hotspots = list(presentation.hotspots or [])
        growth = memory_growth_hotspot(presentation)
        if growth is not None:
            hotspots.append(growth)
        self._build_trend_section(charts, hotspots)
        compositions = (
            presentation.compositions
            if isinstance(presentation.compositions, dict)
            else {}
        )
        specs = []
        for key, title in (
            ("cpu", "CPU 构成"),
            ("memory", "内存构成"),
            ("network", "网络构成"),
            ("io", "IO 构成"),
        ):
            specs.append(
                (key, title, self._composition_items(compositions.get(key)))
            )
        self._build_composition_section(specs)
        completeness = (
            presentation.completeness
            if isinstance(presentation.completeness, dict)
            else {}
        )
        empty_text = (
            "未采集"
            if completeness.get("status") == "incomplete"
            else "未发现热点"
        )
        self._build_hotspot_section(hotspots, empty_text=empty_text)

    def _build_memory_sections(self, presentation):
        data = memory_metrics(self.report, self._capture_documents)
        kpis = list(data.get("kpis") or [])
        present_keys = {str(item.get("key")) for item in kpis}
        for item in presentation.kpis or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "")
            if key and key not in present_keys:
                kpis.append(dict(item))
                present_keys.add(key)
        self._make_typed_kpi_section(
            "memoryKpiSection",
            "内存指标",
            kpis,
            include_capture_alias=True,
        )

        diff = data.get("diff") if isinstance(data.get("diff"), dict) else {}
        diff_card = self._new_card("snapshotDiffSection", "快照对比")
        diff_grid = QGridLayout()
        diff_grid.setContentsMargins(0, 0, 0, 0)
        diff_grid.setHorizontalSpacing(10)
        diff_grid.setVerticalSpacing(6)
        diff_card.layout().addLayout(diff_grid)
        rows = diff.get("rows") or []
        if not rows:
            rows = [
                {
                    "key": "pss_total",
                    "label": "Total PSS",
                    "before": None,
                    "after": None,
                    "delta": None,
                    "unit": "KB",
                }
            ]
        for index, row in enumerate(rows):
            label = QLabel(i18n.translate_text(str(row.get("label") or "")), diff_card)
            label.setProperty("role", "sectionSubtitle")
            delta = row.get("delta")
            if delta is None:
                value_text = i18n.translate_text("未采集")
            else:
                unit = row.get("unit")
                before = self._format_value_text(row.get("before"), unit)
                after = self._format_value_text(row.get("after"), unit)
                if delta > 0:
                    delta_text = "{} +{}".format(
                        i18n.translate_text("增长"),
                        self._format_value_text(abs(delta), unit),
                    )
                elif delta < 0:
                    delta_text = "{} -{}".format(
                        i18n.translate_text("下降"),
                        self._format_value_text(abs(delta), unit),
                    )
                else:
                    delta_text = "0"
                value_text = "{} → {} ({})".format(
                    before, after, delta_text
                )
            value_label = QLabel(value_text, diff_card)
            value_label.setObjectName(
                "snapshotDiff_{}".format(row.get("key") or index)
            )
            diff_grid.addWidget(label, index, 0)
            diff_grid.addWidget(value_label, index, 1)
        if diff.get("status") != "ok":
            empty = QLabel(i18n.translate_text("未采集"), diff_card)
            empty.setObjectName("snapshotDiffEmpty")
            diff_card.layout().addWidget(empty)
        self._add_section(diff_card)

        trend_card = self._new_card("snapshotTrendSection", "快照趋势")
        trend_series = data.get("trend_series") or []
        chart = LineChartWidget(trend_card)
        chart.setObjectName("snapshotTrendChart")
        chart.set_title(i18n.translate_text("快照趋势"))
        chart.set_series(trend_series)
        chart.pointActivated.connect(self._on_chart_point_activated)
        trend_card.layout().addWidget(chart, 1)
        if not chart.has_data():
            empty = QLabel(i18n.translate_text("未采集"), trend_card)
            empty.setObjectName("chartEmptyStatus")
            trend_card.layout().addWidget(empty)
        self.chart_widgets["snapshot_trend"] = chart
        self._add_section(trend_card)

        self._build_composition_section(
            [("memory", "内存分层", data.get("composition") or [])]
        )
        self._build_hotspot_section(
            data.get("hotspots") or [],
            empty_text=(
                "未采集"
                if (data.get("diff") or {}).get("status") != "ok"
                else "未发现热点"
            ),
        )

    def _build_unity_sections(self, presentation):
        data = unity_capture_metrics(
            self.report,
            self._capture_documents,
            self._scene_dir(),
            selected_name=self.current_capture_name,
        )
        kpis = list(data.get("kpis") or [])
        present_keys = {str(item.get("key")) for item in kpis}
        for item in presentation.kpis or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "")
            if key and key not in present_keys:
                kpis.append(dict(item))
                present_keys.add(key)
        self._make_typed_kpi_section(
            "unityKpiSection",
            "Unity 抓帧指标",
            kpis,
            include_capture_alias=True,
        )
        self._build_composition_section(
            [("events", "事件类型构成", data.get("composition") or [])]
        )

        slow_card = self._new_card("unitySlowestSection", "最慢事件")
        slow_events = data.get("slow_events") or []
        table = QTableWidget(0, 6, slow_card)
        table.setObjectName("unitySlowestTable")
        table.setHorizontalHeaderLabels(
            [
                i18n.translate_text("序号"),
                i18n.translate_text("类型"),
                i18n.translate_text("名称"),
                "Draws",
                i18n.translate_text("顶点"),
                i18n.translate_text("耗时"),
            ]
        )
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setAlternatingRowColors(True)
        table.setRowCount(len(slow_events))
        for row, event in enumerate(slow_events):
            values = [
                str(event.get("index") if event.get("index") is not None else "--"),
                str(event.get("type_name") or event.get("kind") or "--"),
                str(event.get("name") or "--"),
                str(event.get("draws") if event.get("draws") is not None else "--"),
                str(
                    event.get("vertices")
                    if event.get("vertices") is not None
                    else "--"
                ),
                self._format_value_text(event.get("duration_ms"), "ms")
                if event.get("duration_ms") is not None
                else i18n.translate_text("未采集"),
            ]
            for column, value in enumerate(values):
                table.setItem(row, column, QTableWidgetItem(value))
        table.horizontalHeader().setStretchLastSection(True)
        slow_card.layout().addWidget(table, 1)
        if not slow_events:
            empty = QLabel(i18n.translate_text("未采集"), slow_card)
            empty.setObjectName("unitySlowestEmpty")
            slow_card.layout().addWidget(empty)
        self._add_section(slow_card)

        shot_card = self._new_card("screenshotSection", "截图")
        shot_label = QLabel(shot_card)
        shot_label.setObjectName("screenshotLabel")
        shot_label.setAlignment(Qt.AlignCenter)
        shot_label.setWordWrap(True)
        screenshot = data.get("screenshot")
        pixmap = QPixmap()
        if isinstance(screenshot, dict) and screenshot.get("file"):
            candidates = [
                os.path.join("unity", screenshot["file"]),
                screenshot["file"],
            ]
            for relative in candidates:
                candidate = self._safe_scene_path(relative)
                if candidate and os.path.isfile(candidate):
                    pixmap = QPixmap(candidate)
                    if not pixmap.isNull():
                        break
        if not pixmap.isNull():
            shot_label.setPixmap(
                pixmap.scaledToWidth(
                    min(720, max(120, pixmap.width())), Qt.SmoothTransformation
                )
            )
            meta_parts = []
            if screenshot.get("width") and screenshot.get("height"):
                meta_parts.append(
                    "{} × {}".format(screenshot["width"], screenshot["height"])
                )
            if screenshot.get("event_index") is not None:
                meta_parts.append(
                    "{} #{}".format(
                        i18n.translate_text("事件"),
                        screenshot["event_index"],
                    )
                )
            if meta_parts:
                shot_label.setToolTip(" · ".join(meta_parts))
        else:
            shot_label.setText(i18n.translate_text("未采集"))
        shot_card.layout().addWidget(shot_label)
        self._add_section(shot_card)

    def _build_gpu_sections(self, presentation):
        data = gpu_capture_metrics(
            self.report,
            self._capture_documents,
            self._scene_dir(),
            self._capture_paths,
            selected_name=self.current_capture_name,
        )
        kpis = list(data.get("kpis") or [])
        present_keys = {str(item.get("key")) for item in kpis}
        for item in presentation.kpis or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "")
            if key and key not in present_keys:
                kpis.append(dict(item))
                present_keys.add(key)
        self._make_typed_kpi_section(
            "gpuKpiSection",
            "GPU 抓帧指标",
            kpis,
            include_capture_alias=True,
        )
        self._build_composition_section(
            [("stages", "阶段构成", data.get("composition") or [])]
        )
        self._build_hotspot_section(
            data.get("hotspots") or [],
            empty_text=(
                "未采集"
                if not data.get("hotspots")
                else "未发现热点"
            ),
        )

    def _build_unified_sections(self, presentation):
        data = unified_capture_metrics(
            self.report,
            self._capture_documents,
            self._scene_dir(),
            selected_name=self.current_capture_name,
        )
        kpis = list(data.get("kpis") or [])
        present_keys = {str(item.get("key")) for item in kpis}
        for item in presentation.kpis or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "")
            if key and key not in present_keys:
                kpis.append(dict(item))
                present_keys.add(key)
        self._make_typed_kpi_section(
            "unifiedKpiSection",
            "综合帧指标",
            kpis,
            include_capture_alias=True,
        )

        sync = data.get("sync") if isinstance(data.get("sync"), dict) else {}
        sync_card = self._new_card("unifiedSyncSection", "同帧校验")
        status_text = str(sync.get("status_text") or "")
        if not sync.get("status"):
            status_text = i18n.translate_text("未采集")
        status_label = QLabel(sync_card)
        status_label.setObjectName("unifiedSyncStatusLabel")
        status_label.setText(
            "{}: {}".format(
                i18n.translate_text("校验状态"),
                i18n.translate_text(status_text),
            )
        )
        mode = str(sync.get("mode") or "")
        mode_label = QLabel(sync_card)
        mode_label.setObjectName("unifiedSyncModeLabel")
        mode_label.setText(
            "{}: {}".format(
                i18n.translate_text("模式"),
                mode or i18n.translate_text("未采集"),
            )
        )
        frame_hash = sync.get("frame_hash")
        gpu_frame_index = sync.get("gpu_frame_index")
        ids_label = QLabel(sync_card)
        ids_label.setObjectName("unifiedFrameIdsLabel")
        ids_label.setText(
            "Unity Frame ID: {} · GPU Frame ID: {}".format(
                frame_hash
                if frame_hash is not None
                else i18n.translate_text("未采集"),
                gpu_frame_index
                if gpu_frame_index is not None
                else i18n.translate_text("未采集"),
            )
        )
        reason = str(sync.get("reason") or "")
        reason_label = QLabel(sync_card)
        reason_label.setObjectName("unifiedSyncReasonLabel")
        reason_label.setWordWrap(True)
        reason_label.setText(
            "{}: {}".format(
                i18n.translate_text("校验说明"),
                reason or i18n.translate_text("无"),
            )
        )
        helper = sync.get("helper") if isinstance(sync.get("helper"), dict) else {}
        helper_label = QLabel(sync_card)
        helper_label.setObjectName("unifiedSyncHelperLabel")
        if "available" not in helper or helper.get("available") is None:
            available_text = i18n.translate_text("未采集")
        elif helper.get("available"):
            available_text = i18n.translate_text("可用")
        else:
            available_text = i18n.translate_text("不适用")
        if "paused" not in helper or helper.get("paused") is None:
            paused_text = i18n.translate_text("未采集")
        elif helper.get("paused"):
            paused_text = i18n.translate_text("已暂停")
        else:
            paused_text = i18n.translate_text("不适用")
        helper_label.setText(
            "Helper: {} · {} · step={}".format(
                available_text,
                paused_text,
                helper.get("step_count")
                if helper.get("step_count") is not None
                else i18n.translate_text("未采集"),
            )
        )
        for widget in (
            status_label,
            mode_label,
            ids_label,
            reason_label,
            helper_label,
        ):
            sync_card.layout().addWidget(widget)
        self._add_section(sync_card)

        corr = data.get("correlation") if isinstance(data.get("correlation"), dict) else {}
        corr_card = self._new_card("unrelatedEventsSection", "无法关联事件")
        corr_label = QLabel(corr_card)
        corr_label.setObjectName("unrelatedEventsLabel")
        corr_label.setWordWrap(True)
        corr_status = str(corr.get("status") or "not_collected")
        corr_reason = str(corr.get("reason") or "")
        if corr_status == "not_collected":
            text = i18n.translate_text("未采集")
        elif corr_reason:
            text = "{}: {}".format(
                i18n.translate_text("无法关联事件"), corr_reason
            )
        else:
            text = "{}: {}".format(
                i18n.translate_text("无法关联事件"), corr_status
            )
        corr_label.setText(text)
        corr_card.layout().addWidget(corr_label)
        self._add_section(corr_card)
        self._section_context["extra_evidence"] = list(
            data.get("evidence") or []
        )

    def _build_incomplete_sections(self, presentation):
        card = self._new_card("incompleteSection", "缺失原因")
        completeness = (
            presentation.completeness
            if isinstance(presentation.completeness, dict)
            else {}
        )
        parts = []
        missing = completeness.get("missing") or []
        if isinstance(missing, (list, tuple)) and missing:
            parts.append(
                "{}: {}".format(
                    i18n.translate_text("缺失"),
                    ", ".join(str(item) for item in missing),
                )
            )
        recommendations = list(presentation.recommendations or [])
        if recommendations:
            separator = i18n.tr("；", "; ")
            parts.append(
                separator.join(
                    i18n.translate_text(str(item)) for item in recommendations
                )
            )
        if not parts:
            parts.append(
                i18n.translate_text("报告缺少可读数据，请确认采集是否完整完成")
            )
        reason_text = "{} · {}".format(
            i18n.translate_text("不完整"), " · ".join(parts)
        )
        label = QLabel(reason_text, card)
        label.setObjectName("incompleteReasonLabel")
        label.setWordWrap(True)
        card.layout().addWidget(label)
        missing_label = QLabel(card)
        missing_label.setObjectName("incompleteMissingLabel")
        coverage = completeness.get("coverage")
        coverage_text = i18n.translate_text("未采集")
        if coverage is not None:
            try:
                coverage_text = "{}%".format(int(round(float(coverage) * 100)))
            except (TypeError, ValueError, OverflowError):
                coverage_text = i18n.translate_text("未采集")
        missing_label.setText(
            "{}: {}".format(i18n.translate_text("覆盖率"), coverage_text)
        )
        card.layout().addWidget(missing_label)
        self._add_section(card)

    # --------------------------------------------------------------- linkage

    def _update_time_position(self):
        label = getattr(self, "time_position_label", None) or getattr(
            self, "current_time_label", None
        )
        if label is None:
            return
        if self.current_time is None:
            label.setText(i18n.translate_text("当前定位: --"))
            return
        label.setText(
            "{}: {} {}".format(
                i18n.translate_text("当前定位"),
                format_number(self.current_time, 2),
                i18n.translate_text("秒"),
            )
        )

    def _point_time(self, point):
        if not isinstance(point, dict):
            return None
        for key in ("time", "x", "timestamp", "t"):
            value = self._finite_value(point.get(key))
            if value is not None:
                return value
        return None

    def _on_chart_point_activated(self, point):
        if not isinstance(point, dict):
            point = {}
        self.current_point = dict(point)
        time_value = self._point_time(point)
        if time_value is not None:
            self.current_time = time_value
        label = str(
            point.get("label")
            or point.get("type_label")
            or point.get("type")
            or point.get("series")
            or point.get("name")
            or "图表"
        )
        parts = [i18n.translate_text("已定位")]
        if time_value is not None:
            parts.append(
                "{} {} {}".format(
                    "t=",
                    format_number(time_value, 2),
                    i18n.translate_text("秒"),
                )
            )
        parts.append(i18n.translate_text(label))
        value = self._finite_value(
            point.get("value", point.get("y"))
        )
        if value is not None:
            parts.append(
                self._format_value_text(value, point.get("unit", ""), 4)
            )
        capture_name = str(
            point.get("capture")
            or point.get("capture_name")
            or point.get("name")
            or ""
        ).strip()
        if capture_name and point.get("event_index") is not None:
            self._select_capture(capture_name)
        event_index = point.get("event_index")
        if event_index is not None:
            try:
                event_index = int(event_index)
            except (TypeError, ValueError):
                event_index = None
        seek_result = self._seek_capture(
            event_index=event_index,
            time=time_value,
            side=point.get("side"),
        )
        if seek_result is False:
            parts[0] = i18n.translate_text("未匹配抓取事件")
        self._update_time_position()
        message = " · ".join(parts)
        self._set_status(message)
        self._log("定位图表: {}".format(message))

    def _on_hotspot_activated(self, hotspot):
        if not isinstance(hotspot, dict):
            return
        self.current_hotspot = dict(hotspot)
        time_value = self._point_time(hotspot)
        if time_value is not None:
            self.current_time = time_value
        label = str(
            hotspot.get("type_label")
            or hotspot.get("label")
            or hotspot.get("type")
            or "热点"
        )
        parts = [i18n.translate_text("已定位")]
        if time_value is not None:
            parts.append(
                "t={} {}".format(
                    format_number(time_value, 2), i18n.translate_text("秒")
                )
            )
        parts.append(i18n.translate_text(label))
        value = self._finite_value(hotspot.get("value"))
        if value is not None:
            parts.append(
                self._format_value_text(value, hotspot.get("unit", ""), 4)
            )
        capture_name = str(
            hotspot.get("capture")
            or hotspot.get("capture_name")
            or hotspot.get("name")
            or ""
        ).strip()
        if capture_name:
            self._select_capture(capture_name)
        event_index = hotspot.get("event_index")
        if event_index is not None:
            try:
                event_index = int(event_index)
            except (TypeError, ValueError):
                event_index = None
        seek_result = self._seek_capture(
            event_index=event_index,
            time=time_value,
            side=hotspot.get("side"),
        )
        if seek_result is False:
            parts[0] = i18n.translate_text("未匹配抓取事件")
        self._update_time_position()
        message = " · ".join(parts)
        self._set_status(message)
        self._log("定位热点: {}".format(message))

    @staticmethod
    def _seek_call_kwargs(seek, event_index, time, side):
        """Build kwargs accepted by ``seek`` without retrying on TypeError."""
        kwargs = {"event_index": event_index, "time": time}
        try:
            signature = inspect.signature(seek)
        except (TypeError, ValueError):
            if side:
                kwargs["side"] = side
            return kwargs
        params = signature.parameters
        has_var_kw = any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in params.values()
        )
        if side and (has_var_kw or "side" in params):
            kwargs["side"] = side
        if not has_var_kw:
            if "event_index" not in params:
                kwargs.pop("event_index", None)
            if "time" not in params:
                kwargs.pop("time", None)
        return kwargs

    def _seek_capture(self, event_index=None, time=None, side=None):
        """Locate a capture event/time; return True/False when attempted.

        ``None`` means no capture event was available or the seek was queued
        until the selected capture finishes loading.
        """
        if event_index is None and time is None:
            return None
        detail = self.capture_detail
        seek = getattr(detail, "seek_event", None)
        if not callable(seek):
            seek = getattr(detail, "select_event", None)
        if not callable(seek):
            return None
        if getattr(detail, "kind", None) is None:
            if self.capture_list.count() == 0:
                return None
            self._pending_capture_seek = {
                "event_index": event_index,
                "time": time,
                "side": side,
                "capture_name": self.current_capture_name,
            }
            return None
        kwargs = self._seek_call_kwargs(seek, event_index, time, side)
        try:
            return bool(seek(**kwargs))
        except Exception:
            logger.exception("capture seek failed")
            return False

    def _apply_pending_capture_seek(self):
        pending = self._pending_capture_seek
        if not pending:
            return False
        self._pending_capture_seek = None
        target = pending.get("capture_name")
        if (
            target is not None
            and self.current_capture_name is not None
            and target != self.current_capture_name
        ):
            return False
        detail = self.capture_detail
        seek = getattr(detail, "seek_event", None)
        if not callable(seek):
            seek = getattr(detail, "select_event", None)
        if not callable(seek) or getattr(detail, "kind", None) is None:
            return False
        kwargs = self._seek_call_kwargs(
            seek,
            pending.get("event_index"),
            pending.get("time"),
            pending.get("side"),
        )
        try:
            return bool(seek(**kwargs))
        except Exception:
            logger.exception("pending capture seek failed")
            return False

    def _select_capture(self, name):
        for row in range(self.capture_list.count()):
            item = self.capture_list.item(row)
            if item is None:
                continue
            data = item.data(Qt.UserRole)
            if data is not None and str(data) == name:
                if self.capture_list.currentRow() != row:
                    self.capture_list.setCurrentRow(row)
                return True
        return False

    def _on_pie_category_activated(self, category, chart_key=""):
        self.current_category = str(category)
        message = "{}: {}".format(
            i18n.translate_text("已选择分类"), i18n.translate_text(str(category))
        )
        self._set_status(message)
        self._log("图表分类: {} ({})".format(category, chart_key))
        table = self.hotspot_table
        if table is not None:
            for row in range(table.rowCount()):
                hotspot = table.hotspot_at(row)
                if not isinstance(hotspot, dict):
                    continue
                names = {
                    str(hotspot.get("instance") or ""),
                    str(hotspot.get("label") or ""),
                    str(hotspot.get("type") or ""),
                    str(hotspot.get("source") or ""),
                }
                if category in names:
                    table.selectRow(row)
                    break

    # ------------------------------------------------------- logs/captures

    def _populate_logs(self, logs):
        counts = log_point_counts(logs if isinstance(logs, dict) else {})
        self.log_counts = counts
        self.log_table.clearContents()
        self.log_table.setRowCount(len(counts))
        for row, (title, count) in enumerate(counts):
            self.log_table.setItem(
                row, 0, QTableWidgetItem(i18n.translate_text(str(title)))
            )
            self.log_table.setItem(row, 1, QTableWidgetItem(str(count)))
        self.log_table.resizeColumnToContents(0)

    def _populate_captures(self, captures):
        self._capture_seq += 1
        self._capture_token = None
        self.capture_list.blockSignals(True)
        self.capture_list.clear()
        try:
            items = list(captures or [])
            for entry in items:
                name = str(_field(entry, "name", "") or "")
                if not name:
                    continue
                kind = str(_field(entry, "kind", "") or "other")
                if kind not in ("frame", "memory", "gpu", "unified"):
                    continue
                size = _field(entry, "size", None)
                kind_title = i18n.translate_text(
                    _CAPTURE_KIND_TITLES.get(kind, kind)
                )
                label = "{} · {} · {}".format(
                    name, kind_title, _fmt_size(size)
                )
                item = QListWidgetItem(label)
                item.setData(Qt.UserRole, name)
                item.setData(Qt.UserRole + 1, kind)
                self.capture_list.addItem(item)
            self.captures_label.setText(
                "抓取列表 ({})".format(self.capture_list.count())
            )
            if self.capture_list.count():
                self.capture_list.setCurrentRow(0)
        finally:
            self.capture_list.blockSignals(False)
        if self.capture_list.count():
            self._on_capture_selected(0)
        else:
            self.capture_detail.clear()

    def _prefetch_memory_captures(self):
        """Load every memory snapshot in the background for multi-snapshot diff."""
        if self.report is None or self._closed or self._service_closed():
            return
        entries = capture_entries(self.report, "memory")
        if not entries:
            return
        token = self._prefetch_seq
        report = self.report
        loader = self._capture_loader
        for entry in entries:
            name = str(_field(entry, "name", "") or "").strip()
            if not name:
                continue
            if name == self.current_capture_name:
                # The selected capture already has its own async load task.
                continue

            def task(capture_name=name):
                try:
                    kind, data, path = load_capture(
                        report, capture_name, loader=loader
                    )
                    return token, capture_name, True, (kind, data, path)
                except Exception as exc:
                    return token, capture_name, False, str(exc)

            worker = self._run_worker(task, on_result=self._on_memory_prefetch_result)
            if worker is None:
                return

    def _on_memory_prefetch_result(self, outcome):
        if self._closed:
            return
        token, name, ok, payload = outcome
        if token != self._prefetch_seq:
            return
        if not ok:
            logger.debug("memory snapshot prefetch failed for %s: %s", name, payload)
            return
        kind, data, path = payload
        self._capture_documents[name] = data
        self._capture_paths[name] = path
        self._capture_kinds[name] = kind
        if self._presentation is not None and self._presentation.report_type == "memory":
            self._schedule_presentation_refresh()

    def _on_capture_selected(self, row):
        if row < 0 or self.report is None:
            return
        item = self.capture_list.item(row)
        if item is None:
            return
        name = item.data(Qt.UserRole)
        if not name:
            return
        name = str(name)
        self.current_capture_name = name
        pending = self._pending_capture_seek
        if pending and pending.get("capture_name") not in (None, name):
            self._pending_capture_seek = None
        if self._closed or self._service_closed():
            self._capture_token = None
            self.capture_detail.show_error("服务已关闭")
            return
        self._capture_seq += 1
        token = (self._capture_seq, name)
        self._capture_token = token
        report = self.report
        loader = self.capture_detail.loader
        self.capture_detail.show_loading(name)
        self._log("加载抓取: {}".format(name))
        # Immediately refresh so sections never show the previous capture
        # while the newly selected capture is loading.
        self._schedule_presentation_refresh()
        self._flush_presentation_refresh()

        def task():
            try:
                kind, data, path = load_capture(report, name, loader=loader)
                return token, True, (kind, data, path)
            except CaptureAccessError as exc:
                return token, False, str(exc)
            except Exception as exc:
                return token, False, "无法加载抓取 {}: {}: {}".format(
                    name, type(exc).__name__, exc
                )

        worker = self._run_worker(task, on_result=self._on_capture_result)
        if worker is None:
            self._capture_token = None
            self.capture_detail.show_error("服务已关闭")
            self._schedule_presentation_refresh()

    def _on_capture_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._capture_token:
            return
        name = token[1]
        if not ok:
            pending = self._pending_capture_seek
            if pending and pending.get("capture_name") in (None, name):
                self._pending_capture_seek = None
            self._capture_documents.pop(name, None)
            self._capture_paths.pop(name, None)
            self._capture_kinds.pop(name, None)
            self.capture_detail.show_error(str(payload))
            self._log("[错误] {}".format(payload))
            self._schedule_presentation_refresh()
            self._flush_presentation_refresh()
            return
        kind, data, path = payload
        self._capture_documents[name] = data
        self._capture_paths[name] = path
        self._capture_kinds[name] = kind
        try:
            self.capture_detail.set_document(
                data, kind=kind, report=self.report, name=name
            )
        except Exception:
            logger.exception("failed to render capture detail")
        if self._presentation is not None:
            self._schedule_presentation_refresh()
        self._apply_pending_capture_seek()

    def _report_dir(self):
        service = self._service
        core = getattr(service, "core", service)
        store = getattr(core, "store", None)
        if store is None:
            store = getattr(service, "store", None)
        report_dir = getattr(store, "report_dir", None) if store is not None else None
        return str(report_dir) if report_dir else ""

    def _report_folder(self):
        if self.report is None:
            return None
        path = str(_field(self.report, "path", "") or "")
        if path and os.path.isdir(path):
            return os.path.abspath(path)
        scene = str(_field(self.report, "scene", "") or "")
        report_dir = self._report_dir()
        if report_dir and scene:
            candidate = os.path.join(report_dir, scene)
            if os.path.isdir(candidate):
                return os.path.abspath(candidate)
        if report_dir and os.path.isdir(report_dir):
            return os.path.abspath(report_dir)
        if path:
            folder = os.path.dirname(os.path.abspath(path))
            if os.path.isdir(folder):
                return folder
        return None

    def open_folder(self):
        """Reveal the current report scene folder in the OS file manager."""
        folder = self._report_folder()
        if not folder:
            self._set_status("找不到报告目录")
            self._log("找不到报告目录")
            return False
        opened = open_in_file_manager(folder, opener=self._folder_opener)
        if opened:
            self._set_status("已打开报告目录")
            self._log("打开目录: {}".format(folder))
        else:
            self._set_status("无法打开报告目录")
            self._log("[错误] 无法打开目录: {}".format(folder))
        return opened

    def export_html(self, destination=None):
        """Export the current report as a self-contained HTML file."""
        if self.report is None:
            self._set_status("没有可导出的报告")
            self._log("没有可导出的报告")
            return
        scene = str(_field(self.report, "scene", "") or "")
        if not scene:
            self._set_status("报告缺少场景名，无法导出")
            self._log("报告缺少场景名，无法导出")
            return
        if destination is None:
            path, _selected = QFileDialog.getSaveFileName(
                self,
                "导出 HTML 报告",
                "{}.html".format(scene),
                "HTML (*.html)",
            )
            if not path:
                return
            destination = path
        destination = str(destination)
        if not destination.strip():
            self._set_status("请选择导出路径")
            self._log("请选择导出路径")
            return
        if self._closed or self._service_closed():
            self._set_status("服务已关闭")
            self._log("服务已关闭，无法执行操作")
            return
        self._export_seq += 1
        token = (self._export_seq, scene)
        self._export_token = token
        service = self._service
        self._set_status("正在导出 HTML…")
        self._log("导出 HTML: {} -> {}".format(scene, destination))

        def task():
            try:
                export = getattr(service, "export_html", None)
                if callable(export):
                    path = export(scene, destination)
                else:
                    core = getattr(service, "core", None)
                    fallback = getattr(core, "export_html", None)
                    if not callable(fallback):
                        raise RuntimeError("HTML 导出不可用")
                    path = fallback(scene, destination)
                return token, True, path
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_export_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_export_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._export_token:
            return
        if ok:
            path = str(payload)
            self._set_status("HTML 报告已导出")
            self._log("HTML 报告已导出: {}".format(path))
            self.reportExported.emit(path)
        else:
            self._set_status("导出 HTML 失败")
            self._log("[错误] 导出 HTML 失败: {}".format(payload))

    # --------------------------------------------------------------- closing

    @property
    def is_closed(self):
        return self._closed

    def mark_closed(self):
        self._closed = True
        try:
            self._sections_refresh_timer.stop()
        except Exception:
            pass

    def close(self):
        self.mark_closed()
        return super().close()

    def closeEvent(self, event):  # noqa: N802 - Qt override
        self.mark_closed()
        super().closeEvent(event)
