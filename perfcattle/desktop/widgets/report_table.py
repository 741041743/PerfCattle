"""Report list table widget with stable scene selection."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from perfcattle.desktop import i18n
from perfcattle.desktop.model_utils import field as _field
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

COLUMNS = ("场景", "应用", "平台", "设备", "创建时间", "类型", "健康度", "摘要")
SCENE_ROLE = Qt.UserRole + 1

# Keep in sync with ApplicationService._REPORT_TYPE_LABELS; Task 5 owns the
# richer report-list filtering/labels layer.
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

        self.empty_label = QLabel(
            "暂无报告\n\n在「实时采集」页面完成一次采集后，报告会自动出现在这里",
            self,
        )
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
                    i18n.translate_text(
                        _TYPE_LABELS.get(report_type, report_type)
                    ),
                    i18n.translate_text(_HEALTH_LABELS.get(health, health)),
                    i18n.translate_text(
                        str(_field(report, "summary", "") or "")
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

    def _update_empty_state(self):
        empty = self.table.rowCount() == 0
        self.table.setVisible(not empty)
        self.empty_label.setVisible(empty)

    def retranslate(self):
        """Re-render translated type/health/summary cells after language switch."""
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
