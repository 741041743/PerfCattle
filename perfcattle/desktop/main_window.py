"""Main application window with top navigation bar and stacked pages."""
from __future__ import annotations

from logzero import logger
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from perfcattle import __version__
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop import i18n, icons
from perfcattle.desktop.pages.analysis_page import AnalysisPage
from perfcattle.desktop.pages.compare_page import ComparePage
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.pages.report_detail_page import ReportDetailPage
from perfcattle.desktop.pages.reports_page import ReportsPage
from perfcattle.desktop.pages.settings_page import SettingsPage
from perfcattle.desktop.service import DesktopService
from perfcattle.desktop.theme import apply_theme

PAGE_NAMES = ("实时采集", "报告", "分析", "对比", "设置")
PAGE_ICONS = ("live", "reports", "analysis", "compare", "settings")


class MainWindow(QMainWindow):
    """Top-level PerfCattle desktop window.

    Constructing the window only builds widgets and wires the injected service
    (defaulting to a fresh :class:`DesktopService`); it never queries devices
    or reads reports until a page is shown.
    """

    def __init__(self, service=None, parent=None):
        super().__init__(parent)
        app = QApplication.instance()
        if app is not None:
            apply_theme(app)
        self.service = service if service is not None else DesktopService()
        self._closed = False
        try:
            settings = ApmSettingsCache.load() or {}
        except Exception:
            settings = {}
        i18n.set_language(settings.get("language", "cn"))

        self.setWindowTitle("性能牛 PerfCattle")
        self.setWindowIcon(QIcon(icons.brand_logo(64)))
        self.resize(1380, 880)
        self.setMinimumSize(1120, 720)

        central = QWidget(self)
        central.setObjectName("appRoot")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        top_bar = QFrame(central)
        top_bar.setObjectName("topBar")
        top_bar.setFixedHeight(60)
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(22, 0, 22, 0)
        top_layout.setSpacing(12)

        logo_label = QLabel(top_bar)
        logo_label.setFixedSize(34, 34)
        logo_label.setPixmap(icons.brand_logo(34))
        top_layout.addWidget(logo_label)

        brand_col = QVBoxLayout()
        brand_col.setContentsMargins(0, 0, 0, 0)
        brand_col.setSpacing(0)
        brand_label = QLabel("性能牛", top_bar)
        brand_label.setProperty("role", "brand")
        brand_sub = QLabel("PERFCATTLE", top_bar)
        brand_sub.setProperty("role", "brandSub")
        brand_col.addWidget(brand_label)
        brand_col.addWidget(brand_sub)
        top_layout.addLayout(brand_col)
        top_layout.addSpacing(22)

        self.nav_list = QListWidget(top_bar)
        self.nav_list.setObjectName("navigationList")
        self.nav_list.setFlow(QListView.LeftToRight)
        self.nav_list.setWrapping(False)
        self.nav_list.setFrameShape(QFrame.NoFrame)
        self.nav_list.setSpacing(4)
        self.nav_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.nav_list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.nav_list.setFixedHeight(44)
        self.nav_list.setFixedWidth(5 * 124 + 12)
        for name, icon_name in zip(PAGE_NAMES, PAGE_ICONS):
            item = QListWidgetItem(icons.icon(icon_name, "#64748b", 17), name)
            item.setSizeHint(QSize(120, 36))
            self.nav_list.addItem(item)
        top_layout.addWidget(self.nav_list)
        top_layout.addStretch(1)

        version_pill = QLabel(
            i18n.tr("桌面版  v{}", "Desktop  v{}").format(__version__),
            top_bar,
        )
        version_pill.setProperty("role", "pill")
        top_layout.addWidget(version_pill)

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

        self._connect_pages()

        root.addWidget(top_bar)
        root.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.nav_list.currentRowChanged.connect(self._on_nav_changed)
        self.nav_list.setCurrentRow(0)
        self.statusBar().showMessage(i18n.translate_text("就绪"))
        self.statusBar().setSizeGripEnabled(False)
        i18n.apply_language(self)
        error_signal = getattr(self.service, "errorOccurred", None)
        if error_signal is not None:
            try:
                error_signal.connect(self._on_service_error)
            except Exception:
                logger.exception("failed to connect service error signal")

    def _connect_pages(self):
        event_signal = getattr(self.service, "eventReceived", None)
        if event_signal is not None:
            try:
                event_signal.connect(self._on_service_event)
            except Exception:
                logger.exception("failed to connect service event signal")
        self.reports_page.reportOpened.connect(self._show_report_detail)
        self.reports_page.sceneOpened.connect(self._on_report_opened)
        self.reports_page.reportExported.connect(self._on_report_exported)
        self.report_detail_page.backRequested.connect(self._show_reports_list)
        self.report_detail_page.reportExported.connect(self._on_report_exported)
        self.report_detail_page.analyzeRequested.connect(
            self._open_analysis_for_scene
        )
        self.live_page.openSettingsRequested.connect(
            lambda: self.nav_list.setCurrentRow(4)
        )
        self.settings_page.settingsSaved.connect(self._on_settings_saved)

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
            # Capture archiving publishes either phase="completed" (legacy
            # aliases) or phase="archived" for GPU/unified captures.
            if phase in {"completed", "archived"} and action in {
                "archived",
                "gpu_capture",
                "unified_capture",
            }:
                self.reports_page._on_report_changed(payload)

    def _on_settings_saved(self, values=None):
        self.live_page.apply_saved_settings(values)
        language = values.get("language") if isinstance(values, dict) else None
        if not language:
            try:
                settings = ApmSettingsCache.load() or {}
                language = settings.get("language")
            except Exception:
                language = None
        old_language = i18n.current_language()
        new_language = i18n.set_language(language)
        if new_language != old_language:
            i18n.apply_language(self)
            self.statusBar().showMessage(
                i18n.translate_text("界面语言已切换"), 5000
            )

    def retranslate(self):
        self.setWindowTitle(i18n.translate_text("性能牛 PerfCattle"))
        widths = []
        for index in range(self.nav_list.count()):
            item = self.nav_list.item(index)
            if item is None:
                continue
            text = item.text()
            width = max(
                120,
                self.nav_list.fontMetrics().horizontalAdvance(text) + 88,
            )
            item.setSizeHint(QSize(width, 36))
            widths.append(width)
        if widths:
            self.nav_list.setFixedWidth(sum(widths) + 5 * 4 + 12)
        message = self.statusBar().currentMessage()
        if message:
            self.statusBar().showMessage(i18n.translate_text(message))

    def _open_analysis_for_scene(self, scene):
        # Queue the scene before switching so the initial report list load
        # selects it without triggering a second reload.
        self.analysis_page.open_scene(scene)
        self.nav_list.setCurrentRow(2)

    def _on_nav_changed(self, row):
        if row < 0:
            return
        for index, icon_name in enumerate(PAGE_ICONS):
            item = self.nav_list.item(index)
            if item is not None:
                color = "#206bc4" if index == row else "#64748b"
                item.setIcon(icons.icon(icon_name, color, 17))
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
            event_signal = getattr(self.service, "eventReceived", None)
            if event_signal is not None:
                try:
                    event_signal.disconnect(self._on_service_event)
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
