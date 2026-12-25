"""Lightweight runtime bilingual (Chinese / English) UI text support."""
from __future__ import annotations

import re

from PySide6.QtWidgets import (
    QAbstractButton,
    QComboBox,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QTabWidget,
    QTableWidget,
    QTreeWidget,
    QWidget,
)

from perfcattle.desktop.i18n_texts import PHRASES, TEXTS

_LANGUAGE = "cn"
_EN_TO_CN = {en: cn for cn, en in TEXTS.items()}
_PHRASES_EN = sorted(PHRASES, key=lambda pair: len(pair[0]), reverse=True)
_PHRASES_CN = sorted(
    [(cn, en) for cn, en in PHRASES if en], key=lambda pair: len(pair[1]), reverse=True
)


def normalize_language(value):
    text = str(value or "").strip().lower()
    if text in ("en", "english", "英文", "英语") or text.startswith("en"):
        return "en"
    return "cn"


def current_language():
    return _LANGUAGE


def set_language(value):
    global _LANGUAGE
    _LANGUAGE = normalize_language(value)
    return _LANGUAGE


def translate_text(text):
    if not isinstance(text, str) or not text:
        return text
    if _LANGUAGE == "en":
        exact = TEXTS.get(text)
        if exact is not None:
            return exact
        result = text
        for cn, en in _PHRASES_EN:
            if cn and cn in result:
                result = result.replace(cn, en)
        result = re.sub(r"(\d+(?:\.\d+)?) 秒", r"\1 s", result)
        return result
    exact = _EN_TO_CN.get(text)
    if exact is not None:
        return exact
    result = text
    result = re.sub(r"(\d+(?:\.\d+)?) s\b", r"\1 秒", result)
    for cn, en in _PHRASES_CN:
        if en and en in result:
            result = result.replace(en, cn)
    return result


def tr(cn, en):
    return en if _LANGUAGE == "en" else cn


def _set_property_text(widget, getter, setter):
    try:
        value = getter()
    except Exception:
        return
    if not isinstance(value, str) or not value:
        return
    new_value = translate_text(value)
    if new_value != value:
        try:
            setter(new_value)
        except Exception:
            pass


def _apply_widget(widget):
    if isinstance(widget, (QLabel, QAbstractButton)):
        _set_property_text(widget, widget.text, widget.setText)
    elif isinstance(widget, QGroupBox):
        _set_property_text(widget, widget.title, widget.setTitle)
    elif isinstance(widget, QTabWidget):
        for index in range(widget.count()):
            text = widget.tabText(index)
            new_text = translate_text(text)
            if new_text != text:
                widget.setTabText(index, new_text)
    elif isinstance(widget, QComboBox):
        for index in range(widget.count()):
            text = widget.itemText(index)
            new_text = translate_text(text)
            if new_text != text:
                widget.setItemText(index, new_text)
    elif isinstance(widget, QTableWidget):
        for column in range(widget.columnCount()):
            item = widget.horizontalHeaderItem(column)
            if item is not None:
                new_text = translate_text(item.text())
                if new_text != item.text():
                    item.setText(new_text)
    elif isinstance(widget, QTreeWidget):
        header = widget.headerItem()
        if header is not None:
            for column in range(widget.columnCount()):
                new_text = translate_text(header.text(column))
                if new_text != header.text(column):
                    header.setText(column, new_text)
    elif isinstance(widget, QListWidget):
        for row in range(widget.count()):
            item = widget.item(row)
            if item is not None:
                new_text = translate_text(item.text())
                if new_text != item.text():
                    item.setText(new_text)
    elif isinstance(widget, QLineEdit):
        _set_property_text(
            widget, widget.placeholderText, widget.setPlaceholderText
        )
    _set_property_text(widget, widget.toolTip, widget.setToolTip)
    _set_property_text(widget, widget.windowTitle, widget.setWindowTitle)


def apply_language(root):
    """Translate all standard widgets under ``root`` in place."""
    if root is None:
        return
    widgets = [root]
    try:
        widgets.extend(root.findChildren(QWidget))
    except Exception:
        pass
    hooks = []
    seen = set()
    for widget in widgets:
        if id(widget) in seen:
            continue
        seen.add(id(widget))
        try:
            _apply_widget(widget)
        except Exception:
            pass
        hook = getattr(widget, "retranslate", None)
        if callable(hook):
            hooks.append(hook)
    for hook in hooks:
        try:
            hook()
        except Exception:
            pass
