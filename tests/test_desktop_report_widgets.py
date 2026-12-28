"""Report visualization widget tests (pie, hotspots, evidence, chart extras).

All tests run headless with Qt's ``offscreen`` platform plugin so no display
server is required.
"""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QPushButton

from perfcattle.desktop.widgets.charts import LineChartWidget
from perfcattle.desktop.widgets.hotspot_table import HotspotTable
from perfcattle.desktop.widgets.pie_chart import PieChartWidget
from perfcattle.desktop.widgets.report_evidence import ReportEvidencePanel


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(app):
    for _ in range(10):
        app.processEvents()
        time.sleep(0.002)


# ------------------------------------------------------------------- pie chart


def test_pie_chart_groups_small_items_into_other():
    widget = PieChartWidget()
    widget.set_data(
        [
            {"label": "A", "value": 90},
            {"label": "B", "value": 5},
            {"label": "C", "value": 3},
            {"label": "D", "value": 2},
        ]
    )
    data = widget.data()
    assert [item["label"] for item in data] == ["A", "B", "C", "其他"]
    assert data[-1]["label"] == "其他"
    assert data[-1]["value"] == pytest.approx(2.0)
    assert sum(item["value"] for item in data) == 100
    assert sum(item["percent"] for item in data) == pytest.approx(100.0)
    assert data[0]["percent"] == pytest.approx(90.0)


def test_pie_chart_filters_invalid_values_and_handles_zero_total():
    video = PieChartWidget()
    video.set_data(
        [
            {"label": "A", "value": 10, "color": "#ff0000", "status": "warning"},
            {"label": "none", "value": None},
            {"label": "nan", "value": float("nan")},
            {"label": "inf", "value": float("inf")},
            {"label": "neg", "value": -5},
            {"label": "text", "value": "bad"},
            "not-a-dict",
        ]
    )
    data = video.data()
    assert len(data) == 1
    assert data[0]["label"] == "A"
    assert data[0]["value"] == pytest.approx(10.0)
    assert data[0]["percent"] == pytest.approx(100.0)
    assert data[0]["color"] == "#ff0000"
    assert data[0]["status"] == "warning"
    assert not video.grab().isNull()

    video.set_data([])
    assert video.data() == []
    assert not video.grab().isNull()

    video.set_data([{"label": "zero", "value": 0}])
    assert len(video.data()) == 1
    assert video.data()[0]["value"] == 0
    assert video.data()[0]["percent"] == 0
    assert not video.grab().isNull()


def test_pie_chart_click_emits_selected_category():
    app = QApplication.instance()
    widget = PieChartWidget()
    widget.resize(240, 200)
    widget.set_data(
        [
            {"label": "A", "value": 90},
            {"label": "B", "value": 5},
            {"label": "C", "value": 3},
            {"label": "D", "value": 2},
        ]
    )
    widget.show()
    _pump(app)
    try:
        center, outer_radius, inner_radius = widget._donut_geometry()
        assert outer_radius > inner_radius > 0
        spy = QSignalSpy(widget.categorySelected)
        # "A" starts at 12 o'clock and goes clockwise, so the right side is A.
        click_radius = (outer_radius + inner_radius) / 2.0
        QTest.mouseClick(
            widget,
            Qt.LeftButton,
            pos=QPointF(
                center.x() + click_radius, center.y()
            ).toPoint(),
        )
        assert spy.count() == 1
        assert spy.at(0)[0] == "A"
    finally:
        widget.close()


# ----------------------------------------------------------------- hotspot table


def test_hotspot_table_columns_sorting_and_activation():
    table = HotspotTable()
    headers = [
        table.horizontalHeaderItem(column).text()
        for column in range(table.columnCount())
    ]
    assert headers == ["时间", "类型", "实例", "主指标", "次指标", "风险", "证据", "操作"]

    hotspots = [
        {
            "time": 12.5,
            "type": "slow_frame",
            "label": "低帧率帧",
            "value": 18.0,
            "unit": "fps",
            "risk": "critical",
            "threshold": 30.0,
            "source": "fps",
        },
        {
            "time": 3.0,
            "type": "jank",
            "label": "Jank",
            "value": 2,
            "unit": "次",
            "risk": "warning",
            "source": "jank",
        },
    ]
    table.set_hotspots(hotspots)
    assert table.rowCount() == 2
    assert table.item(0, 0).data(Qt.UserRole) == hotspots[0]
    assert "12.5" in table.item(0, 0).text()
    assert "低帧率帧" in table.item(0, 1).text()
    assert "18" in table.item(0, 3).text()
    assert table.item(0, 5).text() in ("严重", "critical")
    assert "fps" in table.item(0, 6).text()

    # Sorting by time must keep the original dict attached to its row.
    table.sortItems(0, Qt.AscendingOrder)
    assert table.item(0, 0).data(Qt.UserRole)["type"] == "jank"
    assert table.item(1, 0).data(Qt.UserRole)["type"] == "slow_frame"

    spy = QSignalSpy(table.hotspotActivated)
    table.cellDoubleClicked.emit(0, 0)
    assert spy.count() == 1
    assert spy.at(0)[0] == hotspots[1]

    table.setCurrentCell(1, 0)
    table.selectRow(1)
    QTest.keyClick(table, Qt.Key_Return)
    assert spy.count() == 2
    assert spy.at(1)[0] == hotspots[0]

    # Replacing rows clears previous content and preserves order again.
    replacement = [
        {"time": 9.0, "type": "thermal", "label": "CPU", "value": 52.0, "risk": "critical"}
    ]
    table.set_hotspots(replacement)
    assert table.rowCount() == 1
    assert table.item(0, 0).data(Qt.UserRole) == replacement[0]
    table.set_hotspots([])
    assert table.rowCount() == 0


# -------------------------------------------------------------- evidence panel


def test_report_evidence_panel_enables_existing_paths_and_emits(tmp_path):
    existing = tmp_path / "cpu.log"
    existing.write_text("10:00:00=1\n", encoding="utf-8")
    missing = tmp_path / "missing.log"

    evidence = [
        {"kind": "log", "label": "cpu.log", "path": str(existing), "available": True},
        {"kind": "capture", "label": "missing.json", "path": str(missing), "available": True},
        {"kind": "capture", "label": "disabled.json", "path": str(existing), "available": False},
        {"kind": "log", "label": "stream", "available": True},
    ]
    panel = ReportEvidencePanel()
    panel.set_evidence(evidence)
    buttons = panel.findChildren(QPushButton)
    assert len(buttons) == 4
    assert [button.text() for button in buttons][:3] == [
        "cpu.log",
        "missing.json",
        "disabled.json",
    ]
    assert buttons[0].isEnabled() is True
    assert buttons[1].isEnabled() is False  # missing path
    assert buttons[2].isEnabled() is False  # explicitly unavailable
    assert buttons[3].isEnabled() is True  # virtual entry without path

    spy = QSignalSpy(panel.evidenceActivated)
    buttons[0].click()
    assert spy.count() == 1
    assert spy.at(0)[0] == evidence[0]
    buttons[1].click()
    assert spy.count() == 1  # disabled button does not emit
    buttons[3].click()
    assert spy.count() == 2
    assert spy.at(1)[0] == evidence[3]

    # Presentation-style evidence uses status/name instead of label/available.
    panel.set_evidence(
        [
            {"kind": "log", "name": "cpu_app.log", "status": "available"},
            {"kind": "capture", "name": "bad.json", "status": "invalid", "path": str(existing)},
        ]
    )
    buttons = panel.findChildren(QPushButton)
    assert len(buttons) == 2
    assert buttons[0].isEnabled() is True
    assert buttons[1].isEnabled() is False

    panel.set_evidence([])
    assert panel.findChildren(QPushButton) == []


# ------------------------------------------------------------- line chart extras


def test_line_chart_reference_lines_annotations_and_point_activation():
    app = QApplication.instance()
    chart = LineChartWidget()
    assert chart.reference_lines() == []
    assert chart.annotations() == []
    chart.resize(480, 320)
    chart.set_title("FPS")
    chart.set_series([("FPS", [(0.0, 60.0), (1.0, 25.0), (2.0, 58.0)])])

    lines = [
        {"value": 60.0, "label": "60 FPS"},
        {"value": 30.0, "label": "warning"},
    ]
    annotations = [
        {
            "type": "slow_frame",
            "label": "低帧率帧",
            "time": 1.0,
            "value": 25.0,
            "unit": "fps",
            "risk": "critical",
        }
    ]
    chart.set_reference_lines(lines)
    chart.set_annotations(annotations)
    assert len(chart.reference_lines()) == 2
    assert [line["value"] for line in chart.reference_lines()] == [60.0, 30.0]
    assert len(chart.annotations()) == 1
    assert chart.annotations()[0]["label"] == "低帧率帧"

    chart.show()
    _pump(app)
    try:
        assert not chart.grab().isNull()
        assert chart._annotation_pixels, "annotation should be painted"
        pixel = chart._annotation_pixels[0][0]
        spy = QSignalSpy(chart.pointActivated)
        QTest.mouseClick(chart, Qt.LeftButton, pos=pixel.toPoint())
        assert spy.count() == 1
        assert spy.at(0)[0] == annotations[0]

        # Clearing optional extras restores the plain chart mode.
        chart.set_reference_lines([])
        chart.set_annotations([])
        assert chart.reference_lines() == []
        assert chart.annotations() == []
        assert not chart.grab().isNull()
    finally:
        chart.close()


def test_line_chart_clicks_series_point_without_annotations():
    app = QApplication.instance()
    chart = LineChartWidget()
    chart.resize(480, 320)
    chart.set_series([("FPS", [(0.0, 30.0), (1.0, 60.0)])])
    chart.show()
    _pump(app)
    try:
        chart.grab()
        assert chart._series_pixels
        pixel, name, x, y = chart._series_pixels[0]
        spy = QSignalSpy(chart.pointActivated)
        QTest.mouseClick(chart, Qt.LeftButton, pos=pixel.toPoint())
        assert spy.count() == 1
        payload = spy.at(0)[0]
        assert payload["series"] == name == "FPS"
        assert payload["x"] == pytest.approx(x)
        assert payload["y"] == pytest.approx(y)
    finally:
        chart.close()
