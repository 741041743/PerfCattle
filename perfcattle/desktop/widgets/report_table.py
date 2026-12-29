"""Report list table and card widgets with stable scene selection."""
from __future__ import annotations

import math

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHeaderView,
    QLabel,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop import i18n
from perfcattle.desktop.model_utils import field as _field
from perfcattle.desktop.theme import COLORS

COLUMNS = (
    "场景",
    "应用",
    "平台",
    "设备",
    "创建时间",
    "类型",
    "健康度",
    "摘要",
    "异常数",
    "完整度",
)
SCENE_ROLE = Qt.UserRole + 1
EMPTY_REPORTS_TEXT = (
    "暂无报告\n\n在「实时采集」页面完成一次采集后，报告会自动出现在这里"
)

# Keep in sync with ApplicationService._REPORT_TYPE_LABELS.
_TYPE_LABELS = {
    "performance": "普通性能",
    "memory": "内存快照",
    "unity_frame": "Unity 抓帧",
    "gpu_frame": "GPU 抓帧",
    "unified_frame": "综合抓帧",
    "incomplete": "不完整",
}
_HEALTH_LABELS = {
    "good": "良好",
    "warning": "警告",
    "critical": "严重",
    "incomplete": "不完整",
}
_COMPLETENESS_STATUS_LABELS = {
    "complete": "完整",
    "partial": "部分",
    "incomplete": "不完整",
    "not_collected": "未采集",
}


def report_type_choices():
    return list(_TYPE_LABELS.items())


def health_choices():
    return list(_HEALTH_LABELS.items())


def report_type_label(value):
    text = str(value or "")
    return i18n.translate_text(_TYPE_LABELS.get(text, text))


def health_label(value):
    text = str(value or "")
    return i18n.translate_text(_HEALTH_LABELS.get(text, text))


def anomaly_text(value):
    if value is None or isinstance(value, bool):
        return i18n.translate_text("未采集")
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return i18n.translate_text("未采集")


def completeness_text(completeness):
    """Return a compact translated completeness summary for list views."""
    if not isinstance(completeness, dict) or not completeness:
        return i18n.translate_text("未采集")
    status = str(completeness.get("status") or "")
    parts = []
    base = _COMPLETENESS_STATUS_LABELS.get(status)
    if base:
        parts.append(i18n.translate_text(base))
    coverage = completeness.get("coverage")
    if isinstance(coverage, (int, float)) and not isinstance(coverage, bool):
        coverage_value = float(coverage)
        if math.isfinite(coverage_value):
            parts.append(
                "{} {}%".format(
                    i18n.translate_text("覆盖率"),
                    int(round(coverage_value * 100)),
                )
            )
    missing_count = completeness.get("missing_count")
    if (
        isinstance(missing_count, int)
        and not isinstance(missing_count, bool)
        and missing_count > 0
    ):
        parts.append(
            "{} {}".format(i18n.translate_text("缺失"), missing_count)
        )
    if not parts:
        return i18n.translate_text("未采集")
    return " · ".join(parts)


def format_metric(value, unit=""):
    """Format an optional metric without inventing zeros for missing data."""
    not_collected = i18n.translate_text("未采集")
    if value is None or isinstance(value, bool):
        return not_collected
    try:
        number = float(value)
    except (TypeError, ValueError):
        return not_collected
    if not math.isfinite(number):
        return not_collected
    if abs(number - round(number)) < 1e-9:
        text = str(int(round(number)))
    else:
        text = "{:.1f}".format(number)
    unit = str(unit or "")
    if not unit:
        return text
    if unit == "%":
        return text + "%"
    return "{} {}".format(text, unit)


class ReportTable(QWidget):
    """Table of archived report scenes.

    ``selectionChanged`` fires on user/CLI selection changes; ``reportActivated``
    fires on double-click or Return/Enter.
    """

    selectionChanged = Signal(str)
    reportActivated = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("reportTableWidget")
        self._updating = False
        self._last_emitted = None
        self._reports = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.table = QTableWidget(0, len(COLUMNS), self)
        self.table.setObjectName("reportTable")
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        for column in range(len(COLUMNS)):
            mode = (
                QHeaderView.Stretch
                if column == 1
                else QHeaderView.ResizeToContents
            )
            header.setSectionResizeMode(column, mode)
        layout.addWidget(self.table, 1)

        self.empty_label = QLabel(EMPTY_REPORTS_TEXT, self)
        self.empty_label.setObjectName("reportEmptyState")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setMinimumHeight(160)
        layout.addWidget(self.empty_label, 1)
        self.empty_label.setVisible(False)

        self.table.currentCellChanged.connect(self._on_current_cell_changed)
        self.table.cellDoubleClicked.connect(self._on_double_clicked)

    # --------------------------------------------------------------- public

    def set_reports(self, reports):
        reports = list(reports or [])
        previous = self.selected_scene()
        self._reports = reports
        self._updating = True
        self.table.blockSignals(True)
        try:
            self.table.clearContents()
            self.table.setRowCount(len(reports))
            preview_index = None
            for row, report in enumerate(reports):
                scene = str(_field(report, "scene", ""))
                report_type = str(_field(report, "report_type", "") or "")
                health = str(_field(report, "health", "") or "")
                values = (
                    scene,
                    str(_field(report, "app", "")),
                    str(_field(report, "platform", "")),
                    str(_field(report, "devices", "")),
                    str(_field(report, "ctime", "")),
                    report_type_label(report_type),
                    health_label(health),
                    i18n.translate_text(
                        str(_field(report, "summary", "") or "")
                    ),
                    anomaly_text(_field(report, "anomaly_count", None)),
                    completeness_text(
                        _field(report, "completeness", None)
                    ),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if column == 0:
                        item.setData(SCENE_ROLE, scene)
                    self.table.setItem(row, column, item)
                if previous is not None and scene == previous:
                    preview_index = row
            if preview_index is None and reports:
                preview_index = 0
            if preview_index is not None:
                self.table.setCurrentCell(preview_index, 0)
                self.table.selectRow(preview_index)
        finally:
            self.table.blockSignals(False)
            self._updating = False
        current = self.selected_scene()
        self._last_emitted = current
        self._update_empty_state()

    def update_report(self, scene, report):
        """Update one table row in place without rebuilding the whole table."""
        scene = str(scene or "")
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is None:
                continue
            value = item.data(SCENE_ROLE) or item.text()
            if str(value) != scene:
                continue
            for index, entry in enumerate(self._reports):
                if str(_field(entry, "scene", "") or "") == scene:
                    self._reports[index] = report
                    break
            report_type = str(_field(report, "report_type", "") or "")
            health = str(_field(report, "health", "") or "")
            values = (
                scene,
                str(_field(report, "app", "")),
                str(_field(report, "platform", "")),
                str(_field(report, "devices", "")),
                str(_field(report, "ctime", "")),
                report_type_label(report_type),
                health_label(health),
                i18n.translate_text(
                    str(_field(report, "summary", "") or "")
                ),
                anomaly_text(_field(report, "anomaly_count", None)),
                completeness_text(_field(report, "completeness", None)),
            )
            for column, text in enumerate(values):
                cell = self.table.item(row, column)
                if cell is None:
                    self.table.setItem(row, column, QTableWidgetItem(text))
                else:
                    cell.setText(text)
            return True
        return False

    def _update_empty_state(self):
        empty = self.table.rowCount() == 0
        self.table.setVisible(not empty)
        self.empty_label.setVisible(empty)

    def retranslate(self):
        """Re-render translated cells after a language switch."""
        if self._reports:
            self.set_reports(self._reports)

    def clear(self):
        self.set_reports([])
        self._last_emitted = None

    def rowCount(self):
        return self.table.rowCount()

    def columnCount(self):
        return self.table.columnCount()

    def reports(self):
        return list(self._reports)

    def selected_scene(self):
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        if item is None:
            return None
        scene = item.data(SCENE_ROLE)
        if scene is None:
            scene = item.text()
        scene = str(scene or "")
        return scene or None

    def select_scene(self, scene):
        scene = str(scene or "")
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is None:
                continue
            value = item.data(SCENE_ROLE) or item.text()
            if str(value) == scene:
                self.table.setCurrentCell(row, 0)
                self.table.selectRow(row)
                self.table.scrollToItem(item)
                if self.selected_scene() != self._last_emitted:
                    self._last_emitted = self.selected_scene()
                    self.selectionChanged.emit(self.selected_scene())
                return True
        return False

    # -------------------------------------------------------------- signals

    def _on_current_cell_changed(self, row, _column, _prev_row, _prev_column):
        if self._updating:
            return
        scene = self.selected_scene() if row >= 0 else None
        if scene and scene != self._last_emitted:
            self._last_emitted = scene
            self.selectionChanged.emit(scene)
        elif scene is None:
            self._last_emitted = None

    def _on_double_clicked(self, row, _column):
        item = self.table.item(row, 0)
        if item is None:
            return
        scene = item.data(SCENE_ROLE) or item.text()
        if scene:
            self.reportActivated.emit(str(scene))

    def keyPressEvent(self, event):  # noqa: N802 - Qt override
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            scene = self.selected_scene()
            if scene:
                self.reportActivated.emit(scene)
                event.accept()
                return
        super().keyPressEvent(event)


class ReportCardView(QWidget):
    """Scrollable card list for archived reports."""

    reportActivated = Signal(str)
    selectionChanged = Signal(str)

    _CARD_STYLE = (
        "QPushButton#reportCard {{"
        " text-align: left;"
        " padding: 12px 14px;"
        " background: {surface};"
        " border: 1px solid {border};"
        " border-radius: 8px;"
        " color: {text};"
        " font-weight: normal;"
        "}}"
        "QPushButton#reportCard:hover {{"
        " background: {surface_alt};"
        " border-color: {primary};"
        "}}"
        "QPushButton#reportCard:pressed {{"
        " background: {primary_light};"
        "}}"
        "QPushButton#reportCard:checked {{"
        " background: {primary_light};"
        " border: 1px solid {primary};"
        " color: {text};"
        "}}"
    ).format(
        surface=COLORS["surface"],
        border=COLORS["border"],
        text=COLORS["text"],
        primary=COLORS["primary"],
        surface_alt=COLORS["surface_alt"],
        primary_light=COLORS["primary_light"],
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("reportCardView")
        self._reports = []
        self._selected_scene = None
        self.cards = []
        self._cards_by_scene = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("reportCardScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.container = QWidget(self.scroll)
        self.container.setObjectName("reportCardContainer")
        self.cards_layout = QVBoxLayout(self.container)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(8)
        self.cards_layout.setAlignment(Qt.AlignTop)
        self.scroll.setWidget(self.container)
        layout.addWidget(self.scroll, 1)

        self.empty_label = QLabel(EMPTY_REPORTS_TEXT, self)
        self.empty_label.setObjectName("reportCardEmptyState")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setMinimumHeight(160)
        layout.addWidget(self.empty_label, 1)
        self.empty_label.setVisible(False)

    def set_reports(self, reports, selected_scene=None):
        previous = self._selected_scene
        self._reports = list(reports or [])
        self._clear_cards()
        for report in self._reports:
            scene = str(_field(report, "scene", "") or "")
            button = QPushButton(self._card_text(report), self.container)
            button.setObjectName("reportCard")
            button.setProperty("scene", scene)
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setStyleSheet(self._CARD_STYLE)
            button.clicked.connect(
                lambda checked=False, target=scene: self._on_card_clicked(
                    target
                )
            )
            self.cards_layout.addWidget(button)
            self.cards.append(button)
            if scene:
                self._cards_by_scene[scene] = button
        scenes = [str(_field(r, "scene", "") or "") for r in self._reports]
        resolved = None
        for candidate in (selected_scene, previous):
            candidate = str(candidate or "")
            if candidate and candidate in scenes:
                resolved = candidate
                break
        if resolved is None and scenes:
            resolved = next((scene for scene in scenes if scene), None)
        self._selected_scene = resolved
        self._apply_selection_checks()
        empty = not self._reports
        self.scroll.setVisible(not empty)
        self.empty_label.setVisible(empty)

    def _clear_cards(self):
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self.cards = []
        self._cards_by_scene = {}

    def _apply_selection_checks(self):
        for scene, button in self._cards_by_scene.items():
            button.setChecked(bool(self._selected_scene) and scene == self._selected_scene)

    def _card_text(self, report):
        scene = str(_field(report, "scene", "") or "")
        app = str(_field(report, "app", "") or "")
        platform = str(_field(report, "platform", "") or "")
        devices = str(_field(report, "devices", "") or "")
        ctime = str(_field(report, "ctime", "") or "")
        report_type = str(_field(report, "report_type", "") or "")
        health = str(_field(report, "health", "") or "")
        summary = i18n.translate_text(str(_field(report, "summary", "") or ""))

        lines = [scene or i18n.translate_text("未命名")]
        meta_parts = [
            value for value in (app, platform, devices, ctime) if value
        ]
        if meta_parts:
            lines.append(" · ".join(meta_parts))
        lines.append(
            "{}: {} · {}: {}".format(
                i18n.translate_text("类型"),
                report_type_label(report_type)
                or i18n.translate_text("未采集"),
                i18n.translate_text("健康度"),
                health_label(health) or i18n.translate_text("未采集"),
            )
        )
        if summary:
            lines.append(
                "{}: {}".format(i18n.translate_text("摘要"), summary)
            )
        fps_text = format_metric(_field(report, "fps_p1", None))
        cpu_text = format_metric(
            _field(report, "cpu_p95", None),
            str(_field(report, "cpu_p95_unit", "") or ""),
        )
        mem_text = format_metric(
            _field(report, "memory_peak", None),
            str(_field(report, "memory_peak_unit", "") or ""),
        )
        lines.append(
            "{}: {}   {}: {}   {}: {}".format(
                i18n.translate_text("FPS P1%"),
                fps_text,
                i18n.translate_text("CPU P95"),
                cpu_text,
                i18n.translate_text("内存峰值"),
                mem_text,
            )
        )
        lines.append(
            "{}: {}   {}: {}".format(
                i18n.translate_text("异常数"),
                anomaly_text(_field(report, "anomaly_count", None)),
                i18n.translate_text("完整度"),
                completeness_text(_field(report, "completeness", None)),
            )
        )
        return "\n".join(lines)

    def _on_card_clicked(self, scene):
        scene = str(scene or "")
        if not scene:
            return
        self.select_scene(scene)
        self.reportActivated.emit(scene)

    def select_scene(self, scene):
        scene = str(scene or "")
        if not scene or scene not in self._cards_by_scene:
            return False
        changed = scene != self._selected_scene
        self._selected_scene = scene
        self._apply_selection_checks()
        if changed:
            self.selectionChanged.emit(scene)
        return True

    def selected_scene(self):
        scene = self._selected_scene
        if not scene or scene not in self._cards_by_scene:
            return None
        return scene

    def update_report(self, scene, report):
        """Update one card's rendered summary in place."""
        scene = str(scene or "")
        button = self._cards_by_scene.get(scene)
        if button is None:
            return False
        for index, item in enumerate(self._reports):
            if str(_field(item, "scene", "") or "") == scene:
                self._reports[index] = report
                break
        button.setText(self._card_text(report))
        return True

    # ---------------------------------------------------------- accessors

    def reports(self):
        return list(self._reports)

    def rowCount(self):
        return len(self._reports)

    def clear(self):
        self.set_reports([])

    def card_for(self, scene):
        return self._cards_by_scene.get(str(scene or ""))

    def retranslate(self):
        if self._reports:
            self.set_reports(
                self._reports, selected_scene=self._selected_scene
            )
