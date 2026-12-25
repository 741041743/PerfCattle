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
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from perfcattle.desktop import i18n

#: Distinguishable series colours matched to the PerfCattle accent palette.
SERIES_COLORS = (
    "#206bc4",
    "#d63384",
    "#2fb344",
    "#f59f00",
    "#6f42c1",
    "#0ca678",
    "#4299e1",
    "#f76707",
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
            width = self.width()
            height = self.height()

            # White rounded card with a subtle border (matches theme cards).
            painter.setPen(QPen(QColor("#e5e9f0"), 1.0))
            painter.setBrush(QColor("#ffffff"))
            painter.drawRoundedRect(
                QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10
            )

            bounds = self._bounds()
            has_series = bool(self._series)
            title_font = QFont(self.font())
            title_font.setBold(True)
            title_font.setPointSize(max(10, title_font.pointSize() + 1))
            small_font = QFont(self.font())
            if small_font.pointSize() > 8:
                small_font.setPointSize(8)

            # Title (top-left).
            if self._title:
                painter.setFont(title_font)
                painter.setPen(QColor("#182433"))
                title_rect = QRectF(18, 10, max(20.0, width - 36), 24)
                painter.drawText(
                    title_rect,
                    Qt.AlignLeft | Qt.AlignVCenter,
                    QFontMetrics(title_font).elidedText(
                        i18n.translate_text(self._title),
                        Qt.ElideRight,
                        int(title_rect.width()),
                    ),
                )

            # Legend row (below title, left aligned with colour dots).
            legend_bottom = 26 if self._title else 6
            if has_series:
                painter.setFont(small_font)
                legend_metrics = QFontMetrics(small_font)
                legend_x = 18.0
                legend_y = legend_bottom + 8.0
                for index, (name, _points) in enumerate(self._series):
                    color = QColor(SERIES_COLORS[index % len(SERIES_COLORS)])
                    label = i18n.translate_text(
                        name or "series {}".format(index + 1)
                    )
                    available = width - legend_x - 18
                    if available < 50:
                        break
                    text = legend_metrics.elidedText(
                        label, Qt.ElideRight, max(40, int(available - 20))
                    )
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(color)
                    painter.drawEllipse(QPointF(legend_x + 4, legend_y + 8), 4.0, 4.0)
                    painter.setPen(QColor("#475467"))
                    painter.drawText(
                        QRectF(legend_x + 13, legend_y, 400, 16),
                        Qt.AlignLeft | Qt.AlignVCenter,
                        text,
                    )
                    legend_x += 13 + legend_metrics.horizontalAdvance(text) + 16
                legend_bottom += 18

            margin_left = 76 if self._y_label else 52
            margin_right = 22
            margin_top = (legend_bottom + 14) if (has_series or self._title) else 20
            margin_bottom = 44 if self._x_label else 30
            plot = QRectF(
                margin_left,
                margin_top,
                max(10.0, width - margin_left - margin_right),
                max(10.0, height - margin_top - margin_bottom),
            )

            painter.setFont(small_font)
            if bounds is None:
                painter.setPen(QColor("#8a94a6"))
                painter.setFont(self.font())
                painter.drawText(
                    plot,
                    Qt.AlignCenter,
                    i18n.translate_text("暂无数据"),
                )
                return

            xmin, xmax, ymin, ymax = bounds

            def to_px(x, y):
                px = plot.left() + (x - xmin) / (xmax - xmin) * plot.width()
                py = plot.bottom() - (y - ymin) / (ymax - ymin) * plot.height()
                return QPointF(px, py)

            # Horizontal grid + y tick labels; light vertical grid + x ticks.
            grid_pen = QPen(QColor("#edf1f6"))
            grid_pen.setWidthF(1.0)
            vertical_pen = QPen(QColor("#f3f5f9"))
            vertical_pen.setWidthF(1.0)
            metrics = QFontMetrics(small_font)
            for step in range(5):
                fraction = step / 4.0
                y = ymin + (ymax - ymin) * fraction
                py = plot.bottom() - fraction * plot.height()
                painter.setPen(grid_pen)
                painter.drawLine(QPointF(plot.left(), py), QPointF(plot.right(), py))
                painter.setPen(QColor("#8a94a6"))
                label = self._format_tick(y)
                label_width = metrics.horizontalAdvance(label)
                painter.drawText(
                    QRectF(
                        plot.left() - label_width - 10,
                        py - 8,
                        label_width,
                        16,
                    ),
                    Qt.AlignRight | Qt.AlignVCenter,
                    label,
                )

                x = xmin + (xmax - xmin) * fraction
                px = plot.left() + fraction * plot.width()
                if 0 < step < 4:
                    painter.setPen(vertical_pen)
                    painter.drawLine(
                        QPointF(px, plot.top()), QPointF(px, plot.bottom())
                    )
                painter.setPen(QColor("#8a94a6"))
                label = self._format_tick(x)
                painter.drawText(
                    QRectF(px - 32, plot.bottom() + 6, 64, 16),
                    Qt.AlignHCenter | Qt.AlignTop,
                    label,
                )

            axis_pen = QPen(QColor("#d5dce6"))
            axis_pen.setWidthF(1.0)
            painter.setPen(axis_pen)
            painter.drawLine(plot.topLeft(), plot.bottomLeft())
            painter.drawLine(plot.bottomLeft(), plot.bottomRight())

            if self._x_label:
                painter.setPen(QColor("#667382"))
                painter.drawText(
                    QRectF(plot.left(), height - 22, plot.width(), 18),
                    Qt.AlignHCenter | Qt.AlignVCenter,
                    i18n.translate_text(self._x_label),
                )
            if self._y_label:
                painter.save()
                painter.translate(20, plot.center().y())
                painter.rotate(-90)
                painter.setPen(QColor("#667382"))
                painter.drawText(
                    QRectF(-plot.height() / 2, -9, plot.height(), 18),
                    Qt.AlignCenter,
                    i18n.translate_text(self._y_label),
                )
                painter.restore()

            # Clip series to the plot rectangle.
            painter.save()
            painter.setClipRect(plot.adjusted(-1.5, -1.5, 1.5, 1.5))
            for index, (_name, points) in enumerate(self._series):
                color = QColor(SERIES_COLORS[index % len(SERIES_COLORS)])
                if len(points) == 1:
                    x, y = points[0]
                    center = to_px(x, y)
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(color)
                    painter.drawEllipse(center, 4.0, 4.0)
                    continue
                path = QPainterPath()
                first = to_px(*points[0])
                path.moveTo(first)
                for point in points[1:]:
                    path.lineTo(to_px(*point))
                if len(self._series) == 1:
                    area = QPainterPath(path)
                    last_point = to_px(*points[-1])
                    area.lineTo(QPointF(last_point.x(), plot.bottom()))
                    area.lineTo(QPointF(first.x(), plot.bottom()))
                    area.closeSubpath()
                    gradient = QLinearGradient(0, plot.top(), 0, plot.bottom())
                    top_color = QColor(color)
                    top_color.setAlpha(46)
                    bottom_color = QColor(color)
                    bottom_color.setAlpha(4)
                    gradient.setColorAt(0.0, top_color)
                    gradient.setColorAt(1.0, bottom_color)
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QBrush(gradient))
                    painter.drawPath(area)
                pen = QPen(color)
                pen.setWidthF(2.1)
                pen.setJoinStyle(Qt.RoundJoin)
                pen.setCapStyle(Qt.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                painter.drawPath(path)
            painter.restore()
        finally:
            painter.end()
