"""Single live metric card (Tabler-style avatar + value)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop.theme import COLORS


class Sparkline(QWidget):
    """Tiny trend line embedded in a metric card (last 60 samples)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("metricSparkline")
        self.setFixedHeight(18)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._values = []
        self._color = QColor(COLORS["primary"])
        self.setVisible(False)

    @property
    def values(self):
        return list(self._values)

    def set_color(self, color):
        self._color = QColor(color)
        self.update()

    def set_values(self, values):
        cleaned = []
        for value in values or []:
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if number == number and number not in (float("inf"), float("-inf")):
                cleaned.append(number)
        self._values = cleaned[-60:]
        self.setVisible(len(self._values) >= 2)
        self.update()

    def paintEvent(self, event):  # noqa: N802 - Qt override
        if len(self._values) < 2:
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            width = max(1.0, float(self.width()))
            height = max(1.0, float(self.height()))
            top = 1.0
            bottom = height - 1.0
            values = self._values
            low = min(values)
            high = max(values)
            span = high - low
            if span <= 0:
                span = 1.0
                low = high - 0.5
            step = width / float(len(values) - 1)

            def point(index, value):
                x = index * step
                y = bottom - (value - low) / span * (bottom - top)
                return QPointF(x, y)

            points = [point(index, value) for index, value in enumerate(values)]
            area = QPainterPath()
            area.moveTo(points[0].x(), bottom)
            for item in points:
                area.lineTo(item)
            area.lineTo(points[-1].x(), bottom)
            area.closeSubpath()
            fill = QColor(self._color)
            fill.setAlpha(30)
            painter.setPen(Qt.NoPen)
            painter.setBrush(fill)
            painter.drawPath(area)

            line = QPainterPath()
            line.moveTo(points[0])
            for item in points[1:]:
                line.lineTo(item)
            pen = QPen(self._color)
            pen.setWidthF(1.6)
            pen.setJoinStyle(Qt.RoundJoin)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(line)
        finally:
            painter.end()


def _format_scalar(value):
    if value is None:
        return "--"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        number = float(value)
        if number != number:  # NaN
            return "--"
        if number in (float("inf"), float("-inf")):
            return "--"
        if abs(number - round(number)) < 1e-9:
            return str(int(round(number)))
        return ("{:.2f}".format(number)).rstrip("0").rstrip(".")
    text = str(value).strip()
    return text or "--"


class MetricCard(QFrame):
    """Readable card showing a metric badge, title, value and subtitle."""

    def __init__(self, title="", parent=None):
        super().__init__(parent)
        self.setObjectName("metricCard")
        self.setFrameShape(QFrame.NoFrame)
        self.setMinimumSize(190, 92)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._title = str(title or "")
        self._value = "--"
        self._badge_explicit = False
        self._warning = False
        self.raw_value = None
        self.unit = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(12)

        self.badge_label = QLabel(self)
        self.badge_label.setObjectName("metricBadge")
        self.badge_label.setFixedSize(42, 42)
        self.badge_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.badge_label, 0, Qt.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)
        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("metricTitle")
        self.title_label.setStyleSheet(
            "color: {}; font-size: 12px; font-weight: bold;".format(
                COLORS["muted"]
            )
        )
        self.value_label = QLabel("--", self)
        self.value_label.setObjectName("metricValue")
        self.value_label.setStyleSheet(
            "color: {}; font-size: 22px; font-weight: bold;".format(
                COLORS["text"]
            )
        )
        self.subtitle_label = QLabel("", self)
        self.subtitle_label.setObjectName("metricSubtitle")
        self.subtitle_label.setStyleSheet(
            "color: {}; font-size: 11px;".format(COLORS["subtle"])
        )
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setVisible(False)
        text_col.addWidget(self.title_label)
        text_col.addWidget(self.value_label)
        text_col.addWidget(self.subtitle_label)
        self.sparkline = Sparkline(self)
        text_col.addWidget(self.sparkline)
        layout.addLayout(text_col, 1)

        self.set_badge(self._default_glyph(), COLORS["primary"])

    def _default_glyph(self):
        compact = "".join(ch for ch in self._title.strip() if ch.isalnum()).upper()
        return (compact[:3] or "—")

    def set_badge(self, glyph, color):
        """Set the coloured avatar square (short label + accent colour)."""
        self._badge_explicit = True
        text = str(glyph or self._default_glyph())[:5]
        self.badge_label.setText(text)
        self.badge_label.setStyleSheet(
            "background: {color}; color: #ffffff; border-radius: 10px; "
            "font-size: 11px; font-weight: bold;".format(color=color)
        )
        if hasattr(self, "sparkline"):
            self.sparkline.set_color(color)

    def set_history(self, values):
        """Update the trend sparkline with recent numeric samples."""
        self.sparkline.set_values(values)

    def clear_history(self):
        self.sparkline.set_values([])

    @property
    def title(self):
        return self._title

    @property
    def value(self):
        """Formatted value text including unit (``"--"`` when unset)."""
        return self._value

    def set_title(self, title):
        self._title = str(title or "")
        self.title_label.setText(self._title)
        if not self._badge_explicit:
            self.badge_label.setText(self._default_glyph())

    def set_value(self, value, unit=None, subtitle=None):
        """Update the displayed value.

        ``value`` may be numeric, text or ``None``. ``unit`` is appended when a
        value is shown. When ``subtitle`` is provided (including ``""``) the
        subtitle line is replaced; ``None`` leaves it unchanged.
        """
        self.raw_value = value
        self.unit = unit
        text = _format_scalar(value)
        if text != "--" and unit:
            text = "{} {}".format(text, unit)
        self._value = text
        self.value_label.setText(text)
        if self._warning:
            self.set_warning(False)
        if subtitle is not None:
            subtitle_text = str(subtitle)
            self.subtitle_label.setText(subtitle_text)
            self.subtitle_label.setToolTip(subtitle_text)
            self.subtitle_label.setVisible(bool(subtitle_text))

    @property
    def warning(self):
        return self._warning

    def set_warning(self, active, text=""):
        """Highlight the value when a configured warning threshold is hit."""
        self._warning = bool(active)
        color = COLORS["danger"] if self._warning else COLORS["text"]
        self.value_label.setStyleSheet(
            "color: {}; font-size: 22px; font-weight: bold;".format(color)
        )
        tip = str(text or "") if self._warning else ""
        self.setToolTip(tip)
        self.value_label.setToolTip(tip)

    def set_metric(self, payload):
        """Update from a small dict payload (``value``/``unit``/``subtitle``)."""
        if isinstance(payload, dict):
            if payload.get("title"):
                self.set_title(payload.get("title"))
            value = payload.get("value")
            if value is None and "values" in payload:
                value = payload.get("values")
            unit = payload.get("unit")
            subtitle = payload.get("subtitle")
            if subtitle is None and "status" in payload:
                subtitle = payload.get("status")
            self.set_value(value, unit, subtitle=subtitle)
        else:
            self.set_value(payload)
