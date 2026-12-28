"""Responsive grid of live metric cards keyed by metric name."""
from __future__ import annotations

import math

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QLabel, QSizePolicy, QWidget

from perfcattle.desktop import i18n
from perfcattle.desktop.theme import COLORS, METRIC_BADGES

from .metric_card import MetricCard

#: Display titles for the sampler metric names.
METRIC_TITLES = {
    "cpu": "CPU",
    "cpu_core": "CPU 核心",
    "memory": "内存",
    "memory_detail": "内存明细",
    "fps": "FPS",
    "gpu": "GPU",
    "gpu_stats": "GPU 状态",
    "network": "网络",
    "battery": "电量",
    "disk": "磁盘",
    "file_io": "文件 IO",
    "thermal": "温度",
    "energy": "能耗",
}

#: Flattened ``gpu_stats`` keys, their display labels and units.
#: Keys/units mirror ``perfcattle/application/samplers.py`` (``data`` dict) and
#: ``perfcattle/collector/gpu_stats.py``: percentages, MHz, Celsius, MB and
#: bandwidth in MB/s.
GPU_STATS_FIELDS = (
    ("gpu_util", "负载", "%"),
    ("gpu_clock", "频率", "MHz"),
    ("gpu_mem_app", "应用显存", "MB"),
    ("gpu_mem_total", "总显存", "MB"),
    ("gpu_temp", "温度", "°C"),
    ("gpu_bw_read", "读", "MB/s"),
    ("gpu_bw_write", "写", "MB/s"),
    ("gpu_bus", "总线", "MHz"),
    ("gpu_overdraw", "Overdraw", "x"),
)


def _format_gpu_stats_field(label, unit, value, *, primary=False):
    number = _fmt(value, 1)
    if primary:
        # The primary value's unit is rendered by the metric card itself.
        return "{} {}".format(label, number)
    if unit == "%":
        return "{} {}%".format(label, number)
    if unit == "x":
        return "{} {}{}".format(label, number, unit)
    return "{} {} {}".format(label, number, unit)


def _availability_note(values):
    if not isinstance(values, dict):
        return ""
    note = values.get("error") or values.get("fallback_reason")
    if note:
        return str(note)
    status = str(values.get("status") or "").strip()
    if status.lower() in ("", "ok", "cached", "success"):
        return ""
    return status


def _append_note(subtitle, values):
    note = _availability_note(values)
    if not note:
        return subtitle
    return "{} · {}".format(subtitle, note) if subtitle else note


def _format_gpu_stats(values):
    data = values.get("data")
    data = data if isinstance(data, dict) else values
    fields = {key: (label, unit) for key, label, unit in GPU_STATS_FIELDS}
    primary_key = None
    for key, _label, _unit in GPU_STATS_FIELDS:
        if _number(data.get(key)) is not None:
            primary_key = key
            break
    if primary_key is None:
        return "--", "", _append_note("", values)
    label, primary_unit = fields[primary_key]
    if primary_key == "gpu_util":
        main = _format_gpu_stats_field(
            label, primary_unit, data[primary_key], primary=True
        )
    else:
        main = _fmt(data[primary_key], 1)
    parts = []
    mem_app = _number(data.get("gpu_mem_app"))
    mem_total = _number(data.get("gpu_mem_total"))
    if mem_app is not None and mem_total is not None:
        parts.append(
            "显存 {} MB / {} MB".format(_fmt(mem_app, 1), _fmt(mem_total, 1))
        )
    for key, field_label, field_unit in GPU_STATS_FIELDS:
        if key == primary_key:
            continue
        if key in ("gpu_mem_app", "gpu_mem_total") and mem_app is not None and mem_total is not None:
            continue
        if _number(data.get(key)) is None:
            continue
        parts.append(
            _format_gpu_stats_field(field_label, field_unit, data[key])
        )
    return main, primary_unit, _append_note(" · ".join(parts), values)


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return None
    if not math.isfinite(number):
        return None
    return number


def _fmt(value, decimals=1):
    number = _number(value)
    if number is None:
        return "--"
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return ("{:.%df}" % decimals).format(number).rstrip("0").rstrip(".")


def _thermal_celsius(raw):
    number = _number(raw)
    if number is None:
        return None
    celsius = number / 1000.0 if abs(number) > 1000 else number
    if celsius < 5 or celsius > 150:
        return None
    return celsius


def _trend_value(name, values):
    """Extract one numeric value for the card's inline sparkline."""
    if not isinstance(values, dict):
        return None
    if name == "cpu":
        return _number(values.get("appCpuRate"))
    if name == "cpu_core":
        cores = values.get("coreCpuRate") or []
        numbers = [
            number
            for number in (_number(item) for item in cores)
            if number is not None
        ]
        return sum(numbers) / len(numbers) if numbers else None
    if name == "memory":
        return _number(values.get("totalPass"))
    if name == "memory_detail":
        detail = values.get("memory_detail")
        detail = detail if isinstance(detail, dict) else {}
        value = detail.get("private_pss")
        if value is None:
            value = detail.get("java_heap")
        return _number(value)
    if name == "fps":
        return _number(values.get("fps"))
    if name == "gpu":
        return _number(values.get("gpu"))
    if name == "gpu_stats":
        data = values.get("data")
        data = data if isinstance(data, dict) else values
        return _number(data.get("gpu_util"))
    if name == "network":
        up = _number(values.get("upflow"))
        down = _number(values.get("downflow"))
        numbers = [value for value in (up, down) if value is not None]
        return sum(numbers) if numbers else None
    if name == "battery":
        if "level" in values:
            return _number(values.get("level"))
        return _number(values.get("temperature"))
    if name == "disk":
        used = _number(values.get("used"))
        return used / 1024.0 if used is not None else None
    if name == "file_io":
        read = _number(values.get("read"))
        write = _number(values.get("write"))
        numbers = [value for value in (read, write) if value is not None]
        return sum(numbers) if numbers else None
    if name == "thermal":
        sensors = values.get("sensors") or []
        readings = []
        for sensor in sensors:
            if not isinstance(sensor, dict):
                continue
            celsius = _thermal_celsius(sensor.get("temp"))
            if celsius is None:
                celsius = _thermal_celsius(sensor.get("celsius"))
            if celsius is not None:
                readings.append(celsius)
        return max(readings) if readings else None
    if name == "energy":
        value = values.get("value")
        if isinstance(value, dict):
            numbers = [
                number
                for number in (_number(item) for item in value.values())
                if number is not None
            ]
            return sum(numbers) if numbers else None
        if isinstance(value, (list, tuple)):
            numbers = [
                number
                for number in (_number(item) for item in value)
                if number is not None
            ]
            return sum(numbers) if numbers else None
        return _number(value)
    return _number(values.get("value"))


def format_metric(name, values):
    """Return ``(value_text, unit, subtitle)`` for one metric payload's values."""
    values = values if isinstance(values, dict) else {}

    if name == "cpu":
        app = _fmt(values.get("appCpuRate"), 1)
        system = _fmt(values.get("systemCpuRate"), 1)
        subtitle = "系统 {}%".format(system) if system != "--" else ""
        return app, "%", _append_note(subtitle, values)

    if name == "cpu_core":
        cores = values.get("coreCpuRate") or []
        numbers = [number for number in (_number(item) for item in cores) if number is not None]
        if not numbers:
            return "--", "%", _append_note("", values)
        average = sum(numbers) / len(numbers)
        parts = " / ".join(_fmt(number, 1) for number in numbers[:8])
        return _fmt(average, 1), "%", _append_note("核心: {} %".format(parts), values)

    if name == "memory":
        total = _fmt(values.get("totalPass"), 1)
        swap = _fmt(values.get("swapPass"), 1)
        subtitle = "Swap {} MB".format(swap) if swap != "--" else ""
        return total, "MB", _append_note(subtitle, values)

    if name == "memory_detail":
        detail = values.get("memory_detail")
        detail = detail if isinstance(detail, dict) else {}
        if not values.get("available", bool(detail)):
            return "--", "MB", _append_note("不可用", values)
        main = detail.get("private_pss")
        if main is None:
            main = detail.get("java_heap")
        java = _fmt(detail.get("java_heap"), 1)
        native = _fmt(detail.get("native_heap"), 1)
        subtitle = "Java {} MB · Native {} MB".format(java, native)
        return _fmt(main, 1), "MB", _append_note(subtitle, values)

    if name == "fps":
        fps = _fmt(values.get("fps"), 1)
        parts = []
        jank = values.get("jank")
        if jank is not None:
            parts.append("Jank {}".format(_fmt(jank, 1)))
        if values.get("error"):
            parts.append(str(values.get("error")))
        elif values.get("status") not in (None, "", "ok", "OK"):
            parts.append(str(values.get("status")))
        return fps, "fps", " · ".join(parts)

    if name == "gpu":
        gpu = _fmt(values.get("gpu"), 1)
        parts = []
        if values.get("error"):
            parts.append(str(values.get("error")))
        elif values.get("status") not in (None, "", "ok", "OK"):
            parts.append(str(values.get("status")))
        return gpu, "%", " · ".join(parts)

    if name == "gpu_stats":
        return _format_gpu_stats(values)

    if name == "network":
        up = _fmt(values.get("upflow"), 1)
        down = _fmt(values.get("downflow"), 1)
        if up == "--" and down == "--":
            return "--", "KB", _append_note("", values)
        return "↑{} ↓{}".format(up, down), "KB", _append_note("", values)

    if name == "battery":
        if "level" in values:
            level = _fmt(values.get("level"), 1)
            temperature = _fmt(values.get("temperature"), 1)
            subtitle = (
                "温度 {} °C".format(temperature)
                if temperature != "--"
                else ""
            )
            return level, "%", _append_note(subtitle, values)
        temperature = _fmt(values.get("temperature"), 1)
        parts = []
        if values.get("current") is not None:
            parts.append("电流 {} mA".format(_fmt(values.get("current"), 1)))
        if values.get("voltage") is not None:
            parts.append("电压 {} V".format(_fmt(values.get("voltage"), 2)))
        return temperature, "°C", _append_note(" · ".join(parts), values)

    if name == "disk":
        used = _number(values.get("used"))
        free = _number(values.get("free"))
        used_text = _fmt(used / 1024.0, 1) if used is not None else "--"
        subtitle = (
            "可用 {} MB".format(_fmt(free / 1024.0, 1))
            if free is not None
            else ""
        )
        return used_text, "MB", _append_note(subtitle, values)

    if name == "file_io":
        read = _fmt(values.get("read"), 1)
        write = _fmt(values.get("write"), 1)
        if read == "--" and write == "--":
            return "--", "KB", _append_note("", values)
        return "读 {} · 写 {}".format(read, write), "KB", _append_note("", values)

    if name == "thermal":
        sensors = values.get("sensors") or []
        readings = []
        for sensor in sensors:
            if not isinstance(sensor, dict):
                continue
            celsius = _thermal_celsius(sensor.get("temp"))
            if celsius is None:
                celsius = _thermal_celsius(sensor.get("celsius"))
            if celsius is None:
                continue
            label = sensor.get("name") or sensor.get("type") or sensor.get("zone") or "sensor"
            readings.append((str(label), celsius))
        if not readings:
            return "--", "°C", _append_note("", values)
        hottest = max(celsius for _, celsius in readings)
        subtitle = " · ".join(
            "{} {:.1f}°C".format(label, celsius)
            for label, celsius in readings[:4]
        )
        return _fmt(hottest, 1), "°C", _append_note(subtitle, values)

    if name == "energy":
        value = values.get("value")
        if isinstance(value, dict):
            numbers = [
                number
                for number in (_number(item) for item in value.values())
                if number is not None
            ]
            total = sum(numbers) if numbers else None
            subtitle = "{} 项".format(len(numbers)) if numbers else ""
            return _fmt(total, 2), "", _append_note(subtitle, values)
        if isinstance(value, (list, tuple)):
            numbers = [
                number
                for number in (_number(item) for item in value)
                if number is not None
            ]
            return _fmt(sum(numbers) if numbers else None, 2), "", ""
        return _fmt(value, 2), "", ""

    # Unknown/future metrics: show the first scalar value found.
    if "value" in values:
        return _fmt(values.get("value"), 2), "", ""
    for key, value in values.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return _fmt(value, 2), "", str(key)
    return "--", "", ""


class MetricGrid(QWidget):
    """Grid of :class:`MetricCard` widgets keyed by metric name."""

    COLUMNS = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("metricGrid")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setHorizontalSpacing(12)
        self._layout.setVerticalSpacing(12)
        for column in range(self.COLUMNS):
            self._layout.setColumnStretch(column, 1)
        self.cards = {}
        self._order = []
        self._columns = self.COLUMNS
        self._history = {}
        self.placeholder = QLabel("等待采集数据…", self)
        self.placeholder.setObjectName("metricPlaceholder")
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setStyleSheet(
            "color: {}; font-size: 13px; padding: 26px 0;".format(
                COLORS["subtle"]
            )
        )
        self._layout.addWidget(self.placeholder, 0, 0, 1, self._columns)

    def card(self, name):
        return self.cards.get(name)

    def metric_card(self, name):
        """Return the card for ``name`` (or ``None``)."""
        return self.cards.get(name)

    def metric_value(self, name):
        """Return the formatted value text for ``name`` (or ``None``)."""
        card = self.cards.get(name)
        return card.value if card is not None else None

    def _column_count(self):
        width = self.width()
        if width >= 1040:
            return 4
        if width >= 760:
            return 3
        if width >= 480:
            return 2
        return 1

    @staticmethod
    def _span_for(name, columns, column):
        if name == "gpu_stats" and columns >= 2 and column + 2 <= columns:
            return 2
        return 1

    def _layout_cards(self, columns):
        for name in self._order:
            self._layout.removeWidget(self.cards[name])
        self._layout.removeWidget(self.placeholder)
        self._layout.addWidget(self.placeholder, 0, 0, 1, columns)
        if not self._order:
            self.placeholder.show()
            return
        row = 0
        column = 0
        for name in self._order:
            span = self._span_for(name, columns, column)
            if span == 1 and name == "gpu_stats" and columns >= 2 and column == columns - 1:
                # Keep the featured card on one row instead of splitting it.
                row += 1
                column = 0
                span = 2
            self._layout.addWidget(self.cards[name], row, column, 1, span)
            column += span
            if column >= columns:
                row += 1
                column = 0

    def _relayout(self):
        columns = self._column_count()
        if columns == self._columns:
            return
        self._columns = columns
        for column in range(self.COLUMNS):
            self._layout.setColumnStretch(column, 1 if column < columns else 0)
        self._layout_cards(columns)

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._relayout()

    def update_metric(self, name, payload):
        """Create or update the card for ``name`` from an event/values payload."""
        if not name:
            return None
        if not isinstance(payload, dict):
            payload = getattr(payload, "payload", None) or {}
        if not isinstance(payload, dict):
            payload = {}
        values = payload.get("values")
        if not isinstance(values, dict):
            values = payload
        card = self.cards.get(name)
        if card is None:
            columns = self._columns or self.COLUMNS
            card = MetricCard(
                i18n.translate_text(METRIC_TITLES.get(name, str(name))), self
            )
            glyph, color = METRIC_BADGES.get(
                name, ("".join(ch for ch in str(name)[:3]).upper() or "M", COLORS["primary"])
            )
            card.set_badge(glyph, color)
            self.cards[name] = card
            self._order.append(name)
            self._layout_cards(columns)
            self.placeholder.hide()
        value, unit, subtitle = format_metric(name, values)
        card.set_value(
            i18n.translate_text(value),
            unit,
            subtitle=i18n.translate_text(subtitle),
        )
        number = _trend_value(name, values)
        if number is not None:
            history = self._history.setdefault(name, [])
            history.append(number)
            if len(history) > 60:
                del history[:-60]
            card.set_history(history)
        return card

    def reset_history(self):
        """Clear all inline trend lines (called when a new capture starts)."""
        self._history = {}
        for card in self.cards.values():
            card.clear_history()
