"""Report hotspot table with stable columns and raw row payloads."""
from __future__ import annotations

import math

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
)

from perfcattle.desktop import i18n

COLUMNS = ("时间", "类型", "实例", "主指标", "次指标", "风险", "证据", "操作")

_TYPE_LABELS = {
    "slow_frame": "低帧率帧",
    "jank": "Jank",
    "thermal": "温度",
    "memory_growth": "内存增长",
    "memory": "内存",
    "gpu": "GPU",
    "unity": "Unity",
    "frame": "帧",
    "event": "事件",
    "capture": "捕获",
    "anomaly": "异常",
}

_RISK_LABELS = {
    "critical": "严重",
    "warning": "警告",
    "info": "提示",
    "good": "正常",
    "ok": "正常",
}
_RISK_RANK = {
    "critical": 0,
    "warning": 1,
    "info": 2,
    "good": 3,
    "ok": 3,
}


def _finite(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return None
    return number if math.isfinite(number) else None


def _format_number(value):
    number = _finite(value)
    if number is None:
        return None
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return ("{:.3f}".format(number)).rstrip("0").rstrip(".")


def _text(value):
    if value is None:
        return ""
    return str(value).strip()


def _format_value(value, unit=""):
    if value is None:
        return ""
    number = _finite(value)
    if number is not None:
        text = _format_number(number)
    else:
        text = _text(value)
    unit = _text(unit)
    if text and unit:
        if unit in ("%", "°C"):
            return "{}{}".format(text, unit)
        return "{} {}".format(text, unit)
    return text


def _format_evidence(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("label", "name", "path", "title"):
            text = _text(value.get(key))
            if text:
                return text
        return ""
    if isinstance(value, (list, tuple, set)):
        parts = [_format_evidence(item) for item in value]
        return ", ".join(part for part in parts if part)
    return _text(value)


class _SortableItem(QTableWidgetItem):
    """Table item with an explicit comparable sort key."""

    def __init__(self, text, sort_key):
        super().__init__(str(text))
        self._sort_key = sort_key

    def __lt__(self, other):
        if isinstance(other, _SortableItem):
            try:
                return self._sort_key < other._sort_key
            except TypeError:
                pass
        return super().__lt__(other)


def _sort_number(value):
    number = _finite(value)
    if number is not None:
        return (0, number)
    return (1, _text(value).casefold())


def _sort_text(value):
    return (1, _text(value).casefold())


class HotspotTable(QTableWidget):
    """Fixed-column table for report hotspots."""

    hotspotActivated = Signal(object)

    def __init__(self, parent=None):
        super().__init__(0, len(COLUMNS), parent)
        self.setObjectName("hotspotTable")
        self._hotspots = []
        self.setHorizontalHeaderLabels(
            [i18n.translate_text(column) for column in COLUMNS]
        )
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setAlternatingRowColors(True)
        self.verticalHeader().setVisible(False)
        header = self.horizontalHeader()
        for column in range(len(COLUMNS)):
            mode = (
                QHeaderView.Stretch
                if column in (3, 4, 6, 7)
                else QHeaderView.ResizeToContents
            )
            header.setSectionResizeMode(column, mode)
        self.setSortingEnabled(True)
        self.cellDoubleClicked.connect(self._on_double_clicked)

    # --------------------------------------------------------------- public

    def set_hotspots(self, hotspots):
        items = [
            item for item in (hotspots or []) if isinstance(item, dict)
        ]
        self._hotspots = list(items)
        self._populate()

    def retranslate(self):
        """Re-render headers and rows after a runtime language change."""
        self.setHorizontalHeaderLabels(
            [i18n.translate_text(column) for column in COLUMNS]
        )
        self._populate()

    def _populate(self):
        self.setSortingEnabled(False)
        try:
            self.clearContents()
            self.setRowCount(len(self._hotspots))
            for row, hotspot in enumerate(self._hotspots):
                values, sort_keys = self._row_values(hotspot)
                for column, value in enumerate(values):
                    cell = _SortableItem(value, sort_keys[column])
                    cell.setData(Qt.UserRole, hotspot)
                    self.setItem(row, column, cell)
        finally:
            # Reset the sort indicator so new data keeps its original order.
            self.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)
            self.setSortingEnabled(True)

    def hotspots(self):
        return list(self._hotspots)

    def hotspot_at(self, row):
        if row < 0 or row >= self.rowCount():
            return None
        item = self.item(row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    # -------------------------------------------------------------- mapping

    def _row_values(self, hotspot):
        not_collected = i18n.translate_text("未采集")
        not_applicable = i18n.translate_text("不适用")

        time_value = hotspot.get("time")
        if time_value is None:
            time_value = hotspot.get("timestamp")
        if time_value is None:
            time_value = hotspot.get("t")
        if time_value is None:
            time_value = hotspot.get("x")
        time_text = _format_number(time_value) or _text(time_value)
        if time_text:
            time_text = "{} s".format(time_text)
        else:
            time_text = not_collected
        time_sort = (
            _sort_number(time_value)
            if time_value is not None
            else _sort_text(not_collected)
        )

        raw_type = _text(hotspot.get("type") or hotspot.get("kind"))
        type_label = _text(hotspot.get("type_label"))
        if not type_label:
            type_label = _TYPE_LABELS.get(raw_type, raw_type)
        if not type_label:
            type_label = _text(hotspot.get("label"))
        type_display = (
            i18n.translate_text(type_label)
            if type_label
            else not_collected
        )

        instance = ""
        for key in ("instance", "target", "name", "process", "device", "scene"):
            instance = _text(hotspot.get(key))
            if instance:
                break
        if not instance:
            label = _text(hotspot.get("label"))
            if label and label != type_label:
                instance = label
        if not instance:
            instance = _text(hotspot.get("source"))
        instance = (
            i18n.translate_text(instance) if instance else not_collected
        )

        primary_value = hotspot.get("primary")
        primary_display = ""
        primary_sort_source = None
        if primary_value is not None and _text(primary_value):
            primary_display = _text(primary_value)
            primary_sort_source = primary_value
        elif hotspot.get("value") is not None:
            primary_display = _format_value(
                hotspot.get("value"), hotspot.get("unit")
            )
            primary_sort_source = hotspot.get("value")
        primary = (
            i18n.translate_text(primary_display)
            if primary_display
            else not_collected
        )

        secondary_display = ""
        for key in ("secondary", "secondary_metric", "detail"):
            if hotspot.get(key) not in (None, ""):
                value = hotspot.get(key)
                if isinstance(value, dict):
                    secondary_display = ", ".join(
                        "{}: {}".format(k, v) for k, v in value.items()
                    )
                else:
                    secondary_display = _text(value)
                break
        if not secondary_display and hotspot.get("threshold") is not None:
            threshold = _format_value(
                hotspot.get("threshold"), hotspot.get("unit")
            )
            if threshold:
                secondary_display = "{} {}".format(
                    i18n.translate_text("阈值"), threshold
                )
        secondary = (
            i18n.translate_text(secondary_display)
            if secondary_display
            else not_collected
        )

        risk_raw = _text(hotspot.get("risk"))
        risk_key = risk_raw.lower()
        if not risk_raw:
            risk_text = not_collected
            risk_sort = _sort_text(not_collected)
        else:
            risk_text = i18n.translate_text(
                _RISK_LABELS.get(risk_key, risk_raw)
            )
            risk_sort = (
                (0, _RISK_RANK[risk_key])
                if risk_key in _RISK_RANK
                else _sort_text(risk_text)
            )

        evidence = _format_evidence(hotspot.get("evidence"))
        if not evidence:
            evidence = _format_evidence(hotspot.get("source"))
        if not evidence:
            evidence = _format_evidence(hotspot.get("path"))
        if not evidence:
            evidence = _format_evidence(hotspot.get("capture"))
        evidence = (
            i18n.translate_text(evidence) if evidence else not_applicable
        )

        action_raw = _text(hotspot.get("action"))
        action_key = action_raw.lower()
        if hotspot.get("action") is False or action_key in (
            "none",
            "n/a",
            "na",
            "not_applicable",
            "not applicable",
            "unavailable",
            "不适用",
        ):
            action = not_applicable
        elif action_raw:
            action = i18n.translate_text(action_raw)
        else:
            # Missing action keeps the default locate affordance.
            action = i18n.translate_text("定位")

        values = [
            time_text,
            type_display,
            instance,
            primary,
            secondary,
            risk_text,
            evidence,
            action,
        ]
        sort_keys = [
            time_sort,
            _sort_text(type_display),
            _sort_text(instance),
            _sort_number(
                primary_sort_source
                if primary_sort_source is not None
                else primary
            ),
            _sort_text(secondary),
            risk_sort,
            _sort_text(evidence),
            _sort_text(action),
        ]
        return values, sort_keys

    # -------------------------------------------------------------- signals

    def _emit_row(self, row):
        hotspot = self.hotspot_at(row)
        if hotspot is not None:
            self.hotspotActivated.emit(hotspot)

    def _on_double_clicked(self, row, _column):
        self._emit_row(row)

    def keyPressEvent(self, event):  # noqa: N802 - Qt override
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            row = self.currentRow()
            if row < 0:
                selected = self.selectionModel().selectedRows()
                if selected:
                    row = selected[0].row()
            if row >= 0:
                self._emit_row(row)
                event.accept()
                return
        super().keyPressEvent(event)
