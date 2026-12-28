"""Evidence button panel for report detail views.

The panel is purely presentational: it renders one button per evidence entry,
disables entries whose file is missing or marked unavailable, and emits the
original dict when an enabled button is clicked.  Opening the file is left to
the page / ``file_actions`` layer.
"""
from __future__ import annotations

import os

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


def _text(value):
    if value is None:
        return ""
    return str(value).strip()


def _flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1", "available", "ok"):
            return True
        if lowered in ("false", "no", "0", "unavailable", "missing"):
            return False
    return bool(value)


class ReportEvidencePanel(QWidget):
    """Vertical list of evidence buttons with availability checks."""

    evidenceActivated = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("reportEvidencePanel")
        self._evidence = []
        self._buttons = []

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self.empty_label = QLabel("暂无证据", self)
        self.empty_label.setObjectName("reportEvidenceEmpty")
        self.empty_label.setVisible(False)
        self._layout.addWidget(self.empty_label)
        self._button_layout = QVBoxLayout()
        self._button_layout.setContentsMargins(0, 0, 0, 0)
        self._button_layout.setSpacing(6)
        self._layout.addLayout(self._button_layout)
        self._layout.addStretch(1)

    # --------------------------------------------------------------- public

    def set_evidence(self, evidence):
        self._clear_buttons()
        entries = [
            item for item in (evidence or []) if isinstance(item, dict)
        ]
        self._evidence = list(entries)
        for entry in entries:
            label, path, available, tooltip = self._describe(entry)
            button = QPushButton(label, self)
            button.setObjectName("reportEvidenceButton")
            button.setProperty("evidenceKind", _text(entry.get("kind")))
            button.setProperty("evidencePath", path)
            button.setToolTip(tooltip)
            button.setEnabled(available)
            button._evidence = entry  # noqa: SLF001 - stored for tooling
            button.clicked.connect(
                lambda _checked=False, item=entry: self.evidenceActivated.emit(
                    item
                )
            )
            self._button_layout.addWidget(button)
            self._buttons.append(button)
        self.empty_label.setVisible(not entries)

    def evidence(self):
        return list(self._evidence)

    def buttons(self):
        return list(self._buttons)

    def clear(self):
        self.set_evidence([])

    # -------------------------------------------------------------- helpers

    def _clear_buttons(self):
        for button in self._buttons:
            self._button_layout.removeWidget(button)
            button.setParent(None)
            button.deleteLater()
        self._buttons = []

    def _describe(self, entry):
        label = (
            _text(entry.get("label"))
            or _text(entry.get("name"))
            or _text(entry.get("title"))
            or _text(entry.get("path"))
            or _text(entry.get("kind"))
            or "证据"
        )
        path = _text(entry.get("path"))
        kind = _text(entry.get("kind"))
        status = _text(entry.get("status"))

        if "available" in entry:
            available = _flag(entry.get("available"))
            unavailable_reason = "" if available else "不可用"
        elif status:
            available = status.lower() in (
                "available",
                "ok",
                "valid",
                "ready",
            )
            unavailable_reason = "" if available else status
        else:
            available = True
            unavailable_reason = ""

        if path:
            expanded = os.path.expanduser(path)
            if not os.path.exists(expanded):
                available = False
                unavailable_reason = "文件不存在"

        tooltip_parts = []
        if kind:
            tooltip_parts.append("类型: {}".format(kind))
        if status:
            tooltip_parts.append("状态: {}".format(status))
        if path:
            tooltip_parts.append("路径: {}".format(path))
        if not available and unavailable_reason:
            tooltip_parts.append(unavailable_reason)
        tooltip = "\n".join(tooltip_parts) or label
        return label, path, available, tooltip
