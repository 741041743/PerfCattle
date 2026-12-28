"""Report detail page presentation tests (typed layouts, missing data, link).

All tests run headless with Qt's ``offscreen`` platform plugin.  A small local
``qtbot`` fixture mimics the subset of pytest-qt used in the brief because
pytest-qt is not a project dependency.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QWidget

from perfcattle.application.models import ReportData
from perfcattle.desktop.pages.report_detail_page import ReportDetailPage
from perfcattle.desktop.widgets.charts import LineChartWidget
from perfcattle.desktop.widgets.hotspot_table import HotspotTable
from perfcattle.desktop.widgets.pie_chart import PieChartWidget
from perfcattle.desktop.widgets.report_evidence import ReportEvidencePanel
from tests.gpu_capture_helpers import write_capture_files
from tests.test_desktop_report_pages import FakeReportService, _synthetic_logs


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class _QtBot:
    def __init__(self, app):
        self._app = app

    def process(self, count=5):
        for _ in range(count):
            self._app.processEvents()
            time.sleep(0.002)

    def wait_until(self, predicate, timeout=4.0):
        deadline = time.monotonic() + timeout
        while True:
            self._app.processEvents()
            if predicate():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.002)


@pytest.fixture
def qtbot():
    return _QtBot(QApplication.instance() or QApplication([]))


@pytest.fixture
def page(tmp_path):
    service = FakeReportService(tmp_path)
    widget = ReportDetailPage(service)
    yield widget
    widget.close()


def _labels_text(widget):
    return " ".join(
        label.text() for label in widget.findChildren(QLabel) if label.text()
    )


def _kpi_text(page):
    section = page.findChild(QWidget, "performanceKpiSection")
    assert section is not None
    return _labels_text(section)


def _performance_logs(*, low_fps=False):
    logs = _synthetic_logs()
    logs["mem"]["memTotalData"] = [
        {"x": 0.0, "y": 100.0},
        {"x": 1.0, "y": 140.0},
    ]
    logs["thermal"]["thermal"]["CPU"] = [
        {"x": 0.0, "y": 52.0},
        {"x": 1.0, "y": 47.0},
    ]
    if low_fps:
        logs["fps"]["fps"] = [
            {"x": 0.0, "y": 60.0},
            {"x": 1.0, "y": 22.0},
        ]
    return logs


def performance_report(tmp_path, logs=None):
    scene = "scene_perf"
    scene_dir = tmp_path / scene
    scene_dir.mkdir(parents=True, exist_ok=True)
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    return ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata=metadata,
        result={"model": "normal", **metadata},
        logs=_synthetic_logs() if logs is None else logs,
        captures=[],
        time_range={"min": 0.0, "max": 2.0},
    )


def memory_report(tmp_path, *, with_summaries=True):
    scene = "scene_mem"
    scene_dir = tmp_path / scene
    scene_dir.mkdir(parents=True, exist_ok=True)
    captures = [
        {
            "kind": "memory",
            "name": "memory_first.snap",
            "size": 4096,
            "path": "unity/memory_first.snap",
        },
        {
            "kind": "memory",
            "name": "memory_second.snap",
            "size": 8192,
            "path": "unity/memory_second.snap",
        },
    ]
    if with_summaries:
        captures[0]["summary"] = {
            "total_pss_kb": 1000,
            "unity_used_mb": 40,
            "allocation_count": 10,
        }
        captures[1]["summary"] = {
            "total_pss_kb": 1300,
            "unity_used_mb": 55,
            "allocation_count": 16,
        }
    return ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "com.demo.game", "platform": "Android"},
        result={"model": "memory", "app": "com.demo.game", "platform": "Android"},
        logs={},
        captures=captures,
        time_range={"min": 0.0, "max": 0.0},
    )


def unity_report(tmp_path):
    scene = "scene_unity"
    scene_dir = tmp_path / scene
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir(parents=True)
    doc = {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "product_name": "Demo Game",
        "setpass_calls": 2,
        "details_complete": True,
        "events": [
            {
                "index": 0,
                "name": "Clear",
                "type": 7,
                "type_name": "ClearAll",
                "detail": {
                    "draw_call_count": 0,
                    "vertex_count": 0,
                    "index_count": 0,
                    "instance_count": 0,
                    "render_target": {"width": 1280, "height": 720, "format": 1},
                    "render_target_name": "Backbuffer",
                },
            },
            {
                "index": 1,
                "name": "Render Opaques",
                "type": 14,
                "type_name": "Mesh",
                "detail": {
                    "draw_call_count": 6,
                    "vertex_count": 240,
                    "index_count": 360,
                    "instance_count": 1,
                    "render_target": {"width": 1280, "height": 720, "format": 1},
                    "render_target_name": "Backbuffer",
                    "real_shader_name": "Unlit/Color",
                    "pass_name": "ForwardBase",
                    "mesh": {"name": "Cube", "vertex_count": 240},
                },
            },
        ],
    }
    (unity_dir / "frame.frame-debugger.json").write_text(
        json.dumps(doc), encoding="utf-8"
    )
    return ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "com.demo.game", "platform": "Android"},
        result={
            "model": "unity",
            "app": "com.demo.game",
            "platform": "Android",
        },
        logs={},
        captures=[
            {
                "kind": "frame",
                "name": "frame.frame-debugger.json",
                "size": 1024,
            }
        ],
        time_range={"min": 0.0, "max": 0.0},
    )


def gpu_report(tmp_path):
    scene = "scene_gpu"
    scene_dir = tmp_path / scene
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {"vendor_id": 1, "device_id": 2, "description": "GPU"},
        "frame": {"index": 1, "begin_ns": 1000, "end_ns": 26000},
        "resources": [
            {
                "id": 1,
                "kind": "texture2d",
                "name": "albedo",
                "width": 640,
                "height": 480,
                "format": "R8G8B8A8_UNORM",
                "length": 0,
            },
            {
                "id": 2,
                "kind": "buffer",
                "name": "vb",
                "width": 0,
                "height": 0,
                "format": "",
                "length": 4096,
            },
        ],
        "events": [
            {
                "index": 0,
                "kind": "clear",
                "name": "Clear",
                "timestamp_ns": 2000,
                "details": {},
            },
            {
                "index": 1,
                "kind": "draw",
                "name": "DrawIndexed",
                "timestamp_ns": 3000,
                "details": {
                    "draw_kind": "indexed",
                    "index_count": 36,
                    "vertex_count": 24,
                    "instance_count": 1,
                    "program": 11,
                },
            },
            {
                "index": 2,
                "kind": "present",
                "name": "Present",
                "timestamp_ns": 4000,
                "details": {},
            },
        ],
        "warnings": [],
        "complete": True,
    }
    write_capture_files(scene_dir / "gpu" / "gpu_cap", doc)
    return ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "demo", "platform": "Windows"},
        result={"model": "gpu", "app": "demo", "platform": "Windows"},
        logs={},
        captures=[{"kind": "gpu", "name": "gpu_cap", "size": 4096}],
        time_range={"min": 0.0, "max": 0.0},
    )


def unified_report(tmp_path, *, sync_status="exact"):
    scene = "scene_unified"
    scene_dir = tmp_path / scene
    scene_dir.mkdir(parents=True, exist_ok=True)
    return ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "com.demo.game", "platform": "Android"},
        result={"model": "unified", "app": "com.demo.game", "platform": "Android"},
        logs={},
        captures=[
            {
                "kind": "unified",
                "name": "unified_frame_tok.json",
                "size": 2048,
                "path": "unified/unified_frame_tok.json",
                "frame_hash": 424242,
                "gpu_frame_index": 7,
                "sync_status": sync_status,
                "mode": (
                    "strict_single_step"
                    if sync_status == "exact"
                    else "normal_trigger_window"
                ),
                "summary": {
                    "api": "vulkan",
                    "event_count": 2,
                    "draw_calls": 2,
                    "frame_hash": 424242,
                    "gpu_frame_index": 7,
                    "sync_status": sync_status,
                },
            }
        ],
        time_range={"min": 0.0, "max": 0.0},
    )


# ----------------------------------------------------------- typed layouts


def test_performance_report_shows_kpi_trends_pie_and_hotspots(tmp_path, qtbot, page):
    page.set_report(performance_report(tmp_path, _performance_logs(low_fps=True)))
    assert page.findChild(QWidget, "performanceKpiSection") is not None
    assert page.findChild(QWidget, "performanceTrendSection") is not None
    assert page.findChild(QWidget, "compositionSection") is not None
    assert page.findChild(QWidget, "hotspotSection") is not None
    assert page.findChild(QWidget, "evidenceSection") is not None
    assert page.findChild(QWidget, "memoryKpiSection") is None

    text = _kpi_text(page)
    for label in (
        "平均 FPS",
        "FPS 1% Low",
        "Jank 次数",
        "CPU P95",
        "GPU P95",
        "Render P95",
        "内存峰值",
        "温度峰值",
    ):
        assert label in text
    fps_value = page.findChild(QLabel, "kpiValue_fps_avg")
    assert fps_value is not None
    assert "未采集" not in fps_value.text()

    charts = page.findChildren(LineChartWidget)
    titles = " ".join(chart.title() for chart in charts)
    for needle in ("FPS", "CPU", "内存", "温度"):
        assert needle in titles
    fps_chart = next(chart for chart in charts if "FPS" in chart.title())
    assert fps_chart.has_data()
    assert [line["value"] for line in fps_chart.reference_lines()][:2] == [60.0, 30.0]
    assert fps_chart.annotations()

    pies = page.findChildren(PieChartWidget)
    pie_titles = " ".join(pie.title() for pie in pies)
    for needle in ("CPU", "内存", "网络", "IO"):
        assert needle in pie_titles
    cpu_pie = next(pie for pie in pies if "CPU" in pie.title())
    assert cpu_pie.data()

    tables = page.findChildren(HotspotTable)
    assert tables
    hotspots = tables[0].hotspots()
    types = {item.get("type") for item in hotspots}
    assert "slow_frame" in types
    assert "jank" in types
    assert "thermal" in types
    assert "memory_growth" in types


def test_memory_report_shows_pss_kpis_snapshot_diff_and_composition(tmp_path, qtbot, page):
    page.set_report(memory_report(tmp_path))
    assert page.findChild(QWidget, "memoryKpiSection") is not None
    assert page.findChild(QWidget, "snapshotDiffSection") is not None
    assert page.findChild(QWidget, "hotspotSection") is not None
    assert page.findChild(QWidget, "evidenceSection") is not None
    assert page.findChild(QWidget, "performanceKpiSection") is None
    assert page.findChild(QWidget, "unifiedSyncSection") is None

    section = page.findChild(QWidget, "memoryKpiSection")
    text = _labels_text(section)
    for label in ("PSS", "Java", "Native", "Graphics", "Unity"):
        assert label in text
    assert "1300" in text or "1.3" in text

    diff_text = _labels_text(page.findChild(QWidget, "snapshotDiffSection"))
    assert "300" in diff_text or "增长" in diff_text
    assert page.findChildren(PieChartWidget)


def test_memory_report_missing_values_show_not_collected(tmp_path, page):
    page.set_report(memory_report(tmp_path, with_summaries=False))
    section = page.findChild(QWidget, "memoryKpiSection")
    assert section is not None
    assert "未采集" in _labels_text(section)
    assert page.findChild(QWidget, "snapshotDiffSection") is not None


def test_unity_report_shows_capture_kpis_event_pie_and_slow_events(tmp_path, qtbot, page):
    page.set_report(unity_report(tmp_path))
    assert page.findChild(QWidget, "unityKpiSection") is not None
    assert page.findChild(QWidget, "compositionSection") is not None
    assert page.findChild(QWidget, "unitySlowestSection") is not None
    assert page.findChild(QWidget, "screenshotSection") is not None
    assert page.findChild(QWidget, "evidenceSection") is not None
    assert page.findChild(QWidget, "performanceKpiSection") is None

    assert qtbot.wait_until(lambda: page.capture_detail.kind == "frame")
    qtbot.process()
    text = _labels_text(page.findChild(QWidget, "unityKpiSection"))
    for label in (
        "Draw Calls",
        "SetPass",
        "Triangles",
        "Vertices",
        "Render Passes",
        "Shaders",
        "Textures",
        "Render Targets",
    ):
        assert label in text
    assert "6" in text
    assert "未采集" in text  # Triangles is not present in the fixture.
    pies = page.findChildren(PieChartWidget)
    assert any(pie.data() for pie in pies)


def test_gpu_report_shows_capture_kpis_stage_composition_and_hotspots(tmp_path, qtbot, page):
    page.set_report(gpu_report(tmp_path))
    assert page.findChild(QWidget, "gpuKpiSection") is not None
    assert page.findChild(QWidget, "compositionSection") is not None
    assert page.findChild(QWidget, "hotspotSection") is not None
    assert page.findChild(QWidget, "evidenceSection") is not None
    assert page.findChild(QWidget, "performanceKpiSection") is None

    assert qtbot.wait_until(lambda: page.capture_detail.kind == "gpu")
    qtbot.process()
    text = _labels_text(page.findChild(QWidget, "gpuKpiSection"))
    for label in (
        "GPU Frame Time",
        "Vertex",
        "Fragment",
        "Compute",
        "Bandwidth",
        "VRAM",
        "Overdraw",
        "Draw Count",
    ):
        assert label in text
    assert "0.025" in text or "25" in text
    assert "未采集" in text
    assert page.findChildren(PieChartWidget)
    assert page.findChild(HotspotTable) is not None


def test_unified_report_shows_sync_status_and_side_evidence(tmp_path, page):
    page.set_report(unified_report(tmp_path, sync_status="exact"))
    assert page.findChild(QWidget, "unifiedKpiSection") is not None
    assert page.findChild(QWidget, "unifiedSyncSection") is not None
    assert page.findChild(QWidget, "unrelatedEventsSection") is not None
    assert page.findChild(QWidget, "evidenceSection") is not None
    assert page.findChild(QWidget, "performanceKpiSection") is None

    text = _labels_text(page.findChild(QWidget, "unifiedKpiSection"))
    assert "424242" in text
    assert "7" in text
    sync_text = _labels_text(page.findChild(QWidget, "unifiedSyncSection"))
    assert "已严格校验" in sync_text or "exact" in sync_text
    assert "strict_single_step" in sync_text
    unrelated = page.findChild(QWidget, "unrelatedEventsSection")
    assert unrelated.findChild(QLabel, "unrelatedEventsLabel") is not None

    page.set_report(unified_report(tmp_path, sync_status="unverified"))
    sync_text = _labels_text(page.findChild(QWidget, "unifiedSyncSection"))
    assert "未严格校验" in sync_text or "unverified" in sync_text


def test_incomplete_report_shows_evidence_and_missing_reason_without_charts(tmp_path, page):
    report = ReportData(
        scene="broken",
        path=str(tmp_path / "broken"),
        metadata={},
        result={},
        logs={},
        captures=[],
        time_range={},
    )
    page.set_report(report)
    assert page.findChild(QWidget, "incompleteSection") is not None
    assert page.findChild(QWidget, "evidenceSection") is not None
    assert page.findChild(QWidget, "performanceKpiSection") is None
    assert page.findChild(QWidget, "hotspotSection") is None
    assert page.findChildren(LineChartWidget) == []
    assert page.findChildren(PieChartWidget) == []
    text = _labels_text(page.findChild(QWidget, "incompleteSection"))
    assert "不完整" in text or "未采集" in text
    assert page.findChild(QWidget, "reportOverviewSection") is not None


def test_performance_report_missing_data_shows_not_collected(tmp_path, page):
    report = performance_report(tmp_path, logs={})
    report.captures = []
    page.set_report(report)
    text = _kpi_text(page)
    assert text.count("未采集") >= 8
    fps_chart = next(
        chart
        for chart in page.findChildren(LineChartWidget)
        if "FPS" in chart.title()
    )
    assert not fps_chart.has_data()
    assert all(not pie.data() for pie in page.findChildren(PieChartWidget))
    assert "不完整" in _labels_text(page.findChild(QWidget, "reportOverviewSection"))


# -------------------------------------------------------- linkage behavior


def test_chart_and_hotspot_activation_updates_time_status_and_log(tmp_path, page):
    page.set_report(performance_report(tmp_path, _performance_logs(low_fps=True)))
    fps_chart = next(
        chart
        for chart in page.findChildren(LineChartWidget)
        if "FPS" in chart.title()
    )
    fps_chart.pointActivated.emit({"series": "FPS", "x": 1.0, "y": 22.0})
    assert page.current_time == pytest.approx(1.0)
    assert "1.0" in page.status_label.text() or "定位" in page.status_label.text()
    assert "定位" in page.log_panel.text()

    page._on_chart_point_activated({"series": "FPS", "x": 0.5, "y": 60.0})
    assert page.current_time == pytest.approx(0.5)
    assert "0.5" in page.status_label.text()

    page._on_hotspot_activated(
        {
            "time": 1.0,
            "type": "slow_frame",
            "label": "低帧率帧",
            "value": 22.0,
            "unit": "fps",
            "risk": "critical",
        }
    )
    assert page.current_time == pytest.approx(1.0)
    assert (
        "低帧率帧" in page.status_label.text()
        or "定位" in page.status_label.text()
    )
    assert "低帧率帧" in page.log_panel.text()


def test_evidence_button_opens_resolved_scene_file(tmp_path, monkeypatch):
    # Ensure relative evidence paths are resolved against the scene directory,
    # never the process working directory.
    scene = "scene_perf"
    scene_dir = tmp_path / scene
    scene_dir.mkdir(parents=True)
    (scene_dir / "cpu_app.log").write_text("10:00:00=1\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    report = performance_report(tmp_path)
    opened = []
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service, path_opener=opened.append)
    try:
        page.set_report(report)
        panel = page.findChild(ReportEvidencePanel)
        assert panel is not None
        enabled = [button for button in panel.buttons() if button.isEnabled()]
        assert enabled
        target = next(
            (
                button
                for button in enabled
                if "cpu_app.log" in button.toolTip()
            ),
            None,
        )
        assert target is not None, [button.toolTip() for button in enabled]
        target.click()
        assert opened
        assert Path(opened[0]).name == "cpu_app.log"
        assert Path(opened[0]).parent.resolve() == scene_dir.resolve()
        assert (
            "证据" in page.status_label.text()
            or "打开" in page.status_label.text()
        )
    finally:
        page.close()


def test_existing_detail_features_survive_presentation_sections(tmp_path, qtbot):
    """Regression: analyze, export, logs and async capture detail still work."""
    report = unity_report(tmp_path)
    service = FakeReportService(tmp_path)
    service.documents["scene_unity"] = report
    page = ReportDetailPage(service)
    try:
        page.set_report(report)
        assert page.log_table.rowCount() == 0
        assert page.capture_list.count() == 1
        assert page.analyze_button.isEnabled()
        assert qtbot.wait_until(lambda: page.capture_detail.kind == "frame")
        assert page.capture_detail.tables["events"].rowCount() == 2

        destination = tmp_path / "out" / "scene_unity.html"
        page.export_html(str(destination))
        assert qtbot.wait_until(lambda: destination.is_file())
        assert page.findChild(QWidget, "performanceKpiSection") is None

        page.set_report(None)
        assert page.title_label.text() == "未加载报告"
        assert page.findChild(QWidget, "reportOverviewSection") is None
        assert page.findChildren(LineChartWidget) == []
    finally:
        page.close()

def test_report_detail_new_texts_translate_between_languages():
    from perfcattle.desktop import i18n

    try:
        i18n.set_language("en")
        cases = {
            "报告类型: 普通性能": "Report Type: Performance",
            "健康度: 警告": "Health: Warning",
            "完整度: 不完整": "Completeness: Incomplete",
            "证据与原始数据": "Evidence & Raw Data",
            "关键指标": "Key Metrics",
            "快照对比": "Snapshot Diff",
            "校验状态: 未严格校验": "Verification Status: Not strictly verified",
            "无法关联事件: x": "Unlinked events: x",
        }
        for source, expected in cases.items():
            assert i18n.translate_text(source) == expected
    finally:
        i18n.set_language("cn")
        assert i18n.translate_text("报告类型: 普通性能") == "报告类型: 普通性能"

def test_presentation_sections_follow_runtime_language_switch(tmp_path, qtbot, page):
    from perfcattle.desktop import i18n

    page.set_report(performance_report(tmp_path, _performance_logs(low_fps=True)))
    try:
        i18n.set_language("en")
        i18n.apply_language(page)
        text = _labels_text(page.findChild(QWidget, "reportOverviewSection"))
        assert "Report Type: Performance" in text
        assert "Key Metrics" in _labels_text(
            page.findChild(QWidget, "performanceKpiSection")
        )
        assert "Trends" in _labels_text(
            page.findChild(QWidget, "performanceTrendSection")
        )
        assert "Hotspots" in _labels_text(
            page.findChild(QWidget, "hotspotSection")
        )
    finally:
        i18n.set_language("cn")
        i18n.apply_language(page)
        text = _labels_text(page.findChild(QWidget, "reportOverviewSection"))
        assert "报告类型: 普通性能" in text
        assert "关键指标" in _labels_text(
            page.findChild(QWidget, "performanceKpiSection")
        )

