"""Archived report detail page: metadata, log summary, captures and export."""
from __future__ import annotations

import os

from logzero import logger
from PySide6.QtCore import QThreadPool, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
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

from perfcattle.application.models import ReportData
from perfcattle.desktop import i18n, icons
from perfcattle.desktop.model_utils import field as _field, format_size as _fmt_size
from perfcattle.desktop.file_actions import open_in_file_manager
from perfcattle.desktop.series_data import log_point_counts
from perfcattle.desktop.theme import (
    COLORS,
    Card,
    set_status_pill,
    set_variant,
    status_state,
)
from perfcattle.desktop.widgets.capture_detail import (
    CaptureAccessError,
    CaptureDetail,
    load_capture,
)
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.summary_strip import SummaryStrip
from perfcattle.desktop.workers import ServiceWorker, format_exception

_CAPTURE_KIND_TITLES = {
    "frame": "帧调试器",
    "memory": "内存快照",
    "gpu": "GPU 抓帧",
    "unified": "综合帧",
    "other": "其他",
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
        )
    return report


class ReportDetailPage(QWidget):
    """Render one :class:`ReportData` with its captures and HTML export."""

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
    ):
        super().__init__(parent)
        self.setObjectName("reportDetailPage")
        self._service = service
        self._worker_runner = worker_runner
        self._workers = set()
        self._log_panel = log_panel
        self._capture_loader = capture_loader
        self._folder_opener = folder_opener
        self._closed = False
        self._export_seq = 0
        self._export_token = None
        self._capture_seq = 0
        self._capture_token = None
        self.report = None
        self.current_capture_name = None
        self.log_counts = []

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
        """Render ``report`` (metadata, log summary and capture list)."""
        report = _as_report(report)
        self.report = report
        self.current_capture_name = None
        self._capture_seq += 1
        self._capture_token = None
        if report is None:
            self.title_label.setText("未加载报告")
            self.meta_label.setText("")
            self.summary_strip.set_report(None)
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
        self.meta_label.setText(
            i18n.translate_text("  |  ".join(parts))
        )
        self.summary_strip.set_report(report)
        self.analyze_button.setEnabled(bool(str(_field(report, "scene", "") or "").strip()))

        self._populate_logs(_field(report, "logs", {}) or {})
        self._populate_captures(_field(report, "captures", []) or [])
        self._set_status("已加载报告: {}".format(scene))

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

    def _on_capture_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._capture_token:
            return
        name = token[1]
        if not ok:
            self.capture_detail.show_error(str(payload))
            self._log("[错误] {}".format(payload))
            return
        kind, data, _path = payload
        try:
            self.capture_detail.set_document(
                data, kind=kind, report=self.report, name=name
            )
        except Exception:
            logger.exception("failed to render capture detail")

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

    def close(self):
        self.mark_closed()
        return super().close()

    def closeEvent(self, event):  # noqa: N802 - Qt override
        self.mark_closed()
        super().closeEvent(event)
