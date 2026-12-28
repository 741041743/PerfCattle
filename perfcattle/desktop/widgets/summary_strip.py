"""Compact KPI strip shown at the top of the report detail page."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop import i18n
from perfcattle.desktop.model_utils import field
from perfcattle.desktop.series_data import (
    extract_metric,
    format_number,
    series_stats,
)
from perfcattle.desktop.theme import COLORS


def _first_stats(logs, key):
    for label, points in extract_metric(logs, key):
        if not points:
            continue
        stats = series_stats(points)
        if stats.get("count"):
            return label, stats
    return None, None


def _jank_total(logs):
    total = 0.0
    for _label, points in extract_metric(logs, "jank"):
        for _x, y in points:
            try:
                total += float(y)
            except (TypeError, ValueError):
                continue
    return total


def _unity_summary(logs):
    series = extract_metric(logs, "unity_stats")
    if not series:
        return None
    preferred = None
    for name, points in series:
        if not points:
            continue
        if name == "cpu_frame_ms":
            preferred = (name, points)
            break
        if preferred is None:
            preferred = (name, points)
    if preferred is None:
        return None
    name, points = preferred
    stats = series_stats(points)
    if not stats.get("count"):
        return None
    label = "Unity 帧耗时" if name == "cpu_frame_ms" else "Unity 统计"
    unit = " ms" if name.endswith("_ms") else ""
    value = "{}{}".format(format_number(stats.get("avg")), unit)
    subtitle = "峰值 {}{} · 点数 {}".format(
        format_number(stats.get("max")), unit, stats.get("count")
    )
    return ("UNITY", COLORS["azure"], label, value, subtitle)


class SummaryStrip(QWidget):
    """Five-to-six compact KPI tiles derived from an archived report's logs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("reportSummaryStrip")
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(10)
        self.entries = []
        self._widgets = []
        self._report = None
        self._presentation = None

    def clear(self):
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.entries = []
        self._widgets = []

    @staticmethod
    def _entries_for(logs):
        entries = []
        _label, cpu = _first_stats(logs, "cpu_app")
        if cpu:
            entries.append(
                (
                    "CPU",
                    COLORS["primary"],
                    "CPU 应用",
                    "{} %".format(format_number(cpu.get("avg"))),
                    "峰值 {}% · 最新 {}%".format(
                        format_number(cpu.get("max")),
                        format_number(cpu.get("latest")),
                    ),
                )
            )
        _label, memory = _first_stats(logs, "mem_total")
        if memory:
            entries.append(
                (
                    "MEM",
                    COLORS["success"],
                    "内存",
                    "{} MB".format(format_number(memory.get("latest"))),
                    "峰值 {} MB · 平均 {} MB".format(
                        format_number(memory.get("max")),
                        format_number(memory.get("avg")),
                    ),
                )
            )
        _label, fps = _first_stats(logs, "fps")
        if fps:
            jank = _jank_total(logs)
            subtitle = "平均 {} · 最低 {}".format(
                format_number(fps.get("avg")),
                format_number(fps.get("min")),
            )
            if jank:
                subtitle += " · Jank {}".format(format_number(jank))
            entries.append(
                (
                    "FPS",
                    COLORS["pink"],
                    "FPS",
                    format_number(fps.get("latest")),
                    subtitle,
                )
            )
        _label, gpu = _first_stats(logs, "gpu")
        if gpu:
            entries.append(
                (
                    "GPU",
                    COLORS["purple"],
                    "GPU",
                    "{} %".format(format_number(gpu.get("latest"))),
                    "峰值 {}% · 平均 {}%".format(
                        format_number(gpu.get("max")),
                        format_number(gpu.get("avg")),
                    ),
                )
            )
        unity = _unity_summary(logs)
        if unity:
            entries.append(unity)
        return entries

    @staticmethod
    def _tile(entry, parent=None):
        glyph, color, title, value, subtitle = entry
        tile = QFrame(parent)
        tile.setObjectName("summaryTile")
        tile.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QHBoxLayout(tile)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)

        badge = QLabel(glyph, tile)
        badge.setFixedSize(32, 32)
        badge.setAlignment(Qt.AlignCenter)
        badge.setStyleSheet(
            "background: {color}; color: #ffffff; border-radius: 8px; "
            "font-size: 10px; font-weight: bold;".format(color=color)
        )
        layout.addWidget(badge, 0, Qt.AlignVCenter)

        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(0)
        title_label = QLabel(title, tile)
        title_label.setObjectName("summaryTileTitle")
        value_label = QLabel(value, tile)
        value_label.setObjectName("summaryTileValue")
        value_label.setStyleSheet(
            "color: {}; font-size: 17px; font-weight: bold;".format(
                COLORS["text"]
            )
        )
        sub_label = QLabel(subtitle, tile)
        sub_label.setObjectName("summaryTileSubtitle")
        sub_label.setStyleSheet(
            "color: {}; font-size: 10px;".format(COLORS["subtle"])
        )
        sub_label.setToolTip(subtitle)
        text.addWidget(title_label)
        text.addWidget(value_label)
        text.addWidget(sub_label)
        layout.addLayout(text, 1)
        return tile

    _KPI_GLYPHS = {
        "fps": ("FPS", COLORS["pink"]),
        "jank": ("JANK", COLORS["danger"]),
        "cpu": ("CPU", COLORS["primary"]),
        "gpu": ("GPU", COLORS["purple"]),
        "render": ("RND", COLORS["teal"]),
        "mem": ("MEM", COLORS["success"]),
        "thermal": ("TMP", COLORS["orange"]),
        "duration": ("TIME", COLORS["slate"]),
        "sample": ("CNT", COLORS["azure"]),
        "coverage": ("COV", COLORS["cyan"]),
        "pss": ("PSS", COLORS["primary"]),
        "unity": ("UNITY", COLORS["azure"]),
        "capture": ("CAP", COLORS["indigo"]),
    }

    @classmethod
    def _entries_from_presentation(cls, presentation):
        if presentation is None:
            return []
        data = presentation
        if not isinstance(data, dict):
            try:
                from dataclasses import asdict, is_dataclass

                if is_dataclass(data) and not isinstance(data, type):
                    data = asdict(data)
            except Exception:
                data = {}
        if not isinstance(data, dict):
            return []
        kpis = data.get("kpis")
        if not isinstance(kpis, (list, tuple)):
            return []
        entries = []
        for item in kpis:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "")
            value = item.get("value")
            unit = str(item.get("unit") or "")
            if item.get("status") == "not_collected" or value is None:
                value_text = i18n.translate_text("未采集")
            elif key == "coverage":
                try:
                    value_text = "{}%".format(
                        int(round(float(value) * 100))
                    )
                except (TypeError, ValueError):
                    value_text = i18n.translate_text("未采集")
            else:
                number = format_number(value)
                if unit == "ratio":
                    try:
                        value_text = "{}%".format(
                            int(round(float(value) * 100))
                        )
                    except (TypeError, ValueError):
                        value_text = number
                elif unit:
                    value_text = number + (" " + unit if unit not in ("%", "°C") else unit)
                else:
                    value_text = number
            glyph, color = "KPI", COLORS["primary"]
            for token, spec in cls._KPI_GLYPHS.items():
                if key.startswith(token):
                    glyph, color = spec
                    break
            label = str(item.get("label") or key)
            detail = item.get("detail")
            subtitle = ""
            if isinstance(detail, dict):
                parts = []
                for detail_key in ("source", "p50", "p95"):
                    if detail.get(detail_key) is not None:
                        parts.append("{}={}".format(detail_key, detail[detail_key]))
                subtitle = " · ".join(parts)
            if not subtitle:
                subtitle = str(unit or "")
            entries.append((glyph, color, label, value_text, subtitle))
            if len(entries) >= 6:
                break
        return entries

    def set_report(self, report, presentation=None):
        self.clear()
        self._report = report
        self._presentation = presentation
        logs = field(report, "logs", {}) if report is not None else {}
        logs = logs if isinstance(logs, dict) else {}
        raw_entries = self._entries_for(logs)
        if not raw_entries and presentation is not None and report is not None:
            raw_entries = self._entries_from_presentation(presentation)
        self.entries = [
            (
                glyph,
                color,
                i18n.translate_text(title),
                value,
                i18n.translate_text(subtitle),
            )
            for glyph, color, title, value, subtitle in raw_entries
        ]
        if not self.entries:
            empty = QLabel("暂无指标数据", self)
            empty.setObjectName("summaryStripEmpty")
            empty.setAlignment(Qt.AlignCenter)
            empty.setMinimumHeight(54)
            empty.setText(i18n.translate_text("暂无指标数据"))
            self._layout.addWidget(empty)
            self._widgets.append(empty)
            return
        for entry in self.entries:
            tile = self._tile(entry, self)
            self._layout.addWidget(tile, 1)
            self._widgets.append(tile)

    def retranslate(self):
        if self._report is not None:
            self.set_report(self._report, self._presentation)
