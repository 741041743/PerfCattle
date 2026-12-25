"""Read-only console-style log panel for desktop pages."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


class LogPanel(QWidget):
    """Card-style panel with a dark console and bounded timestamped lines."""

    def __init__(self, parent=None, max_lines=500, title="运行日志"):
        super().__init__(parent)
        self.setObjectName("logPanel")
        self.max_lines = max(1, int(max_lines))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        card = QFrame(self)
        card.setObjectName("logCard")
        outer.addWidget(card)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        dot = QLabel("●", card)
        dot.setStyleSheet("color: #2fb344; font-size: 10px;")
        header.addWidget(dot)
        self.title_label = QLabel(str(title), card)
        self.title_label.setObjectName("logTitle")
        header.addWidget(self.title_label)
        header.addStretch(1)
        self.clear_button = QPushButton("清空", card)
        self.clear_button.setProperty("variant", "ghost")
        self.clear_button.setFixedHeight(24)
        self.clear_button.setStyleSheet("padding: 2px 8px; font-size: 11px;")
        self.clear_button.clicked.connect(self.clear)
        header.addWidget(self.clear_button)
        layout.addLayout(header)

        self.text_edit = QPlainTextEdit(card)
        self.text_edit.setObjectName("logText")
        self.text_edit.setReadOnly(True)
        self.text_edit.setMaximumBlockCount(self.max_lines)
        self.text_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.text_edit.setMinimumHeight(96)
        self.text_edit.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Expanding
        )
        font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        font.setPointSize(max(9, font.pointSize()))
        self.text_edit.setFont(font)
        layout.addWidget(self.text_edit, 1)

    def set_title(self, text):
        self.title_label.setText(str(text or "运行日志"))

    def append(self, message):
        """Append one timestamped message (multi-line messages keep each line)."""
        timestamp = time.strftime("%H:%M:%S")
        text = "" if message is None else str(message)
        lines = text.splitlines() or [""]
        for line in lines:
            self.text_edit.appendPlainText("[{}] {}".format(timestamp, line))

    def clear(self):
        self.text_edit.clear()

    def text(self):
        return self.text_edit.toPlainText()

    def line_count(self):
        if not self.text_edit.toPlainText():
            return 0
        return self.text_edit.document().blockCount()
