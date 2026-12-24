"""Reports page: archived report list with reload, open and ZIP export."""
from __future__ import annotations

import os

from logzero import logger
from PySide6.QtCore import QThreadPool, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop.file_actions import open_in_file_manager
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.report_table import ReportTable
from perfcattle.desktop.workers import ServiceWorker, format_exception


class ReportsPage(QWidget):
    """List archived reports and dispatch open/export operations on workers."""

    reportOpened = Signal(object)
    sceneOpened = Signal(str)
    reportExported = Signal(str)

    def __init__(
        self,
        service,
        parent=None,
        worker_runner=None,
        log_panel=None,
        folder_opener=None,
    ):
        super().__init__(parent)
        self.setObjectName("reportsPage")
        self._service = service
        self._worker_runner = worker_runner
        self._workers = set()
        self._log_panel = log_panel
        self._folder_opener = folder_opener
        self._closed = False
        self._loaded = False
        self._list_seq = 0
        self._open_seq = 0
        self._export_seq = 0
        self._list_token = None
        self._open_token = None
        self._export_token = None
        self.reports = []
        self.current_report = None

        self._build_ui()
        self._connect_controls()
        self._set_status("就绪")

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        self.reload_button = QPushButton("刷新", self)
        self.reload_button.setObjectName("reportsReloadButton")
        self.open_button = QPushButton("打开", self)
        self.open_button.setObjectName("reportsOpenButton")
        self.export_button = QPushButton("导出", self)
        self.export_button.setObjectName("reportsExportButton")
        self.open_folder_button = QPushButton("打开目录", self)
        self.open_folder_button.setObjectName("reportsOpenFolderButton")
        self.status_label = QLabel("就绪", self)
        self.status_label.setObjectName("reportsStatusLabel")
        toolbar.addWidget(self.reload_button)
        toolbar.addWidget(self.open_button)
        toolbar.addWidget(self.export_button)
        toolbar.addWidget(self.open_folder_button)
        toolbar.addWidget(self.status_label, 1)
        root.addLayout(toolbar)

        self.table = ReportTable(self)
        root.addWidget(self.table, 3)

        self.log_panel = self._log_panel if self._log_panel is not None else LogPanel(self)
        root.addWidget(self.log_panel, 1)

    def _connect_controls(self):
        self.reload_button.clicked.connect(self.reload)
        self.open_button.clicked.connect(self._open_selected)
        self.export_button.clicked.connect(self._export_selected)
        self.open_folder_button.clicked.connect(self._open_selected_folder)
        self.table.reportActivated.connect(self.open_report)

    # ---------------------------------------------------------------- helpers

    def _set_status(self, text):
        self.status_label.setText(str(text))

    def _log(self, message):
        self.log_panel.append(message)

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
        """Fetch the report list in a worker and populate the table."""
        if self._reject_if_closed():
            return
        self._list_seq += 1
        token = (self._list_seq,)
        self._list_token = token
        service = self._service
        self._set_status("正在加载报告…")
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
        if ok:
            self._apply_reports(payload)
        else:
            self._on_reports_error(payload)

    def _apply_reports(self, reports):
        reports = list(reports or [])
        self.reports = reports
        self.table.set_reports(reports)
        if reports:
            self._set_status("共 {} 个报告".format(len(reports)))
            self._log("已加载 {} 个报告".format(len(reports)))
        else:
            self._set_status("暂无报告")
            self._log("暂无报告")

    def _on_reports_error(self, message):
        self._set_status("加载报告失败")
        self._log("[错误] 加载报告失败: {}".format(message))

    def open_report(self, scene=None):
        """Load ``scene`` in a worker and emit the resulting ReportData."""
        if self._reject_if_closed():
            return
        if scene is None:
            scene = self.table.selected_scene()
        scene = str(scene or "").strip()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        self._open_seq += 1
        token = (self._open_seq, scene)
        self._open_token = token
        service = self._service
        self._set_status("正在打开报告 {}…".format(scene))
        self._log("打开报告: {}".format(scene))

        def task():
            try:
                return token, True, service.load_report(scene)
            except Exception as exc:
                return token, False, format_exception(exc)

        worker = self._run_worker(task, on_result=self._on_open_result)
        if worker is None:
            self._set_status("服务已关闭")

    def _on_open_result(self, outcome):
        if self._closed:
            return
        token, ok, payload = outcome
        if token != self._open_token:
            return
        scene = token[1]
        if ok:
            self.current_report = payload
            self.table.select_scene(scene)
            self._set_status("已打开报告: {}".format(scene))
            self._log("已打开报告: {}".format(scene))
            self.sceneOpened.emit(scene)
            self.reportOpened.emit(payload)
        else:
            self._set_status("打开报告失败")
            self._log("[错误] 打开报告失败: {}".format(payload))

    def export_report(self, scene=None, destination=None):
        """Export ``scene`` as a package to ``destination`` in a worker."""
        if self._reject_if_closed():
            return
        if scene is None:
            scene = self.table.selected_scene()
        scene = str(scene or "").strip()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        if destination is None:
            default_name = "{}.zip".format(scene)
            path, _selected = QFileDialog.getSaveFileName(
                self, "导出报告", default_name, "ZIP (*.zip)"
            )
            if not path:
                return
            destination = path
        destination = str(destination)
        if not destination.strip():
            self._set_status("请选择导出路径")
            self._log("请选择导出路径")
            return
        self._export_seq += 1
        token = (self._export_seq, scene)
        self._export_token = token
        service = self._service
        self._set_status("正在导出报告 {}…".format(scene))
        self._log("导出报告: {} -> {}".format(scene, destination))

        def task():
            try:
                return token, True, service.export_report(scene, destination)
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
        scene = token[1]
        if ok:
            path = str(payload)
            self._set_status("报告已导出")
            self._log("报告已导出: {}".format(path))
            self.reportExported.emit(path)
        else:
            self._set_status("导出报告失败")
            self._log("[错误] 导出报告失败: {}".format(payload))

    # --------------------------------------------------------------- actions

    def _open_selected(self):
        scene = self.table.selected_scene()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        self.open_report(scene)

    def _export_selected(self):
        scene = self.table.selected_scene()
        if not scene:
            self._set_status("请先选择报告")
            self._log("请先选择报告")
            return
        self.export_report(scene, None)

    def _report_dir(self):
        service = self._service
        core = getattr(service, "core", service)
        store = getattr(core, "store", None)
        if store is None:
            store = getattr(service, "store", None)
        report_dir = getattr(store, "report_dir", None) if store is not None else None
        return str(report_dir) if report_dir else ""

    def _folder_target(self, scene=None):
        scene = str(scene or self.table.selected_scene() or "").strip()
        report_dir = self._report_dir()
        if report_dir and scene:
            candidate = os.path.join(report_dir, scene)
            if os.path.isdir(candidate):
                return os.path.abspath(candidate)
        if report_dir and os.path.isdir(report_dir):
            return os.path.abspath(report_dir)
        return None

    def open_folder(self, scene=None):
        """Reveal the selected (or root) report folder in the file manager."""
        folder = self._folder_target(scene)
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

    def _open_selected_folder(self):
        self.open_folder(self.table.selected_scene())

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
