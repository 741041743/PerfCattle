"""Dependency-free line chart widget painted with QPainter.

Designed for archived report metrics: any number of series, optional title and
axis labels, automatic scaling and downsampling for large captures. No
matplotlib or other plotting dependency is required and ``grab()`` works with
Qt's offscreen platform plugin.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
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
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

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


# ------------------------------------------------------------ optional extras

RISK_COLORS = {
    "critical": "#d63939",
    "warning": "#f59f00",
    "info": "#206bc4",
    "good": "#2fb344",
    "ok": "#2fb344",
}

_RISK_TEXT = {
    "critical": "严重",
    "warning": "警告",
    "info": "提示",
    "good": "正常",
    "ok": "正常",
}


def _format_number(value):
    number = _finite(value)
    if number is None:
        return "--"
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return ("{:.3f}".format(number)).rstrip("0").rstrip(".")


def normalize_reference_lines(lines):
    """Normalise ``[{"value": y, "label": ..., ...}, ...]`` reference lines."""
    if lines is None:
        return []
    if isinstance(lines, dict):
        lines = [lines]
    if not isinstance(lines, (list, tuple)):
        return []
    result = []
    for item in lines:
        if not isinstance(item, dict):
            continue
        label = item.get("label", item.get("name", ""))
        label = "" if label is None else str(label)
        orientation = (
            str(item.get("orientation") or item.get("axis") or "")
            .strip()
            .lower()
        )
        risk = str(item.get("risk") or item.get("severity") or "").strip().lower()
        default_color = "#8a94a6"
        lowered = label.strip().lower()
        if lowered in RISK_COLORS:
            default_color = RISK_COLORS[lowered]
        elif risk in RISK_COLORS:
            default_color = RISK_COLORS[risk]
        color = item.get("color")
        color_text = str(color) if color else ""
        if not color_text or not QColor(color_text).isValid():
            color_text = default_color
        vertical = orientation in ("vertical", "x", "x-axis") or (
            "x" in item and "value" not in item and "y" not in item
        )
        if vertical:
            x = _finite(item.get("x", item.get("value")))
            if x is None:
                continue
            result.append(
                {
                    "orientation": "vertical",
                    "x": x,
                    "value": x,
                    "label": label,
                    "color": color_text,
                    "risk": risk,
                }
            )
        else:
            y = _finite(
                item.get("value") if "value" in item else item.get("y")
            )
            if y is None:
                continue
            result.append(
                {
                    "orientation": "horizontal",
                    "y": y,
                    "value": y,
                    "label": label,
                    "color": color_text,
                    "risk": risk,
                }
            )
    return result


def _annotation_tooltip(item, label, risk, x, y):
    explicit = item.get("tooltip")
    if explicit is None:
        explicit = item.get("text")
    if explicit is not None and str(explicit).strip():
        return str(explicit)
    parts = []
    if label:
        parts.append(i18n.translate_text(label))
    value = _finite(item.get("value"))
    if value is not None:
        text = _format_number(value)
        unit = str(item.get("unit") or "").strip()
        if unit:
            text = "{}{}".format(
                text, unit if unit in ("%", "°C") else " " + unit
            )
        parts.append(text)
    threshold = _finite(item.get("threshold"))
    if threshold is not None:
        parts.append(
            "{} {}".format(i18n.translate_text("阈值"), _format_number(threshold))
        )
    time_value = _finite(item.get("time"))
    if time_value is not None:
        parts.append("t={}s".format(_format_number(time_value)))
    if risk:
        risk_text = _RISK_TEXT.get(risk)
        if risk_text:
            parts.append(i18n.translate_text(risk_text))
    if not parts:
        parts.append("({}, {})".format(_format_number(x), _format_number(y)))
    return " · ".join(parts)


def normalize_annotations(points):
    """Normalise anomaly annotation dicts while keeping the original payload."""
    if points is None:
        return []
    if isinstance(points, dict):
        points = [points]
    if not isinstance(points, (list, tuple)):
        return []
    result = []
    for item in points:
        if not isinstance(item, dict):
            continue
        x = _finite(item.get("x"))
        if x is None:
            x = _finite(item.get("time"))
        if x is None:
            x = _finite(item.get("t"))
        y = _finite(item.get("y"))
        if y is None:
            y = _finite(item.get("value"))
        # A point without finite x/y cannot be placed on the time axis.
        if x is None or y is None:
            continue
        label = item.get("label")
        if label is None or not str(label).strip():
            label = item.get("type") or item.get("name") or ""
        label = str(label)
        risk = (
            str(item.get("risk") or item.get("severity") or "")
            .strip()
            .lower()
        )
        default_color = RISK_COLORS.get(risk, "#d63384")
        color = item.get("color")
        color_text = str(color) if color else ""
        if not color_text or not QColor(color_text).isValid():
            color_text = default_color
        tooltip = _annotation_tooltip(item, label, risk, x, y)
        result.append(
            {
                "x": x,
                "y": y,
                "label": label,
                "risk": risk,
                "color": color_text,
                "tooltip": tooltip,
                "raw": item,
            }
        )
    return result


class LineChartWidget(QWidget):
    """Lightweight multi-series line chart with axes, grid and legend."""

    pointActivated = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("lineChart")
        self._title = ""
        self._x_label = ""
        self._y_label = ""
        self._series = []
        self._reference_lines = []
        self._annotations = []
        self._annotation_pixels = []
        self._series_pixels = []
        self._hover_annotation = -1
        self._geometry_dirty = True
        self.setMinimumSize(240, 160)
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setSizePolicy(policy)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)

    # --------------------------------------------------------------- public

    def sizeHint(self):
        return QSize(640, 320)

    def set_series(self, series):
        self._series = normalize_series(series)
        self._geometry_dirty = True
        self.update()

    def set_reference_lines(self, lines):
        self._reference_lines = normalize_reference_lines(lines)
        self._geometry_dirty = True
        self.update()

    def reference_lines(self):
        return [dict(line) for line in self._reference_lines]

    def set_annotations(self, points):
        self._annotations = normalize_annotations(points)
        self._hover_annotation = -1
        self._geometry_dirty = True
        self.update()

    def annotations(self):
        result = []
        for point in self._annotations:
            merged = dict(point["raw"])
            merged.setdefault("x", point["x"])
            merged.setdefault("y", point["y"])
            merged.setdefault("label", point["label"])
            merged["color"] = point["color"]
            result.append(merged)
        return result

    def series(self):
        return [(name, list(points)) for name, points in self._series]

    def has_data(self):
        return any(points for _, points in self._series)

    def point_count(self):
        return sum(len(points) for _, points in self._series)

    def set_title(self, text):
        self._title = "" if text is None else str(text)
        self._geometry_dirty = True
        self.update()

    def title(self):
        return self._title

    def set_x_label(self, text):
        self._x_label = "" if text is None else str(text)
        self._geometry_dirty = True
        self.update()

    def set_y_label(self, text):
        self._y_label = "" if text is None else str(text)
        self._geometry_dirty = True
        self.update()

    def retranslate(self):
        """Refresh annotation tooltips after a runtime language change."""
        for point in self._annotations:
            point["tooltip"] = _annotation_tooltip(
                point["raw"],
                point["label"],
                point["risk"],
                point["x"],
                point["y"],
            )
        self._hover_annotation = -1
        self._geometry_dirty = True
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
        if self._series:
            for line in self._reference_lines:
                if line["orientation"] == "horizontal":
                    ys.append(line["y"])
                else:
                    xs.append(line["x"])
        for point in self._annotations:
            xs.append(point["x"])
            ys.append(point["y"])
        if not xs and not ys:
            return None
        if not xs:
            xs = [0.0, 1.0]
        if not ys:
            ys = [0.0, 1.0]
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
            self._annotation_pixels = []
            self._series_pixels = []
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
                self._geometry_dirty = False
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

            # Optional reference lines (drawn behind the data series).
            for line in (self._reference_lines if has_series else ()):
                color = QColor(line["color"])
                pen = QPen(color)
                pen.setWidthF(1.2)
                pen.setStyle(Qt.DashLine)
                painter.setPen(pen)
                if line["orientation"] == "horizontal":
                    y = line["y"]
                    py = plot.bottom() - (y - ymin) / (ymax - ymin) * plot.height()
                    if plot.top() - 1.0 <= py <= plot.bottom() + 1.0:
                        painter.drawLine(
                            QPointF(plot.left(), py),
                            QPointF(plot.right(), py),
                        )
                        if line["label"]:
                            text = i18n.translate_text(line["label"])
                            text_width = metrics.horizontalAdvance(text)
                            painter.setFont(small_font)
                            painter.setPen(color)
                            painter.drawText(
                                QRectF(
                                    plot.right() - text_width - 6,
                                    py - 15,
                                    text_width + 4,
                                    14,
                                ),
                                Qt.AlignRight | Qt.AlignBottom,
                                text,
                            )
                else:
                    x = line["x"]
                    px = plot.left() + (x - xmin) / (xmax - xmin) * plot.width()
                    if plot.left() - 1.0 <= px <= plot.right() + 1.0:
                        painter.drawLine(
                            QPointF(px, plot.top()),
                            QPointF(px, plot.bottom()),
                        )
                        if line["label"]:
                            text = i18n.translate_text(line["label"])
                            painter.setFont(small_font)
                            painter.setPen(color)
                            painter.drawText(
                                QRectF(px + 4, plot.top() + 2, 120, 14),
                                Qt.AlignLeft | Qt.AlignTop,
                                text,
                            )

            # Clip series to the plot rectangle.
            painter.save()
            painter.setClipRect(plot.adjusted(-1.5, -1.5, 1.5, 1.5))
            for index, (name, points) in enumerate(self._series):
                color = QColor(SERIES_COLORS[index % len(SERIES_COLORS)])
                if len(points) == 1:
                    x, y = points[0]
                    center = to_px(x, y)
                    self._series_pixels.append((center, name, x, y))
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(color)
                    painter.drawEllipse(center, 4.0, 4.0)
                    continue
                pixel_points = [to_px(x, y) for x, y in points]
                for pixel, (x, y) in zip(pixel_points, points):
                    self._series_pixels.append((pixel, name, x, y))
                path = QPainterPath()
                first = pixel_points[0]
                path.moveTo(first)
                for pixel in pixel_points[1:]:
                    path.lineTo(pixel)
                if len(self._series) == 1:
                    area = QPainterPath(path)
                    last_point = pixel_points[-1]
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

            # Optional anomaly annotations on top of the series.
            for annotation in self._annotations:
                pixel = to_px(annotation["x"], annotation["y"])
                self._annotation_pixels.append(
                    (
                        pixel,
                        annotation["raw"],
                        annotation["tooltip"],
                        annotation,
                    )
                )
                color = QColor(annotation["color"])
                radius = 5.0
                diamond = QPainterPath()
                diamond.moveTo(pixel.x(), pixel.y() - radius)
                diamond.lineTo(pixel.x() + radius, pixel.y())
                diamond.lineTo(pixel.x(), pixel.y() + radius)
                diamond.lineTo(pixel.x() - radius, pixel.y())
                diamond.closeSubpath()
                painter.setPen(QPen(QColor("#ffffff"), 1.6))
                painter.setBrush(color)
                painter.drawPath(diamond)

            if 0 <= self._hover_annotation < len(self._annotation_pixels):
                pixel, _raw, tooltip, _ann = self._annotation_pixels[
                    self._hover_annotation
                ]
                text = QFontMetrics(small_font).elidedText(
                    tooltip, Qt.ElideRight, 220
                )
                metrics_small = QFontMetrics(small_font)
                text_width = metrics_small.horizontalAdvance(text)
                tip_width = min(width - 12.0, text_width + 14.0)
                tip_height = 22.0
                tip_x = pixel.x() + 10.0
                if tip_x + tip_width > width - 6.0:
                    tip_x = max(6.0, pixel.x() - tip_width - 10.0)
                tip_y = pixel.y() - tip_height - 8.0
                if tip_y < 6.0:
                    tip_y = min(height - tip_height - 6.0, pixel.y() + 8.0)
                tip_rect = QRectF(tip_x, tip_y, tip_width, tip_height)
                painter.setPen(QPen(QColor("#d5dce6"), 1.0))
                painter.setBrush(QColor("#ffffff"))
                painter.drawRoundedRect(tip_rect, 4.0, 4.0)
                painter.setFont(small_font)
                painter.setPen(QColor("#182433"))
                painter.drawText(
                    tip_rect.adjusted(7.0, 0.0, -7.0, 0.0),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    text,
                )
            self._geometry_dirty = False
        finally:
            painter.end()

    # ---------------------------------------------------------- interactions

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        self._geometry_dirty = True
        super().resizeEvent(event)

    def _ensure_geometry(self):
        if self._geometry_dirty or (
            self._annotations and not self._annotation_pixels
        ):
            self.grab()

    def _find_annotation_at(self, point):
        best_index = None
        best_distance = 14.0 * 14.0
        for index, (pixel, _raw, _tooltip, _ann) in enumerate(
            self._annotation_pixels
        ):
            dx = pixel.x() - point.x()
            dy = pixel.y() - point.y()
            distance = dx * dx + dy * dy
            if distance <= best_distance:
                best_distance = distance
                best_index = index
        return best_index

    def _find_series_point_at(self, point):
        best = None
        best_distance = 9.0 * 9.0
        for pixel, name, x, y in self._series_pixels:
            dx = pixel.x() - point.x()
            dy = pixel.y() - point.y()
            distance = dx * dx + dy * dy
            if distance <= best_distance:
                best_distance = distance
                best = (name, x, y)
        return best

    @staticmethod
    def _event_position(event):
        if hasattr(event, "position"):
            return event.position()
        return QPointF(event.pos())

    def mousePressEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            pos = self._event_position(event)
            self._ensure_geometry()
            annotation_index = self._find_annotation_at(pos)
            if annotation_index is not None:
                raw = self._annotation_pixels[annotation_index][1]
                self.pointActivated.emit(raw)
                event.accept()
                return
            series_point = self._find_series_point_at(pos)
            if series_point is not None:
                name, x, y = series_point
                self.pointActivated.emit(
                    {"series": name, "x": x, "y": y}
                )
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802 - Qt override
        pos = self._event_position(event)
        self._ensure_geometry()
        index = self._find_annotation_at(pos)
        hover_index = -1 if index is None else index
        if hover_index != self._hover_annotation:
            self._hover_annotation = hover_index
            if index is not None:
                tooltip = self._annotation_pixels[index][2]
                self.setToolTip(tooltip)
                self.setCursor(Qt.PointingHandCursor)
                global_pos = (
                    event.globalPosition().toPoint()
                    if hasattr(event, "globalPosition")
                    else event.globalPos()
                )
                QToolTip.showText(global_pos, tooltip, self)
            else:
                self.setToolTip("")
                self.unsetCursor()
                QToolTip.hideText()
            self.update()
        elif index is None:
            series_point = self._find_series_point_at(pos)
            if series_point is not None:
                self.setCursor(Qt.PointingHandCursor)
            else:
                self.unsetCursor()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):  # noqa: N802 - Qt override
        if self._hover_annotation != -1:
            self._hover_annotation = -1
            self.update()
        self.setToolTip("")
        self.unsetCursor()
        QToolTip.hideText()
        super().leaveEvent(event)
