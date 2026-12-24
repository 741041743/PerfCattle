"""Main application window with left navigation and stacked pages."""
from __future__ import annotations

from logzero import logger
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QStackedWidget,
    QWidget,
)

from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.service import DesktopService

PAGE_NAMES = ("实时采集", "报告", "分析", "对比", "设置")


class MainWindow(QMainWindow):
    """Top-level PerfCattle desktop window.

    Constructing the window only builds widgets and wires the injected service
    (defaulting to a fresh :class:`DesktopService`); it never queries devices.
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

        self.placeholders = []
        for name in PAGE_NAMES[1:]:
            placeholder = QLabel("{} (即将迁移)".format(name), self.stack)
            placeholder.setObjectName("placeholderPage")
            placeholder.setAlignment(Qt.AlignCenter)
            placeholder.setProperty("pageName", name)
            self.placeholders.append(placeholder)
            self.stack.addWidget(placeholder)

        root.addWidget(self.nav_list)
        root.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.nav_list.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav_list.setCurrentRow(0)
        self.statusBar().showMessage("就绪")
        error_signal = getattr(self.service, "errorOccurred", None)
        if error_signal is not None:
            try:
                error_signal.connect(self._on_service_error)
            except Exception:
                logger.exception("failed to connect service error signal")

    def _on_service_error(self, message):
        self.statusBar().showMessage("错误: {}".format(message), 5000)

    def closeEvent(self, event):
        if not self._closed:
            self._closed = True
            try:
                self.live_page.disconnect_events()
            except Exception:
                logger.exception("failed to disconnect live page events")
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
