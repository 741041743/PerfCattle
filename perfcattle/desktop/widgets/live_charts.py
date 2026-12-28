"""Real-time multi-metric charts for the live capture page.

Mirrors the original web live page: every enabled metric gets its own line
chart with multiple series where appropriate (CPU app/system, memory + swap,
GPU clock/bus/memory/bandwidth/temperature, thermal sensors, ...).  Charts are
created lazily as metric events arrive and keep a bounded rolling history so
long captures stay smooth.
"""
from __future__ import annotations

import math
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QLabel, QSizePolicy, QWidget

from perfcattle.desktop.theme import COLORS

from .charts import LineChartWidget

MAX_POINTS = 600

#: chart id -> (title, y-axis label)
CHART_DEFINITIONS = {
    "cpu": ("CPU 使用率 (%)", "%"),
    "cpu_core": ("CPU 核心使用率 (%)", "%"),
    "memory": ("内存 (MB)", "MB"),
    "memory_detail": ("内存明细 (MB)", "MB"),
    "fps": ("FPS (Hz) / Jank", "FPS / 次"),
    "gpu": ("GPU 使用率 (%)", "%"),
    "gpu_clock": ("GPU 频率 / 总线 (MHz)", "MHz"),
    "gpu_memory": ("GPU 显存占用 (MB)", "MB"),
    "gpu_bandwidth": ("GPU 显存带宽 (MB/s · MB/帧)", "MB/s"),
    "gpu_temp": ("GPU 温度 (°C)", "°C"),
    "gpu_overdraw": ("GPU Overdraw (x)", "x"),
    "network": ("网络流量 (KB)", "KB"),
    "battery_level": ("电量 (%)", "%"),
    "battery_temp": ("电池温度 (°C)", "°C"),
    "battery_ios": ("电池电流 / 电压 / 功率", "mA / mV / mW"),
    "disk": ("磁盘空间 (MB)", "MB"),
    "file_io": ("文件 IO (KB)", "KB"),
    "thermal": ("温度传感器 (°C)", "°C"),
    "energy": ("能耗", ""),
}

#: metric name -> ordered chart ids fed by that metric event.
METRIC_CHARTS = {
    "cpu": ("cpu",),
    "cpu_core": ("cpu_core",),
    "memory": ("memory",),
    "memory_detail": ("memory_detail",),
    "fps": ("fps",),
    "gpu": ("gpu",),
    "gpu_stats": (
        "gpu_clock",
        "gpu_memory",
        "gpu_bandwidth",
        "gpu_temp",
        "gpu_overdraw",
    ),
    "network": ("network",),
    "battery": ("battery_level", "battery_temp", "battery_ios"),
    "disk": ("disk",),
    "file_io": ("file_io",),
    "thermal": ("thermal",),
    "energy": ("energy",),
}

#: The chart created even when a metric currently has no data (fallback state).
PRIMARY_CHART = {
    "cpu": "cpu",
    "cpu_core": "cpu_core",
    "memory": "memory",
    "memory_detail": "memory_detail",
    "fps": "fps",
    "gpu": "gpu",
    "gpu_stats": "gpu_clock",
    "network": "network",
    "battery": "battery_level",
    "disk": "disk",
    "file_io": "file_io",
    "thermal": "thermal",
    "energy": "energy",
}

MEMORY_DETAIL_LABELS = (
    ("java_heap", "Java Heap"),
    ("native_heap", "Native Heap"),
    ("code_pss", "Code"),
    ("stack_pss", "Stack"),
    ("graphics_pss", "Graphics"),
    ("private_pss", "Private"),
    ("system_pss", "System"),
)

_THERMAL_GROUPS = ("CPU", "GPU", "Memory", "Battery")
_UNAVAILABLE_STATUSES = {
    "unavailable",
    "missing",
    "permission_denied",
    "error",
    "disconnected",
    "invalid",
}


def _number(value):
    if isinstance(value, dict) and "value" in value:
        value = value.get("value")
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


def _values(payload):
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("values")
    if isinstance(nested, dict):
        return nested
    return payload


def _gpu_stats_data(values):
    data = values.get("data")
    return data if isinstance(data, dict) else values


def _thermal_celsius(raw):
    number = _number(raw)
    if number is None:
        return None
    celsius = number / 1000.0 if abs(number) > 1000 else number
    if celsius < 5 or celsius > 150:
        return None
    return round(celsius, 2)


def _is_unavailable(values):
    if not isinstance(values, dict):
        return False
    if values.get("error") or values.get("fallback_reason"):
        return True
    status = str(values.get("status") or "").strip().lower()
    return status in _UNAVAILABLE_STATUSES


class LiveCharts(QWidget):
    """Responsive grid of rolling real-time :class:`LineChartWidget`s."""

    COLUMNS = 2

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("liveCharts")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setHorizontalSpacing(12)
        self._layout.setVerticalSpacing(12)
        for column in range(self.COLUMNS):
            self._layout.setColumnStretch(column, 1)
        self._columns = self.COLUMNS
        self._charts = {}
        self._order = []
        self._history = {}
        self._unavailable = {}
        self._started_at = time.monotonic()
        self._last_fps = None
        self._last_fps_at = None
        self.placeholder = QLabel("开始采集后显示实时曲线", self)
        self.placeholder.setObjectName("liveChartsPlaceholder")
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setMinimumHeight(72)
        self.placeholder.setStyleSheet(
            "color: {}; font-size: 13px; padding: 22px 0;".format(
                COLORS["subtle"]
            )
        )
        self._layout.addWidget(self.placeholder, 0, 0, 1, self._columns)

    # --------------------------------------------------------------- public

    def chart(self, chart_id):
        return self._charts.get(chart_id)

    def chart_ids(self):
        return list(self._order)

    def reset(self):
        """Clear all curves before a new capture starts."""
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None and widget is not self.placeholder:
                widget.deleteLater()
        for chart in self._charts.values():
            chart.hide()
            chart.deleteLater()
        self._charts = {}
        self._order = []
        self._history = {}
        self._unavailable = {}
        self._started_at = time.monotonic()
        self._last_fps = None
        self._last_fps_at = None
        self._columns = self._column_count()
        self.placeholder.show()
        self._layout.addWidget(self.placeholder, 0, 0, 1, self._columns)

    def update_metric(self, name, payload):
        """Append one metric event's values to its charts."""
        name = str(name or "")
        chart_ids = METRIC_CHARTS.get(name)
        if not chart_ids:
            return
        values = _values(payload)
        now = time.monotonic()
        x = max(0.0, now - self._started_at)
        if name == "fps":
            fps = _number(values.get("fps"))
            if fps is not None and fps > 0:
                self._last_fps = fps
                self._last_fps_at = now
        primary = PRIMARY_CHART.get(name)
        for chart_id in chart_ids:
            samples = self._samples(chart_id, values, now)
            numeric = [
                (label, value)
                for label, value in samples
                if value is not None
            ]
            if not numeric:
                if chart_id == primary and chart_id not in self._charts:
                    self._ensure_chart(chart_id)
                    self._set_unavailable(
                        chart_id, _is_unavailable(values)
                    )
                continue
            self._ensure_chart(chart_id)
            self._set_unavailable(chart_id, False)
            history = self._history.setdefault(chart_id, {})
            for label, value in numeric:
                points = history.setdefault(label, [])
                points.append((x, value))
                if len(points) > MAX_POINTS:
                    del points[:-MAX_POINTS]
            chart = self._charts[chart_id]
            chart.set_series(
                [
                    (label, list(points))
                    for label, points in history.items()
                    if points
                ]
            )

    # -------------------------------------------------------------- rendering

    def _samples(self, chart_id, values, now):
        if chart_id == "cpu":
            return [
                ("应用", _number(values.get("appCpuRate"))),
                ("系统", _number(values.get("systemCpuRate"))),
            ]
        if chart_id == "cpu_core":
            cores = values.get("coreCpuRate")
            if not isinstance(cores, (list, tuple)):
                return []
            return [
                ("核心 {}".format(index), _number(value))
                for index, value in enumerate(cores)
            ]
        if chart_id == "memory":
            return [
                ("总内存", _number(values.get("totalPass"))),
                ("Swap", _number(values.get("swapPass"))),
            ]
        if chart_id == "memory_detail":
            detail = values.get("memory_detail")
            detail = detail if isinstance(detail, dict) else {}
            return [
                (label, _number(detail.get(key)))
                for key, label in MEMORY_DETAIL_LABELS
            ]
        if chart_id == "fps":
            return [
                ("FPS", _number(values.get("fps"))),
                ("Jank", _number(values.get("jank"))),
            ]
        if chart_id == "gpu":
            return [("GPU", _number(values.get("gpu")))]
        if chart_id.startswith("gpu_"):
            data = _gpu_stats_data(values)
            if chart_id == "gpu_clock":
                return [
                    ("频率", _number(data.get("gpu_clock"))),
                    ("总线", _number(data.get("gpu_bus"))),
                ]
            if chart_id == "gpu_memory":
                return [
                    ("应用显存", _number(data.get("gpu_mem_app"))),
                    ("总显存", _number(data.get("gpu_mem_total"))),
                ]
            if chart_id == "gpu_bandwidth":
                read = _number(data.get("gpu_bw_read"))
                write = _number(data.get("gpu_bw_write"))
                samples = [
                    ("读 (MB/s)", read),
                    ("写 (MB/s)", write),
                ]
                fps = self._last_fps
                if (
                    fps
                    and self._last_fps_at is not None
                    and now - self._last_fps_at <= 5.0
                ):
                    samples.extend(
                        [
                            (
                                "读/帧",
                                round(read / fps, 3)
                                if read is not None
                                else None,
                            ),
                            (
                                "写/帧",
                                round(write / fps, 3)
                                if write is not None
                                else None,
                            ),
                        ]
                    )
                return samples
            if chart_id == "gpu_temp":
                return [("GPU 温度", _number(data.get("gpu_temp")))]
            if chart_id == "gpu_overdraw":
                return [("Overdraw", _number(data.get("gpu_overdraw")))]
            return []
        if chart_id == "network":
            return [
                ("上行", _number(values.get("upflow"))),
                ("下行", _number(values.get("downflow"))),
            ]
        if chart_id == "battery_level":
            return [("电量", _number(values.get("level")))]
        if chart_id == "battery_temp":
            return [("温度", _number(values.get("temperature")))]
        if chart_id == "battery_ios":
            return [
                ("电流", _number(values.get("current"))),
                ("电压", _number(values.get("voltage"))),
                ("功率", _number(values.get("power"))),
            ]
        if chart_id == "disk":
            used = _number(values.get("used"))
            free = _number(values.get("free"))
            return [
                ("已用", used / 1024.0 if used is not None else None),
                ("可用", free / 1024.0 if free is not None else None),
            ]
        if chart_id == "file_io":
            return [
                ("读取", _number(values.get("read"))),
                ("写入", _number(values.get("write"))),
            ]
        if chart_id == "thermal":
            sensors = values.get("sensors")
            readings = {}
            if isinstance(sensors, list):
                for sensor in sensors:
                    if not isinstance(sensor, dict):
                        continue
                    label = (
                        sensor.get("name")
                        or sensor.get("type")
                        or sensor.get("zone")
                    )
                    if not label:
                        continue
                    celsius = _thermal_celsius(
                        sensor.get("temp", sensor.get("celsius"))
                    )
                    if celsius is None:
                        continue
                    previous = readings.get(str(label))
                    if previous is None or celsius > previous:
                        readings[str(label)] = celsius
            return [
                (label, readings.get(label)) for label in _THERMAL_GROUPS
            ] + [
                (label, value)
                for label, value in readings.items()
                if label not in _THERMAL_GROUPS
            ]
        if chart_id == "energy":
            value = values.get("value")
            if isinstance(value, dict):
                numbers = [
                    number
                    for number in (_number(item) for item in value.values())
                    if number is not None
                ]
                return [("总能耗", sum(numbers) if numbers else None)]
            if isinstance(value, (list, tuple)):
                numbers = [
                    number
                    for number in (_number(item) for item in value)
                    if number is not None
                ]
                return [("总能耗", sum(numbers) if numbers else None)]
            return [("总能耗", _number(value))]
        return []

    # ---------------------------------------------------------------- layout

    def _column_count(self):
        width = self.width()
        if width >= 960:
            return 2
        return 1

    def _layout_charts(self):
        for chart_id in self._order:
            self._layout.removeWidget(self._charts[chart_id])
        self._layout.removeWidget(self.placeholder)
        self._layout.addWidget(self.placeholder, 0, 0, 1, self._columns)
        if not self._order:
            self.placeholder.show()
            return
        row = 0
        column = 0
        for chart_id in self._order:
            self._layout.addWidget(
                self._charts[chart_id], row, column, 1, 1
            )
            column += 1
            if column >= self._columns:
                row += 1
                column = 0

    def _ensure_chart(self, chart_id):
        chart = self._charts.get(chart_id)
        if chart is not None:
            return chart
        title, y_label = CHART_DEFINITIONS.get(
            chart_id, (chart_id, "")
        )
        chart = LineChartWidget(self)
        chart.setObjectName("liveChart_{}".format(chart_id))
        chart.setMinimumHeight(210)
        chart.setMaximumHeight(250)
        chart.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        chart.set_title(title)
        chart.set_x_label("时间 (s)")
        chart.set_y_label(y_label)
        self._charts[chart_id] = chart
        self._order.append(chart_id)
        self.placeholder.hide()
        self._columns = self._column_count()
        self._layout_charts()
        return chart

    def _set_unavailable(self, chart_id, unavailable):
        chart = self._charts.get(chart_id)
        if chart is None:
            return
        self._unavailable[chart_id] = bool(unavailable)
        title, _y_label = CHART_DEFINITIONS.get(
            chart_id, (chart_id, "")
        )
        chart.set_title(
            "{} · 不可用".format(title) if unavailable else title
        )

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        super().resizeEvent(event)
        columns = self._column_count()
        if columns == self._columns:
            return
        self._columns = columns
        for column in range(self.COLUMNS):
            self._layout.setColumnStretch(
                column, 1 if column < columns else 0
            )
        self._layout_charts()
