"""Report visualization widget tests (pie, hotspots, evidence, chart extras).

All tests run headless with Qt's ``offscreen`` platform plugin so no display
server is required.
"""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QPushButton

from perfcattle.desktop import i18n
from perfcattle.desktop.widgets.charts import LineChartWidget
from perfcattle.desktop.widgets.hotspot_table import HotspotTable
from perfcattle.desktop.widgets.pie_chart import PieChartWidget
from perfcattle.desktop.widgets.report_evidence import ReportEvidencePanel


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _reset_language():
    i18n.set_language("cn")
    yield
    i18n.set_language("cn")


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


# ------------------------------------------------------- review fix round 1


def test_hotspot_table_missing_fields_show_placeholders_and_primary_fallback():
    table = HotspotTable()
    table.set_hotspots(
        [
            {
                "time": None,
                "type": "",
                "label": "",
                "primary": "",
                "value": None,
                "secondary": "",
                "risk": "",
                "source": "",
                "action": "",
            },
            {
                "time": 1.0,
                "type": "slow_frame",
                "primary": "",
                "value": 12,
                "unit": "fps",
                "risk": "warning",
                "source": "fps",
            },
        ]
    )
    row0 = [table.item(0, column).text() for column in range(8)]
    assert row0 == [
        "未采集",
        "未采集",
        "未采集",
        "未采集",
        "未采集",
        "未采集",
        "不适用",
        "定位",
    ]
    assert "12" in table.item(1, 3).text()

    table.set_hotspots([{"time": 1.0, "type": "jank", "action": "none"}])
    assert table.item(0, 7).text() == "不适用"

    # Sorting by a text primary metric keeps the raw dict aligned.
    table.set_hotspots(
        [
            {"time": 1.0, "type": "jank", "primary": "B metric", "risk": "info", "source": "jank"},
            {"time": 2.0, "type": "jank", "primary": "A metric", "risk": "info", "source": "jank"},
        ]
    )
    table.sortItems(3, Qt.AscendingOrder)
    assert table.item(0, 3).text() == "A metric"
    assert table.item(0, 0).data(Qt.UserRole)["time"] == 2.0


def test_pie_chart_leave_event_clears_tooltip_and_repeated_set_data():
    app = QApplication.instance()
    widget = PieChartWidget()
    widget.resize(240, 200)
    widget.set_data(
        [
            {"label": "A", "value": 60},
            {"label": "B", "value": 40},
        ]
    )
    widget.show()
    _pump(app)
    try:
        widget.grab()
        center, outer, inner = widget._donut_geometry()
        QTest.mouseMove(
            widget,
            QPointF(center.x() + (outer + inner) / 2.0, center.y()).toPoint(),
        )
        _pump(app)
        assert widget.toolTip()
        QApplication.sendEvent(widget, QEvent(QEvent.Leave))
        assert widget.toolTip() == ""

        # Replacing data must not duplicate clicks or leave stale sectors.
        spy = QSignalSpy(widget.categorySelected)
        widget.set_data([{"label": "Only", "value": 100}])
        widget.set_data([{"label": "New", "value": 100}])
        assert len(widget.data()) == 1
        assert widget.data()[0]["label"] == "New"
        center, outer, inner = widget._donut_geometry()
        QTest.mouseClick(
            widget,
            Qt.LeftButton,
            pos=QPointF(
                center.x() + (outer + inner) / 2.0, center.y()
            ).toPoint(),
        )
        assert spy.count() == 1
        assert spy.at(0)[0] == "New"
    finally:
        widget.close()


def test_report_evidence_panel_initial_empty_relative_path_and_directories(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cpu.log").write_text("x", encoding="utf-8")
    folder = tmp_path / "captures"
    folder.mkdir()

    panel = ReportEvidencePanel()
    assert panel.empty_label.isHidden() is False
    assert panel.empty_label.text() == "暂无证据"
    assert panel.buttons() == []

    evidence = [
        {"kind": "log", "label": "cpu.log", "path": "cpu.log", "available": True},
        {"kind": "dir", "label": "captures", "path": str(folder), "available": True},
        {"kind": "log", "label": "dir-as-file", "path": str(folder), "available": True},
        {"kind": "dir", "label": "file-as-dir", "path": "cpu.log", "available": True},
        {"kind": "log", "label": "missing", "path": "nope.log", "available": True},
    ]
    panel.set_evidence(evidence)
    buttons = panel.buttons()
    assert [button.isEnabled() for button in buttons] == [
        True,
        True,
        False,
        False,
        False,
    ]
    # Relative path is resolved against the current working directory.
    assert str(tmp_path / "cpu.log") in buttons[0].toolTip()
    assert "目录" in buttons[1].toolTip() or "Directory" in buttons[1].toolTip()
    assert "不是文件" in buttons[2].toolTip()
    assert "不是目录" in buttons[3].toolTip()
    assert "文件不存在" in buttons[4].toolTip()

    spy = QSignalSpy(panel.evidenceActivated)
    old_button = buttons[0]
    panel.set_evidence([{"kind": "log", "label": "cpu.log", "path": "cpu.log", "available": True}])
    assert len(panel.findChildren(QPushButton)) == 1
    assert len(panel.buttons()) == 1
    # Old button is disconnected and removed; clicking it must not leak.
    old_button.click()
    assert spy.count() == 0
    panel.buttons()[0].click()
    assert spy.count() == 1


def test_line_chart_reference_and_annotation_only_mode_and_validation():
    app = QApplication.instance()
    chart = LineChartWidget()
    chart.resize(480, 320)
    chart.set_reference_lines(
        [{"value": 30.0, "label": "limit", "color": "not-a-color"}]
    )
    annotations = [
        {"label": "no-x", "value": 10.0},  # missing x must be skipped
        {"x": 2.0, "y": 15.0, "label": "only", "risk": "warning", "color": "bogus"},
    ]
    chart.set_annotations(annotations)
    assert len(chart.reference_lines()) == 1
    assert chart.reference_lines()[0]["color"] == "#8a94a6"
    assert len(chart.annotations()) == 1
    assert chart.annotations()[0]["color"] == "#f59f00"
    assert chart.has_data() is False
    chart.show()
    _pump(app)
    try:
        assert not chart.grab().isNull()
        assert chart._annotation_pixels
        pixel = chart._annotation_pixels[0][0]
        spy = QSignalSpy(chart.pointActivated)
        QTest.mouseClick(chart, Qt.LeftButton, pos=pixel.toPoint())
        assert spy.count() == 1
        assert spy.at(0)[0] is annotations[1]
    finally:
        chart.close()


def test_report_widget_copy_translates_to_english(monkeypatch):
    expected = {
        "时间": "Time",
        "主指标": "Primary Metric",
        "次指标": "Secondary Metric",
        "风险": "Risk",
        "证据": "Evidence",
        "操作": "Action",
        "实例": "Instances",
        "类型": "Type",
        "低帧率帧": "Low FPS Frame",
        "Jank": "Jank",
        "内存增长": "Memory Growth",
        "未命名": "Unnamed",
        "未采集": "Not collected",
        "不适用": "Not applicable",
        "合计": "Total",
        "暂无证据": "No evidence",
        "文件不存在": "File not found",
        "状态": "Status",
        "路径": "Path",
        "提示": "Info",
        "正常": "Normal",
        "阈值": "Threshold",
        "定位": "Locate",
    }
    i18n.set_language("en")
    for source, target in expected.items():
        assert i18n.translate_text(source) == target

    table = HotspotTable()
    headers = [
        table.horizontalHeaderItem(column).text()
        for column in range(table.columnCount())
    ]
    assert headers == [
        "Time",
        "Type",
        "Instances",
        "Primary Metric",
        "Secondary Metric",
        "Risk",
        "Evidence",
        "Action",
    ]
    table.set_hotspots(
        [
            {
                "time": 1.0,
                "type": "slow_frame",
                "label": "低帧率帧",
                "value": 18,
                "unit": "fps",
                "risk": "critical",
                "source": "fps",
            },
            {"time": 2.0, "type": "memory_growth", "label": "内存增长"},
            {"time": 3.0, "type": "jank", "label": "Jank"},
            {"time": 4.0},
        ]
    )
    assert "Low FPS Frame" in table.item(0, 1).text()
    assert table.item(0, 5).text() == "Critical"
    assert table.item(0, 7).text() == "Locate"
    assert table.item(1, 1).text() == "Memory Growth"
    assert table.item(2, 1).text() == "Jank"
    assert table.item(3, 3).text() == "Not collected"
    assert table.item(3, 6).text() == "Not applicable"
    assert table.item(3, 7).text() == "Locate"
    table.set_hotspots([{"time": 1.0, "type": "jank", "action": "n/a"}])
    assert table.item(0, 7).text() == "Not applicable"
    table.set_hotspots(
        [
            {
                "time": 1.0,
                "type": "slow_frame",
                "label": "低帧率帧",
                "value": 18,
                "unit": "fps",
                "risk": "critical",
                "source": "fps",
            },
            {"time": 2.0, "type": "memory_growth", "label": "内存增长"},
            {"time": 3.0, "type": "jank", "label": "Jank"},
            {"time": 4.0},
        ]
    )

    # A runtime switch back to Chinese re-renders headers and cells.
    i18n.set_language("cn")
    i18n.apply_language(table)
    assert table.horizontalHeaderItem(0).text() == "时间"
    assert "低帧率帧" in table.item(0, 1).text()
    assert table.item(3, 3).text() == "未采集"

    i18n.set_language("en")
    evidence_panel = ReportEvidencePanel()
    assert evidence_panel.empty_label.text() == "No evidence"
    missing_path = _missing_evidence_path()
    evidence_panel.set_evidence(
        [
            {"kind": "log", "path": missing_path, "available": True, "status": "available"},
            {"kind": "capture", "label": "证据", "available": False},
        ]
    )
    buttons = evidence_panel.buttons()
    assert buttons[0].text() == missing_path
    assert buttons[0].isEnabled() is False
    assert "Type: log" in buttons[0].toolTip()
    assert "Status: available" in buttons[0].toolTip()
    assert "Path:" in buttons[0].toolTip()
    assert "File not found" in buttons[0].toolTip()
    assert buttons[1].text() == "Evidence"
    assert buttons[1].isEnabled() is False
    assert "Unavailable" in buttons[1].toolTip()

    pie = PieChartWidget()
    pie.set_data([{"value": 5}])
    assert pie.data()[0]["label"] == "Unnamed"
    pie.set_data(
        [
            {"label": "A", "value": 90},
            {"label": "B", "value": 5},
            {"label": "C", "value": 3},
            {"label": "D", "value": 2},
        ]
    )
    assert pie.data()[-1]["label"] == "Other"

    # Confirm the painted empty/centre labels route through translate_text.
    original_translate = i18n.translate_text
    calls = []

    def tracking_translate(text):
        calls.append(text)
        return original_translate(text)

    monkeypatch.setattr(i18n, "translate_text", tracking_translate)
    pie.resize(240, 200)
    pie.set_data([])
    pie.grab()
    assert "未采集" in calls
    calls.clear()
    pie.set_data([{"label": "A", "value": 1}])
    pie.grab()
    assert "合计" in calls
    monkeypatch.setattr(i18n, "translate_text", original_translate)

    chart = LineChartWidget()
    chart.resize(480, 320)
    chart.set_series([("FPS", [(0.0, 30.0), (1.0, 20.0), (2.0, 25.0)])])
    chart.set_annotations(
        [
            {
                "x": 1.0,
                "y": 20.0,
                "label": "低帧率帧",
                "risk": "info",
                "threshold": 30,
                "value": 20,
                "unit": "fps",
            },
            {"x": 2.0, "y": 25.0, "label": "note", "risk": "good"},
        ]
    )
    chart.show()
    _pump(QApplication.instance())
    try:
        assert not chart.grab().isNull()
        QTest.mouseMove(chart, chart._annotation_pixels[0][0].toPoint())
        _pump(QApplication.instance())
        assert "Low FPS Frame" in chart.toolTip()
        assert "Threshold 30" in chart.toolTip()
        assert "Info" in chart.toolTip()
        QTest.mouseMove(chart, chart._annotation_pixels[1][0].toPoint())
        _pump(QApplication.instance())
        assert "Normal" in chart.toolTip()
    finally:
        chart.close()


def _missing_evidence_path():
    return os.path.join(os.path.dirname(__file__), "__missing_evidence__.json")


def test_report_evidence_panel_resolves_relative_paths_against_scene_dir(tmp_path):
    scene = tmp_path / "scene"
    frame = scene / "unified_frames" / "frame.json"
    frame.parent.mkdir(parents=True)
    frame.write_text("{}", encoding="utf-8")
    entry = {
        "kind": "unified_frame",
        "label": "frame.json",
        "path": "unified_frames/frame.json",
        "available": True,
    }

    panel = ReportEvidencePanel(scene_dir=str(scene))
    panel.set_evidence([entry])
    button = panel.buttons()[0]
    assert button.isEnabled() is True
    assert button.property("evidencePath") == str(frame)
    assert str(frame) in button.toolTip()
    assert panel.entry_for_button(button) == entry
    spy = QSignalSpy(panel.evidenceActivated)
    button.click()
    assert spy.count() == 1
    assert spy.at(0)[0] == entry

    scene2 = tmp_path / "scene2"
    frame2 = scene2 / "gpu_frames" / "capture.json"
    frame2.parent.mkdir(parents=True)
    frame2.write_text("{}", encoding="utf-8")
    entry2 = {
        "kind": "gpu_frame",
        "label": "capture.json",
        "path": "gpu_frames/capture.json",
        "available": True,
    }
    panel2 = ReportEvidencePanel()
    panel2.set_evidence([entry2], base_dir=str(scene2))
    button2 = panel2.buttons()[0]
    assert button2.isEnabled() is True
    assert button2.property("evidencePath") == str(frame2)

    # Absolute paths outside base_dir are rejected (directory sandboxing).
    absolute_entry = {
        "kind": "log",
        "label": "frame.json",
        "path": str(frame),
        "available": True,
    }
    panel2.set_evidence([absolute_entry], base_dir=str(scene2))
    assert panel2.buttons()[0].isEnabled() is False
    assert panel2.buttons()[0].property("evidencePath") == str(frame)
    assert "路径超出报告目录" in panel2.buttons()[0].toolTip()

    # Traversal with .. is also rejected; a path inside base_dir stays enabled.
    traversal = {
        "kind": "log",
        "label": "escape.json",
        "path": "../scene/unified_frames/frame.json",
        "available": True,
    }
    inside = {
        "kind": "log",
        "label": "inside.json",
        "path": str(scene2 / "gpu_frames" / "capture.json"),
        "available": True,
    }
    panel2.set_evidence([traversal, inside], base_dir=str(scene2))
    assert [button.isEnabled() for button in panel2.buttons()] == [False, True]
    assert "路径超出报告目录" in panel2.buttons()[0].toolTip()


def test_i18n_capture_roundtrip_and_widget_retranslate():
    i18n.set_language("en")
    assert i18n.translate_text("抓取") == "Capture"
    assert i18n.translate_text("捕获") == "Capture Event"
    for source, target in {
        "无效": "Invalid",
        "未验证": "Unverified",
        "失败": "Failed",
        "缺失": "Missing",
    }.items():
        assert i18n.translate_text(source) == target

    i18n.set_language("cn")
    assert i18n.translate_text("Capture") == "抓取"
    assert i18n.translate_text("Capture Event") == "捕获"
    assert i18n.translate_text("抓取") == "抓取"

    # PieChartWidget.retranslate refreshes synthetic labels.
    pie = PieChartWidget()
    pie.set_data([{"value": 1}])
    assert pie.data()[0]["label"] == "未命名"
    i18n.set_language("en")
    pie.retranslate()
    assert pie.data()[0]["label"] == "Unnamed"
    i18n.set_language("cn")
    pie.retranslate()
    assert pie.data()[0]["label"] == "未命名"

    # LineChartWidget.retranslate refreshes stored annotation tooltips.
    chart = LineChartWidget()
    chart.set_annotations(
        [
            {
                "x": 1.0,
                "y": 2.0,
                "label": "低帧率帧",
                "risk": "warning",
                "threshold": 30,
            }
        ]
    )
    assert "低帧率帧" in chart._annotations[0]["tooltip"]
    assert "阈值 30" in chart._annotations[0]["tooltip"]
    i18n.set_language("en")
    chart.retranslate()
    tooltip = chart._annotations[0]["tooltip"]
    assert "Low FPS Frame" in tooltip
    assert "Threshold 30" in tooltip
    assert "Warning" in tooltip
    i18n.set_language("cn")
    chart.retranslate()
    assert "低帧率帧" in chart._annotations[0]["tooltip"]
    assert "阈值 30" in chart._annotations[0]["tooltip"]

    # ReportEvidencePanel.retranslate refreshes labels/tooltips/empty state.
    panel = ReportEvidencePanel()
    panel.set_evidence(
        [
            {"kind": "log", "label": "证据", "available": False},
            {
                "kind": "log",
                "label": "missing",
                "path": _missing_evidence_path(),
                "available": True,
            },
        ]
    )
    assert panel.buttons()[0].text() == "证据"
    assert "不可用" in panel.buttons()[0].toolTip()
    assert "文件不存在" in panel.buttons()[1].toolTip()
    i18n.set_language("en")
    panel.retranslate()
    assert panel.buttons()[0].text() == "Evidence"
    assert "Unavailable" in panel.buttons()[0].toolTip()
    assert "File not found" in panel.buttons()[1].toolTip()
    panel.set_evidence([])
    panel.retranslate()
    assert panel.empty_label.text() == "No evidence"
    assert panel.empty_label.isHidden() is False
    i18n.set_language("cn")
    panel.retranslate()
    assert panel.empty_label.text() == "暂无证据"


# ------------------------------------------------ final review fixes (minors)


def test_report_evidence_panel_keeps_unverified_existing_file_enabled(tmp_path):
    existing = tmp_path / "frame.json"
    existing.write_text("{}", encoding="utf-8")
    panel = ReportEvidencePanel()
    try:
        panel.set_evidence(
            [
                {
                    "kind": "capture",
                    "label": "unverified",
                    "path": str(existing),
                    "status": "unverified",
                },
                {
                    "kind": "capture",
                    "label": "incomplete",
                    "path": str(existing),
                    "status": "incomplete",
                },
                {
                    "kind": "capture",
                    "label": "failed",
                    "path": str(existing),
                    "status": "failed",
                },
                {
                    "kind": "capture",
                    "label": "invalid",
                    "path": str(existing),
                    "status": "invalid",
                },
                {
                    "kind": "capture",
                    "label": "missing",
                    "path": str(existing),
                    "status": "missing",
                },
            ]
        )
        enabled = [button.isEnabled() for button in panel.buttons()]
        assert enabled == [True, True, False, False, False]
    finally:
        panel.close()


def test_report_card_view_clear_cards_hides_and_detaches_before_delete():
    from perfcattle.desktop.widgets.report_table import ReportCardView

    view = ReportCardView()
    try:
        view.set_reports([{"scene": "a"}, {"scene": "b"}])
        old_cards = list(view.cards)
        assert old_cards
        view._clear_cards()
        assert view.cards == []
        assert view._cards_by_scene == {}
        for card in old_cards:
            assert card.isHidden()
            assert card.parent() is None
    finally:
        view.close()


def test_report_evidence_panel_rejects_paths_when_base_dir_is_empty_string(
    tmp_path,
):
    existing = tmp_path / "cpu.log"
    existing.write_text("10:00:00=1\n", encoding="utf-8")
    panel = ReportEvidencePanel()
    try:
        panel.set_evidence(
            [
                {
                    "kind": "log",
                    "label": "absolute",
                    "path": str(existing),
                    "available": True,
                },
                {
                    "kind": "log",
                    "label": "relative",
                    "path": "cpu.log",
                    "available": True,
                },
            ],
            base_dir="",
        )
        assert [button.isEnabled() for button in panel.buttons()] == [False, False]
        assert "路径超出报告目录" in panel.buttons()[0].toolTip()
    finally:
        panel.close()


def test_line_chart_without_series_ignores_reference_lines():
    chart = LineChartWidget()
    try:
        chart.set_series([])
        chart.set_reference_lines(
            [
                {"value": 60.0, "label": "60 FPS"},
                {"value": 30.0, "label": "30 FPS"},
            ]
        )
        assert chart.has_data() is False
        assert chart._bounds() is None
        chart.resize(480, 320)
        chart.show()
        QApplication.processEvents()
        assert not chart.grab().isNull()
        assert chart._annotation_pixels == []
        assert chart._series_pixels == []
    finally:
        chart.close()


def test_report_evidence_panel_blocks_error_status(tmp_path):
    existing = tmp_path / "frame.json"
    existing.write_text("{}", encoding="utf-8")
    panel = ReportEvidencePanel()
    try:
        panel.set_evidence(
            [
                {
                    "kind": "capture",
                    "label": "errored",
                    "path": str(existing),
                    "status": "error",
                }
            ]
        )
        assert panel.buttons()[0].isEnabled() is False
    finally:
        panel.close()
