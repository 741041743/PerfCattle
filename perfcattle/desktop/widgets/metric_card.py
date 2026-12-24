"""Single live metric card."""
from __future__ import annotations

from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout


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
    """Readable card showing a metric title, primary value and subtitle."""

    def __init__(self, title="", parent=None):
        super().__init__(parent)
        self.setObjectName("metricCard")
        self.setFrameShape(QFrame.StyledPanel)
        self.setMinimumSize(160, 88)
        self.setStyleSheet(
            """
            QFrame#metricCard {
                background: #ffffff;
                border: 1px solid #d0d7de;
                border-radius: 8px;
            }
            QLabel#metricTitle {
                color: #57606a;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#metricValue {
                color: #1f2328;
                font-size: 22px;
                font-weight: 700;
            }
            QLabel#metricSubtitle {
                color: #6e7781;
                font-size: 11px;
            }
            """
        )
        self._title = str(title or "")
        self._value = "--"
        self.raw_value = None
        self.unit = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(2)

        self.title_label = QLabel(self._title, self)
        self.title_label.setObjectName("metricTitle")
        self.value_label = QLabel("--", self)
        self.value_label.setObjectName("metricValue")
        self.subtitle_label = QLabel("", self)
        self.subtitle_label.setObjectName("metricSubtitle")
        self.subtitle_label.setVisible(False)

        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)
        layout.addWidget(self.subtitle_label)
        layout.addStretch(1)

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
        if subtitle is not None:
            subtitle_text = str(subtitle)
            self.subtitle_label.setText(subtitle_text)
            self.subtitle_label.setVisible(bool(subtitle_text))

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
