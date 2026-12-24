"""Dependency-free line chart widget painted with QPainter.

Designed for archived report metrics: any number of series, optional title and
axis labels, automatic scaling and downsampling for large captures. No
matplotlib or other plotting dependency is required and ``grab()`` works with
Qt's offscreen platform plugin.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

#: Distinguishable series colours (dark enough on a light background).
SERIES_COLORS = (
    "#2563eb",
    "#0d9488",
    "#7c3aed",
    "#ea580c",
    "#db2777",
    "#0891b2",
    "#65a30d",
    "#9333ea",
)

MAX_POINTS = 2000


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


def downsample(points, max_points=MAX_POINTS):
    """Reduce a point list preserving its first/last and overall spread."""
    points = list(points or [])
    limit = max(2, int(max_points))
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / float(limit - 1)
    result = []
    last_index = -1
    for position in range(limit):
        index = int(round(position * step))
        if index <= last_index:
            continue
        last_index = index
        result.append(points[index])
    if result[-1] != points[-1]:
        result[-1] = points[-1]
    return result


def normalize_series(series, max_points=MAX_POINTS):
    """Return ``[(name, [(x, y), ...]), ...]`` with finite, safe points.

    Accepts ``None``, a mapping ``{name: points}``, or a list of
    ``(name, points)`` pairs / ``{"name": ..., "points": ...}`` mappings.
    Empty and malformed series are dropped.
    """
    if series is None:
        return []
    if isinstance(series, dict):
        iterable = list(series.items())
    elif isinstance(series, (list, tuple)):
        iterable = series
    else:
        return []
    normalized = []
    for item in iterable:
        if isinstance(item, dict):
            name = item.get("name", "")
            points = item.get("points", item.get("data"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            name, points = item[0], item[1]
        else:
            continue
        if not isinstance(points, (list, tuple)):
            continue
        cleaned = []
        for index, point in enumerate(points):
            if isinstance(point, dict):
                x = _finite(point.get("x"))
                y = _finite(point.get("y"))
            elif isinstance(point, (list, tuple)) and len(point) >= 2:
                x = _finite(point[0])
                y = _finite(point[1])
            else:
                x, y = None, None
            if y is None:
                continue
            if x is None:
                x = float(index)
            cleaned.append((x, y))
        if not cleaned:
            continue
        cleaned.sort(key=lambda point: point[0])
        cleaned = downsample(cleaned, max_points)
        normalized.append((str(name if name is not None else ""), cleaned))
    return normalized


class LineChartWidget(QWidget):
    """Lightweight multi-series line chart with axes, grid and legend."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("lineChart")
        self._title = ""
        self._x_label = ""
        self._y_label = ""
        self._series = []
        self.setMinimumSize(240, 160)
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setSizePolicy(policy)
        self.setAutoFillBackground(False)

    # --------------------------------------------------------------- public

    def sizeHint(self):
        return QSize(640, 320)

    def set_series(self, series):
        self._series = normalize_series(series)
        self.update()

    def series(self):
        return [(name, list(points)) for name, points in self._series]

    def has_data(self):
        return any(points for _, points in self._series)

    def point_count(self):
        return sum(len(points) for _, points in self._series)

    def set_title(self, text):
        self._title = "" if text is None else str(text)
        self.update()

    def title(self):
        return self._title

    def set_x_label(self, text):
        self._x_label = "" if text is None else str(text)
        self.update()

    def set_y_label(self, text):
        self._y_label = "" if text is None else str(text)
        self.update()

    def clear(self):
        self.set_series([])

    # --------------------------------------------------------------- paint

    def _bounds(self):
        xs = []
        ys = []
        for _name, points in self._series:
            for x, y in points:
                xs.append(x)
                ys.append(y)
        if not xs:
            return None
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
        if xmin == xmax:
            xmin -= 1.0
            xmax += 1.0
        if ymin == ymax:
            ymin -= 1.0
            ymax += 1.0
        x_pad = (xmax - xmin) * 0.04
        y_pad = (ymax - ymin) * 0.08
        return xmin - x_pad, xmax + x_pad, ymin - y_pad, ymax + y_pad

    @staticmethod
    def _format_tick(value):
        if value == 0:
            return "0"
        magnitude = abs(value)
        if magnitude >= 10000:
            return "{:.0f}k".format(value / 1000.0)
        if magnitude >= 100:
            return "{:.0f}".format(value)
        if magnitude >= 1:
            return "{:.1f}".format(value).rstrip("0").rstrip(".")
        return "{:.3f}".format(value).rstrip("0").rstrip(".")

    def paintEvent(self, event):  # noqa: N802 - Qt override
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.fillRect(self.rect(), QColor("#ffffff"))
            bounds = self._bounds()
            margin_left = 62 if self._y_label else 54
            margin_right = 16
            margin_top = 42 if self._title else 22
            margin_bottom = 42 if self._x_label else 28
            width = self.width()
            height = self.height()
            plot = QRectF(
                margin_left,
                margin_top,
                max(10.0, width - margin_left - margin_right),
                max(10.0, height - margin_top - margin_bottom),
            )

            painter.setPen(QColor("#334155"))
            title_font = QFont(self.font())
            title_font.setBold(True)
            title_font.setPointSize(max(9, title_font.pointSize() + 1))
            painter.setFont(title_font)
            if self._title:
                title_rect = QRectF(8, 6, width - 16, margin_top - 8)
                painter.drawText(
                    title_rect, Qt.AlignLeft | Qt.AlignVCenter, self._title
                )

            small_font = QFont(self.font())
            if small_font.pointSize() > 8:
                small_font.setPointSize(8)
            painter.setFont(small_font)

            if bounds is None:
                painter.setPen(QColor("#94a3b8"))
                painter.drawText(
                    plot, Qt.AlignCenter, "暂无数据"
                )
                return

            xmin, xmax, ymin, ymax = bounds

            def to_px(x, y):
                px = plot.left() + (x - xmin) / (xmax - xmin) * plot.width()
                py = plot.bottom() - (y - ymin) / (ymax - ymin) * plot.height()
                return QPointF(px, py)

            # Grid and axis tick labels.
            grid_pen = QPen(QColor("#e2e8f0"))
            grid_pen.setWidthF(1.0)
            axis_pen = QPen(QColor("#94a3b8"))
            axis_pen.setWidthF(1.2)
            metrics = QFontMetrics(small_font)
            for step in range(5):
                fraction = step / 4.0
                y = ymin + (ymax - ymin) * fraction
                py = plot.bottom() - fraction * plot.height()
                painter.setPen(grid_pen)
                painter.drawLine(QPointF(plot.left(), py), QPointF(plot.right(), py))
                painter.setPen(QColor("#64748b"))
                label = self._format_tick(y)
                label_width = metrics.horizontalAdvance(label)
                painter.drawText(
                    QRectF(
                        plot.left() - label_width - 8,
                        py - 8,
                        label_width,
                        16,
                    ),
                    Qt.AlignRight | Qt.AlignVCenter,
                    label,
                )

                x = xmin + (xmax - xmin) * fraction
                px = plot.left() + fraction * plot.width()
                painter.setPen(grid_pen)
                painter.drawLine(QPointF(px, plot.top()), QPointF(px, plot.bottom()))
                painter.setPen(QColor("#64748b"))
                label = self._format_tick(x)
                painter.drawText(
                    QRectF(px - 32, plot.bottom() + 4, 64, 16),
                    Qt.AlignHCenter | Qt.AlignTop,
                    label,
                )

            painter.setPen(axis_pen)
            painter.drawLine(plot.topLeft(), plot.bottomLeft())
            painter.drawLine(plot.bottomLeft(), plot.bottomRight())

            if self._x_label:
                painter.setPen(QColor("#475569"))
                painter.drawText(
                    QRectF(
                        plot.left(),
                        height - 20,
                        plot.width(),
                        18,
                    ),
                    Qt.AlignHCenter | Qt.AlignVCenter,
                    self._x_label,
                )
            if self._y_label:
                painter.save()
                painter.translate(14, plot.center().y())
                painter.rotate(-90)
                painter.setPen(QColor("#475569"))
                painter.drawText(
                    QRectF(-plot.height() / 2, -9, plot.height(), 18),
                    Qt.AlignCenter,
                    self._y_label,
                )
                painter.restore()

            # Clip lines to the plot rectangle.
            painter.save()
            painter.setClipRect(plot.adjusted(-1, -1, 1, 1))
            for index, (_name, points) in enumerate(self._series):
                color = QColor(SERIES_COLORS[index % len(SERIES_COLORS)])
                pen = QPen(color)
                pen.setWidthF(2.0)
                painter.setPen(pen)
                if len(points) == 1:
                    x, y = points[0]
                    center = to_px(x, y)
                    painter.setBrush(QBrush(color))
                    painter.drawEllipse(center, 3.5, 3.5)
                    painter.setBrush(Qt.NoBrush)
                    continue
                path = QPainterPath()
                first = to_px(*points[0])
                path.moveTo(first)
                for point in points[1:]:
                    path.lineTo(to_px(*point))
                painter.drawPath(path)
            painter.restore()

            # Legend.
            legend_x = plot.left() + 8
            legend_y = plot.top() + 8
            painter.setFont(small_font)
            legend_metrics = QFontMetrics(small_font)
            for index, (name, _points) in enumerate(self._series):
                color = QColor(SERIES_COLORS[index % len(SERIES_COLORS)])
                label = name or "series {}".format(index + 1)
                painter.setPen(QPen(color, 2.0))
                painter.drawLine(
                    QPointF(legend_x, legend_y + 7),
                    QPointF(legend_x + 16, legend_y + 7),
                )
                painter.setPen(QColor("#334155"))
                painter.drawText(
                    QRectF(legend_x + 21, legend_y - 1, 200, 16),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    legend_metrics.elidedText(
                        label, Qt.ElideRight, max(40, int(plot.width() / 2))
                    ),
                )
                legend_x += 21 + min(
                    200,
                    legend_metrics.horizontalAdvance(label) + 14,
                )
                if legend_x > plot.right() - 80:
                    break
        finally:
            painter.end()
