"""Evidence button panel for report detail views.

The panel is purely presentational: it renders one button per evidence entry,
disables entries whose file is missing/mismatched or marked unavailable, and
emits the original dict when an enabled button is clicked.  Opening the file is
left to the page / ``file_actions`` layer.

Relative evidence paths are resolved against an optional ``base_dir`` /
``scene_dir`` (report scene directory) when provided, otherwise against the
process current working directory; absolute paths are kept unchanged.  The
resolved path is stored in the button's ``evidencePath`` property and shown in
the tooltip.  File evidence expects an existing regular file, while
directory-style kinds (``dir``/``directory``/``folder``) expect an existing
directory.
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

from perfcattle.desktop import i18n

_STATUS_REASONS = {
    "invalid": "无效",
    "incomplete": "不完整",
    "unverified": "未验证",
    "failed": "失败",
    "missing": "缺失",
    "unavailable": "不可用",
}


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


def _expects_directory(kind):
    lowered = kind.strip().lower()
    if lowered in ("dir", "directory", "folder"):
        return True
    return lowered.endswith(("_dir", "_directory", "_folder"))


class ReportEvidencePanel(QWidget):
    """Vertical list of evidence buttons with availability checks."""

    evidenceActivated = Signal(object)

    def __init__(self, parent=None, base_dir=None, scene_dir=None):
        super().__init__(parent)
        self.setObjectName("reportEvidencePanel")
        self._evidence = []
        self._buttons = []
        self._button_entries = {}
        self._base_dir = self._normalize_base(
            base_dir if base_dir is not None else scene_dir
        )
        self._base_dir_invalid = bool(
            (base_dir is not None or scene_dir is not None)
            and self._base_dir is None
        )

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self.empty_label = QLabel(i18n.translate_text("暂无证据"), self)
        self.empty_label.setObjectName("reportEvidenceEmpty")
        self.empty_label.setVisible(True)
        self._layout.addWidget(self.empty_label)
        self._button_layout = QVBoxLayout()
        self._button_layout.setContentsMargins(0, 0, 0, 0)
        self._button_layout.setSpacing(6)
        self._layout.addLayout(self._button_layout)
        self._layout.addStretch(1)
        self._render()

    # --------------------------------------------------------------- public

    def set_evidence(self, evidence, base_dir=None, scene_dir=None):
        if base_dir is not None or scene_dir is not None:
            self._base_dir = self._normalize_base(
                base_dir if base_dir is not None else scene_dir
            )
            self._base_dir_invalid = self._base_dir is None
        self._evidence = [
            item for item in (evidence or []) if isinstance(item, dict)
        ]
        self._render()

    def retranslate(self):
        """Re-render button labels/tooltips after a runtime language change."""
        self._render()

    def evidence(self):
        return list(self._evidence)

    def buttons(self):
        return list(self._buttons)

    def entry_for_button(self, button):
        """Return the original evidence dict represented by ``button``."""
        return self._button_entries.get(button)

    def clear(self):
        self.set_evidence([])

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _normalize_base(value):
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return os.path.abspath(os.path.expanduser(text))

    def _resolve_path(self, path):
        expanded = os.path.expanduser(path)
        if os.path.isabs(expanded) or not self._base_dir:
            return os.path.abspath(expanded)
        return os.path.abspath(os.path.join(self._base_dir, expanded))

    def _path_allowed(self, resolved_path):
        if not self._base_dir or not resolved_path:
            return True
        try:
            base_real = os.path.realpath(self._base_dir)
            target_real = os.path.realpath(resolved_path)
            return os.path.commonpath([base_real, target_real]) == base_real
        except (OSError, ValueError):
            return False

    def _render(self):
        self._clear_buttons()
        for entry in self._evidence:
            label, resolved_path, available, tooltip = self._describe(entry)
            button = QPushButton(label, self)
            button.setObjectName("reportEvidenceButton")
            button.setProperty("evidenceKind", _text(entry.get("kind")))
            button.setProperty("evidencePath", resolved_path)
            button.setToolTip(tooltip)
            button.setEnabled(available)
            button.clicked.connect(
                lambda _checked=False, item=entry: self.evidenceActivated.emit(
                    item
                )
            )
            self._button_layout.addWidget(button)
            self._buttons.append(button)
            self._button_entries[button] = entry
        self.empty_label.setText(i18n.translate_text("暂无证据"))
        self.empty_label.setVisible(not self._evidence)

    def _clear_buttons(self):
        for button in self._buttons:
            try:
                button.clicked.disconnect()
            except (RuntimeError, TypeError):
                pass
            self._button_layout.removeWidget(button)
            button.setParent(None)
            button.deleteLater()
        self._buttons = []
        self._button_entries = {}

    def _describe(self, entry):
        label = (
            _text(entry.get("label"))
            or _text(entry.get("name"))
            or _text(entry.get("title"))
            or _text(entry.get("path"))
            or _text(entry.get("kind"))
            or "证据"
        )
        label = i18n.translate_text(label)
        path = _text(entry.get("path"))
        kind = _text(entry.get("kind"))
        status = _text(entry.get("status"))

        if "available" in entry:
            available = _flag(entry.get("available"))
            unavailable_reason = "" if available else "不可用"
        elif status:
            lowered = status.lower()
            blocked = lowered in (
                "missing",
                "invalid",
                "failed",
                "error",
                "unavailable",
            )
            available = not blocked
            unavailable_reason = (
                _STATUS_REASONS.get(lowered, status) if blocked else ""
            )
        else:
            available = True
            unavailable_reason = ""

        resolved_path = ""
        is_file = False
        is_dir = False
        if path:
            resolved_path = self._resolve_path(path)
            is_file = os.path.isfile(resolved_path)
            is_dir = os.path.isdir(resolved_path)
            exists = os.path.exists(resolved_path)
            expects_dir = _expects_directory(kind)
            if self._base_dir_invalid or not self._path_allowed(resolved_path):
                available = False
                unavailable_reason = "路径超出报告目录"
            elif not exists:
                available = False
                unavailable_reason = (
                    "目录不存在" if expects_dir else "文件不存在"
                )
            elif expects_dir and not is_dir:
                available = False
                unavailable_reason = "不是目录"
            elif not expects_dir and not is_file:
                available = False
                unavailable_reason = "不是文件"

        tooltip_parts = []
        if kind:
            tooltip_parts.append(
                "{}: {}".format(i18n.translate_text("类型"), kind)
            )
        if status:
            tooltip_parts.append(
                "{}: {}".format(i18n.translate_text("状态"), status)
            )
        if path:
            if resolved_path and (is_file or is_dir):
                path_kind = i18n.translate_text(
                    "目录" if is_dir else "文件"
                )
                tooltip_parts.append(
                    "{} ({}): {}".format(
                        i18n.translate_text("路径"),
                        path_kind,
                        resolved_path,
                    )
                )
            else:
                tooltip_parts.append(
                    "{}: {}".format(
                        i18n.translate_text("路径"), resolved_path or path
                    )
                )
        if not available and unavailable_reason:
            tooltip_parts.append(i18n.translate_text(unavailable_reason))
        tooltip = "\n".join(tooltip_parts) or label
        return label, resolved_path, available, tooltip
