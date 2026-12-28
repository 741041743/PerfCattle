"""Dependency-free donut/pie chart widget painted with QPainter.

Data items use ``label``/``value`` (optional ``color``/``status``).  Invalid,
non-finite and negative values are dropped, small categories are grouped into
``其他`` (TopN + Other) and the widget tolerates an empty or zero total without
raising.  Clicking a sector emits ``categorySelected(label)``.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from perfcattle.desktop import i18n

from .charts import SERIES_COLORS

OTHER_LABEL = "其他"
OTHER_COLOR = "#8a94a6"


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
        return "--"
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return ("{:.2f}".format(number)).rstrip("0").rstrip(".")


def normalize_pie_items(items, top_n=3):
    """Clean ``label/value`` entries, sort by value and apply TopN + Other."""
    if isinstance(items, dict):
        iterable = [
            {"label": key, "value": value} for key, value in items.items()
        ]
    elif isinstance(items, (list, tuple)):
        iterable = list(items)
    else:
        return []

    cleaned = []
    for raw in iterable:
        if not isinstance(raw, dict):
            continue
        value = _finite(raw.get("value"))
        if value is None or value < 0:
            continue
        label = raw.get("label")
        if label is None or not str(label).strip():
            label = raw.get("key") or raw.get("name") or ""
        label = str(label).strip() or i18n.translate_text("未命名")
        color = raw.get("color")
        status = raw.get("status")
        cleaned.append(
            {
                "label": label,
                "value": value,
                "color": str(color) if color else None,
                "status": str(status) if status is not None else "ok",
            }
        )

    if not cleaned:
        return []

    # Stable descending sort keeps input order for equal values.
    cleaned.sort(key=lambda item: item["value"], reverse=True)

    try:
        limit = int(top_n)
    except (TypeError, ValueError):
        limit = 3
    result = cleaned
    if 0 < limit < len(cleaned):
        kept = cleaned[:limit]
        rest = cleaned[limit:]
        other_value = sum(item["value"] for item in rest)
        statuses = {item["status"] for item in rest}
        other_status = statuses.pop() if len(statuses) == 1 else "other"
        other_label = i18n.translate_text(OTHER_LABEL)
        result = kept + [
            {
                "label": other_label,
                "value": other_value,
                "color": OTHER_COLOR,
                "status": other_status,
            }
        ]

    total = sum(item["value"] for item in result)
    if total > 0:
        accumulated = 0.0
        last_index = len(result) - 1
        for index, item in enumerate(result):
            if index == last_index:
                percent = max(0.0, 100.0 - accumulated)
            else:
                percent = item["value"] / total * 100.0
                accumulated += percent
            item["percent"] = percent
    else:
        for item in result:
            item["percent"] = 0.0

    for index, item in enumerate(result):
        color = item.get("color")
        if not color or not QColor(color).isValid():
            if item["label"] in (OTHER_LABEL, i18n.translate_text(OTHER_LABEL)):
                color = OTHER_COLOR
            else:
                color = SERIES_COLORS[index % len(SERIES_COLORS)]
        item["color"] = color
    return result


class PieChartWidget(QWidget):
    """QPainter donut chart with a centre total and clickable sectors."""

    categorySelected = Signal(str)

    def __init__(self, parent=None, top_n=3):
        super().__init__(parent)
        self.setObjectName("pieChart")
        self._raw_items = []
        self._items = []
        self._title = ""
        self._top_n = 3
        try:
            self._top_n = int(top_n)
        except (TypeError, ValueError):
            self._top_n = 3
        self._hover_label = ""
        self.setMinimumSize(240, 200)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)

    # --------------------------------------------------------------- public

    def sizeHint(self):
        return QSize(360, 240)

    def set_data(self, items):
        if isinstance(items, dict):
            raw = [
                {"label": key, "value": value} for key, value in items.items()
            ]
        elif isinstance(items, (list, tuple)):
            raw = list(items)
        else:
            raw = []
        self._raw_items = raw
        self._hover_label = ""
        self._rebuild()

    def _rebuild(self):
        self._items = normalize_pie_items(self._raw_items, self._top_n)
        self.update()

    def data(self):
        return [dict(item) for item in self._items]

    def set_title(self, text):
        self._title = "" if text is None else str(text)
        self.update()

    def title(self):
        return self._title

    def set_top_n(self, value):
        try:
            self._top_n = int(value)
        except (TypeError, ValueError):
            self._top_n = 3
        self._rebuild()

    def clear(self):
        self.set_data([])

    def retranslate(self):
        """Re-render labels/empty text after a runtime language change."""
        self._rebuild()

    # --------------------------------------------------------------- layout

    def _content_rect(self):
        width = float(max(1, self.width()))
        height = float(max(1, self.height()))
        top = 34.0 if self._title else 10.0
        return QRectF(
            10.0,
            top,
            max(20.0, width - 20.0),
            max(20.0, height - top - 10.0),
        )

    def _show_legend(self):
        return self.width() >= 340 and bool(self._items)

    def _donut_geometry(self):
        """Return ``(center, outer_radius, inner_radius)`` for painting/hits."""
        content = self._content_rect()
        if self._show_legend():
            area = QRectF(
                content.left(),
                content.top(),
                content.width() * 0.56,
                content.height(),
            )
        else:
            area = content
        radius = max(
            8.0, min(area.width(), area.height()) / 2.0 - 8.0
        )
        return area.center(), radius, radius * 0.60

    def _item_at(self, pos):
        if not self._items:
            return None
        total = sum(item["value"] for item in self._items)
        if total <= 0:
            return None
        center, outer, inner = self._donut_geometry()
        dx = float(pos.x()) - center.x()
        dy = float(pos.y()) - center.y()
        distance = math.hypot(dx, dy)
        if distance <= 1e-6:
            return None
        if distance > outer + 6.0 or distance < inner - 6.0:
            return None
        angle = (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0
        start = 0.0
        for item in self._items:
            span = 360.0 * item["value"] / total
            end = start + span
            if start <= angle < end:
                return item
            start = end
        return self._items[-1]

    # --------------------------------------------------------------- paint

    def paintEvent(self, event):  # noqa: N802 - Qt override
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            width = float(max(1, self.width()))
            height = float(max(1, self.height()))
            painter.setPen(QPen(QColor("#e5e9f0"), 1.0))
            painter.setBrush(QColor("#ffffff"))
            painter.drawRoundedRect(
                QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10
            )

            content = self._content_rect()
            if self._title:
                title_font = QFont(self.font())
                title_font.setBold(True)
                title_font.setPointSize(max(10, title_font.pointSize() + 1))
                painter.setFont(title_font)
                painter.setPen(QColor("#182433"))
                title_rect = QRectF(18, 10, max(20.0, width - 36), 22)
                painter.drawText(
                    title_rect,
                    Qt.AlignLeft | Qt.AlignVCenter,
                    QFontMetrics(title_font).elidedText(
                        i18n.translate_text(self._title),
                        Qt.ElideRight,
                        int(title_rect.width()),
                    ),
                )

            total = sum(item["value"] for item in self._items)
            if not self._items or total <= 0:
                painter.setPen(QColor("#8a94a6"))
                painter.setFont(self.font())
                painter.drawText(
                    content,
                    Qt.AlignCenter,
                    i18n.translate_text("未采集"),
                )
                return

            center, outer, inner = self._donut_geometry()
            rect = QRectF(
                center.x() - outer,
                center.y() - outer,
                outer * 2.0,
                outer * 2.0,
            )
            start_angle = 90.0
            start_cw = 0.0
            last_index = len(self._items) - 1
            for index, item in enumerate(self._items):
                if index == last_index:
                    span_cw = max(0.0, 360.0 - start_cw)
                else:
                    span_cw = 360.0 * item["value"] / total
                if span_cw <= 0:
                    continue
                painter.setPen(QPen(QColor("#ffffff"), 1.2))
                painter.setBrush(QColor(item["color"]))
                painter.drawPie(
                    rect,
                    int(round(start_angle * 16.0)),
                    int(round(-span_cw * 16.0)),
                )
                start_angle -= span_cw
                start_cw += span_cw

            # Inner cut-out turns the wedges into a donut ring.
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#ffffff"))
            painter.drawEllipse(center, inner, inner)

            # Centre total text.
            center_font = QFont(self.font())
            center_font.setBold(True)
            center_font.setPointSize(max(11, center_font.pointSize() + 3))
            painter.setFont(center_font)
            painter.setPen(QColor("#182433"))
            value_rect = QRectF(
                center.x() - inner,
                center.y() - inner * 0.55,
                inner * 2.0,
                inner * 0.70,
            )
            painter.drawText(
                value_rect,
                Qt.AlignCenter,
                _format_number(total),
            )
            small_font = QFont(self.font())
            if small_font.pointSize() > 8:
                small_font.setPointSize(8)
            painter.setFont(small_font)
            painter.setPen(QColor("#8a94a6"))
            label_rect = QRectF(
                center.x() - inner,
                center.y() + inner * 0.10,
                inner * 2.0,
                inner * 0.45,
            )
            painter.drawText(
                label_rect,
                Qt.AlignHCenter | Qt.AlignTop,
                i18n.translate_text("合计"),
            )

            if self._show_legend():
                legend_x = content.left() + content.width() * 0.60
                legend_y = content.top() + 8.0
                metrics = QFontMetrics(small_font)
                max_width = max(30, int(content.right() - legend_x))
                for item in self._items:
                    color = QColor(item["color"])
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(color)
                    painter.drawEllipse(
                        QPointF(legend_x + 4.0, legend_y + 7.0), 4.0, 4.0
                    )
                    painter.setPen(QColor("#475467"))
                    text = "{} {:.1f}%".format(
                        i18n.translate_text(item["label"]),
                        item["percent"],
                    )
                    painter.drawText(
                        QRectF(legend_x + 14.0, legend_y, max_width - 14, 16),
                        Qt.AlignLeft | Qt.AlignVCenter,
                        metrics.elidedText(text, Qt.ElideRight, max(20, max_width - 14)),
                    )
                    legend_y += 19.0
                    if legend_y > content.bottom() - 12:
                        break
        finally:
            painter.end()

    # -------------------------------------------------------------- events

    @staticmethod
    def _event_pos(event):
        if hasattr(event, "position"):
            return event.position()
        return QPointF(event.pos())

    def mousePressEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            item = self._item_at(self._event_pos(event))
            if item is not None:
                self.categorySelected.emit(str(item["label"]))
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802 - Qt override
        item = self._item_at(self._event_pos(event))
        if item is not None:
            self._hover_label = item["label"]
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip(
                "{}: {} ({:.1f}%)".format(
                    i18n.translate_text(item["label"]),
                    _format_number(item["value"]),
                    item["percent"],
                )
            )
        else:
            if self._hover_label:
                self._hover_label = ""
            self.unsetCursor()
            self.setToolTip("")
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):  # noqa: N802 - Qt override
        self._hover_label = ""
        self.unsetCursor()
        self.setToolTip("")
        super().leaveEvent(event)
