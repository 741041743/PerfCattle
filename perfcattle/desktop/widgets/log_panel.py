"""Read-only monospace log panel for desktop pages."""
from __future__ import annotations

import time

from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QPlainTextEdit, QVBoxLayout, QWidget


class LogPanel(QWidget):
    """Scrollable timestamped log with a bounded number of lines."""

    def __init__(self, parent=None, max_lines=500):
        super().__init__(parent)
        self.setObjectName("logPanel")
        self.max_lines = max(1, int(max_lines))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.text_edit = QPlainTextEdit(self)
        self.text_edit.setObjectName("logText")
        self.text_edit.setReadOnly(True)
        self.text_edit.setMaximumBlockCount(self.max_lines)
        self.text_edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        self.text_edit.setFont(font)
        self.text_edit.setStyleSheet(
            """
            QPlainTextEdit#logText {
                background: #0f1419;
                color: #d7dde5;
                border: 1px solid #2e3648;
                border-radius: 6px;
                padding: 4px;
            }
            """
        )
        layout.addWidget(self.text_edit)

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
