"""Desktop Logcat panel and Qt signal bridge over LogcatSession."""
from __future__ import annotations

from collections import deque

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from perfcattle.application.logcat import LogcatSession
from perfcattle.desktop import icons
from perfcattle.desktop.theme import (
    COLORS,
    set_status_pill,
    set_variant,
    status_state,
)


class LogcatController(QObject):
    """Start/stop a :class:`LogcatSession` and re-emit its callbacks as Qt signals."""

    lineReceived = Signal(str)
    errorOccurred = Signal(str)
    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._session = None

    @property
    def is_running(self):
        session = self._session
        return bool(session is not None and session.is_running)

    def start(self, command):
        self.stop()
        session = LogcatSession(
            command,
            on_line=self.lineReceived.emit,
            on_error=self.errorOccurred.emit,
            on_finished=self.finished.emit,
        )
        session.start()
        self._session = session

    def stop(self):
        session = self._session
        self._session = None
        if session is not None:
            try:
                session.stop()
            except Exception:
                pass


class LogcatPanel(QWidget):
    """Card with Android logcat controls, filtering and a dark output console."""

    startRequested = Signal(bool)
    stopRequested = Signal()

    def __init__(self, parent=None, max_lines=2000):
        super().__init__(parent)
        self.setObjectName("logcatPanel")
        self.max_lines = max(100, int(max_lines))
        self._lines = deque(maxlen=self.max_lines)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        card = QFrame(self)
        card.setObjectName("logcatCard")
        outer.addWidget(card)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        dot = QLabel("●", card)
        dot.setObjectName("logcatDot")
        dot.setStyleSheet("color: #6f42c1; font-size: 10px;")
        header.addWidget(dot)
        self.title_label = QLabel("Logcat", card)
        self.title_label.setObjectName("logcatTitle")
        header.addWidget(self.title_label)
        self.status_label = QLabel("已停止", card)
        self.status_label.setObjectName("logcatStatusLabel")
        set_status_pill(self.status_label, "已停止", "idle")
        header.addWidget(self.status_label)
        header.addStretch(1)
        self.app_only_check = QCheckBox("仅当前应用", card)
        self.app_only_check.setObjectName("logcatAppOnlyCheck")
        self.app_only_check.setChecked(True)
        self.app_only_check.setToolTip(
            "勾选后使用当前选择进程的 PID 作为 --pid 过滤条件"
        )
        header.addWidget(self.app_only_check)
        self.filter_edit = QLineEdit(card)
        self.filter_edit.setObjectName("logcatFilterEdit")
        self.filter_edit.setPlaceholderText("过滤关键字 / tag / pid…")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.setFixedWidth(190)
        self.filter_edit.textChanged.connect(self._apply_filter)
        header.addWidget(self.filter_edit)
        self.clear_button = QPushButton(
            icons.icon("trash", COLORS["text_secondary"], 14), "清空", card
        )
        self.clear_button.setObjectName("logcatClearButton")
        set_variant(self.clear_button, "ghost")
        self.clear_button.setFixedHeight(26)
        self.clear_button.clicked.connect(self.clear)
        self.copy_button = QPushButton(
            icons.icon("save", COLORS["text_secondary"], 14), "复制", card
        )
        self.copy_button.setObjectName("logcatCopyButton")
        set_variant(self.copy_button, "ghost")
        self.copy_button.setFixedHeight(26)
        self.copy_button.clicked.connect(self.copy_text)
        self.start_button = QPushButton(
            icons.icon("play", COLORS["primary"], 14), "开始日志", card
        )
        self.start_button.setObjectName("logcatStartButton")
        self.start_button.setFixedHeight(26)
        self.start_button.clicked.connect(self._emit_start)
        self.stop_button = QPushButton(
            icons.icon("stop", "#c92a2a", 14), "停止日志", card
        )
        self.stop_button.setObjectName("logcatStopButton")
        set_variant(self.stop_button, "danger")
        self.stop_button.setFixedHeight(26)
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stopRequested.emit)
        header.addWidget(self.clear_button)
        header.addWidget(self.copy_button)
        header.addWidget(self.start_button)
        header.addWidget(self.stop_button)
        layout.addLayout(header)

        self.text_edit = QPlainTextEdit(card)
        self.text_edit.setObjectName("logcatText")
        self.text_edit.setReadOnly(True)
        self.text_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.text_edit.setMinimumHeight(140)
        self.text_edit.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Expanding
        )
        font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        font.setPointSize(max(9, font.pointSize()))
        self.text_edit.setFont(font)
        layout.addWidget(self.text_edit, 1)

    def _emit_start(self):
        if not self.is_running():
            self.startRequested.emit(bool(self.app_only_check.isChecked()))

    def is_running(self):
        return self.stop_button.isEnabled()

    def _matches(self, line):
        keyword = self.filter_edit.text().strip().casefold()
        return not keyword or keyword in str(line).casefold()

    def _apply_filter(self, _text=None):
        self.text_edit.setPlainText(
            "\n".join(line for line in self._lines if self._matches(line))
        )
        self._scroll_to_bottom()

    def _scroll_to_bottom(self):
        bar = self.text_edit.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.maximum())

    def append_line(self, line):
        text = str(line or "")
        if not text:
            return
        self._lines.append(text)
        if self._matches(text):
            self.text_edit.appendPlainText(text)
            self._scroll_to_bottom()

    def append_error(self, message):
        self.append_line("[logcat] {}".format(message))

    def set_running(self, running):
        running = bool(running)
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        self.app_only_check.setEnabled(True)
        if running:
            self.set_status("Logcat 运行中", "success")
        else:
            self.set_status("Logcat 已停止", "idle")

    def set_status(self, text, state=None):
        text = str(text or "")
        state = state or status_state(text)
        set_status_pill(self.status_label, text, state)

    def clear(self):
        self._lines.clear()
        self.text_edit.clear()

    def copy_text(self):
        text = self.text_edit.toPlainText()
        clipboard = QApplication.clipboard()
        if clipboard is not None and text:
            clipboard.setText(text)

    def text(self):
        return self.text_edit.toPlainText()

    def line_count(self):
        return len(self._lines)
