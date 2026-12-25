# -*- coding: utf-8 -*-
"""Editable combo box with case-insensitive substring search."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtWidgets import QComboBox, QCompleter


class SearchableComboBox(QComboBox):
    """QComboBox whose editable text filters a case-insensitive substring popup.

    - Typing filters the completion popup (MatchContains, ignoring case).
    - Selecting an item (or pressing Enter) keeps the typed text usable as a
      manual value (``NoInsert``), so package names / ``pid:name`` values not
      present in the list can still be entered.
    - Focusing the line edit selects its current text so typing replaces the
      old value instead of appending to it.
    """

    def __init__(self, parent=None, placeholder: str = ""):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setMaxVisibleItems(20)
        self._select_all_on_focus = True
        line = self.lineEdit()
        if line is not None:
            if placeholder:
                line.setPlaceholderText(placeholder)
            line.installEventFilter(self)
        completer = self.completer()
        if completer is not None:
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(Qt.MatchContains)
            completer.setCompletionMode(QCompleter.PopupCompletion)

    def eventFilter(self, watched, event):
        line = self.lineEdit()
        if (
            watched is line
            and event.type() == QEvent.Type.FocusIn
            and line is not None
            and self._select_all_on_focus
        ):
            # Defer until the focus event finishes so the selection sticks.
            QTimer.singleShot(0, line.selectAll)
        return super().eventFilter(watched, event)

    def matching_items(self, text: str) -> list[str]:
        """Return items whose text contains ``text`` (case-insensitive)."""
        needle = str(text or "").strip().casefold()
        if not needle:
            return [self.itemText(i) for i in range(self.count())]
        return [
            self.itemText(i)
            for i in range(self.count())
            if needle in self.itemText(i).casefold()
        ]

    def set_items(self, items, current: str | None = None) -> None:
        """Replace items without auto-selecting the first entry.

        ``current`` is placed into the editable text when given. Signal
        emission is blocked while the model changes.
        """
        blocked = self.blockSignals(True)
        try:
            self.clear()
            self.addItems([str(item) for item in (items or [])])
            self.setCurrentIndex(-1)
            if current:
                self.setEditText(str(current))
        finally:
            self.blockSignals(blocked)
