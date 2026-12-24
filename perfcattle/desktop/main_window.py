"""Main application window with left navigation and stacked pages."""
from __future__ import annotations

from logzero import logger
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidget,
    QMainWindow,
    QStackedWidget,
    QWidget,
)

from perfcattle.desktop.pages.analysis_page import AnalysisPage
from perfcattle.desktop.pages.compare_page import ComparePage
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.pages.report_detail_page import ReportDetailPage
from perfcattle.desktop.pages.reports_page import ReportsPage
from perfcattle.desktop.pages.settings_page import SettingsPage
from perfcattle.desktop.service import DesktopService

PAGE_NAMES = ("实时采集", "报告", "分析", "对比", "设置")


class MainWindow(QMainWindow):
    """Top-level PerfCattle desktop window.

    Constructing the window only builds widgets and wires the injected service
    (defaulting to a fresh :class:`DesktopService`); it never queries devices
    or reads reports until a page is shown.
    """

    def __init__(self, service=None, parent=None):
        super().__init__(parent)
        self.service = service if service is not None else DesktopService()
        self._closed = False

        self.setWindowTitle("性能牛 PerfCattle")
        self.resize(1280, 820)

        central = QWidget(self)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.nav_list = QListWidget(central)
        self.nav_list.setObjectName("navigationList")
        self.nav_list.setFixedWidth(150)
        self.nav_list.addItems(list(PAGE_NAMES))

        self.stack = QStackedWidget(central)
        self.stack.setObjectName("pageStack")

        self.live_page = LivePage(self.service, self.stack)
        self.stack.addWidget(self.live_page)

        # Reports nav entry contains a list/detail stack so opening a report
        # keeps the navigation row highlighting "报告" and Back returns to the
        # list without adding a sixth nav item.
        self.reports_stack = QStackedWidget(self.stack)
        self.reports_stack.setObjectName("reportsStack")
        self.reports_page = ReportsPage(self.service, self.reports_stack)
        self.report_detail_page = ReportDetailPage(
            self.service, self.reports_stack
        )
        self.reports_stack.addWidget(self.reports_page)
        self.reports_stack.addWidget(self.report_detail_page)
        self.stack.addWidget(self.reports_stack)

        self.analysis_page = AnalysisPage(self.service, self.stack)
        self.stack.addWidget(self.analysis_page)

        self.compare_page = ComparePage(self.service, self.stack)
        self.stack.addWidget(self.compare_page)

        self.settings_page = SettingsPage(self.service, parent=self.stack)
        self.stack.addWidget(self.settings_page)

        self.placeholders = []
        self.page_widgets = {
            1: self.reports_stack,
            2: self.analysis_page,
            3: self.compare_page,
            4: self.settings_page,
        }

        self._connect_pages()

        root.addWidget(self.nav_list)
        root.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.nav_list.currentRowChanged.connect(self._on_nav_changed)
        self.nav_list.setCurrentRow(0)
        self.statusBar().showMessage("就绪")
        error_signal = getattr(self.service, "errorOccurred", None)
        if error_signal is not None:
            try:
                error_signal.connect(self._on_service_error)
            except Exception:
                logger.exception("failed to connect service error signal")

    def _connect_pages(self):
        self.reports_page.reportOpened.connect(self._show_report_detail)
        self.reports_page.sceneOpened.connect(self._on_report_opened)
        self.reports_page.reportExported.connect(self._on_report_exported)
        self.report_detail_page.backRequested.connect(self._show_reports_list)
        self.report_detail_page.reportExported.connect(self._on_report_exported)

    def _on_nav_changed(self, row):
        if row < 0:
            return
        self.stack.setCurrentIndex(row)
        if row == 1:
            self.reports_stack.setCurrentWidget(self.reports_page)
            self._ensure_page_loaded(self.reports_page)
        elif row == 2:
            self._ensure_page_loaded(self.analysis_page)
        elif row == 3:
            self._ensure_page_loaded(self.compare_page)

    @staticmethod
    def _ensure_page_loaded(page):
        loader = getattr(page, "ensure_loaded", None)
        if callable(loader):
            try:
                loader()
            except Exception:
                logger.exception("failed to load page")

    def _show_report_detail(self, report):
        try:
            self.report_detail_page.set_report(report)
        except Exception:
            logger.exception("failed to show report detail")
            return
        self.reports_stack.setCurrentWidget(self.report_detail_page)
        scene = getattr(report, "scene", "") if report is not None else ""
        if scene:
            self.statusBar().showMessage("报告: {}".format(scene), 5000)

    def _show_reports_list(self):
        self.reports_stack.setCurrentWidget(self.reports_page)

    def _on_report_opened(self, scene):
        self.statusBar().showMessage("已打开报告: {}".format(scene), 5000)

    def _on_report_exported(self, path):
        self.statusBar().showMessage("已导出: {}".format(path), 5000)

    def _on_service_error(self, message):
        self.statusBar().showMessage("错误: {}".format(message), 5000)

    def _close_pages(self):
        for page in (
            self.live_page,
            self.reports_page,
            self.report_detail_page,
            self.analysis_page,
            self.compare_page,
            self.settings_page,
        ):
            mark_closed = getattr(page, "mark_closed", None)
            if callable(mark_closed):
                try:
                    mark_closed()
                except Exception:
                    logger.exception("failed to close desktop page")

    def closeEvent(self, event):
        if not self._closed:
            self._closed = True
            try:
                self._close_pages()
            except Exception:
                logger.exception("failed to close desktop pages")
            error_signal = getattr(self.service, "errorOccurred", None)
            if error_signal is not None:
                try:
                    error_signal.disconnect(self._on_service_error)
                except (RuntimeError, TypeError, AttributeError):
                    pass
            close = getattr(self.service, "close", None)
            if not callable(close):
                close = getattr(self.service, "shutdown", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.exception("failed to close desktop service")
        super().closeEvent(event)
