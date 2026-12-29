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
from perfcattle.desktop.widgets.capture_detail import CaptureDetail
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

# ------------------------------------------------ task 4 review fix round 1


def _real_memory_report(tmp_path):
    from tests.snapshot_fixture import build_snapshot, make_snapshot_entries

    scene = "scene_mem_real"
    scene_dir = tmp_path / scene
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir(parents=True)
    captures = []
    for name, total_kb in (("mem_1.snap", 1000), ("mem_2.snap", 1300)):
        snapshot = unity_dir / name
        build_snapshot(str(snapshot), make_snapshot_entries())
        Path(str(snapshot) + ".pss.json").write_text(
            json.dumps(
                {
                    "total_kb": total_kb,
                    "parts_kb": {
                        "Java Heap": 100,
                        "Native Heap": 50,
                        "Graphics": 20,
                    },
                }
            ),
            encoding="utf-8",
        )
        # Real load_report() entries only carry name/size/kind.
        captures.append(
            {
                "name": name,
                "size": snapshot.stat().st_size,
                "kind": "memory",
            }
        )
    return ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "demo", "platform": "Android"},
        result={"model": "memory", "app": "demo", "platform": "Android"},
        logs={},
        captures=captures,
        time_range={},
    )


def test_real_memory_report_shape_prefetches_multi_snapshot_diff(tmp_path, qtbot):
    report = _real_memory_report(tmp_path)
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service)
    try:
        page.set_report(report)
        assert page.findChild(QWidget, "snapshotDiffSection") is not None
        assert qtbot.wait_until(
            lambda: "300" in _labels_text(
                page.findChild(QWidget, "snapshotDiffSection")
            )
        )
        diff_text = _labels_text(page.findChild(QWidget, "snapshotDiffSection"))
        assert "1300" in diff_text
        assert "未采集" not in diff_text
        assert page.kpi_values["pss_total"].text() == "1300 KB"
        hotspots = page.hotspot_table.hotspots()
        growth = next(
            item for item in hotspots if item.get("type") == "memory_growth"
        )
        assert growth.get("time") is None
        assert "snapshot #2" in growth.get("instance", "")
    finally:
        page.close()


def test_memory_metrics_uses_only_latest_snapshot_document():
    from perfcattle.desktop.series_data import memory_metrics

    report = {
        "captures": [
            {"kind": "memory", "name": "first.snap"},
            {"kind": "memory", "name": "second.snap"},
        ],
        "logs": {},
    }
    first_doc = {
        "pss": {"total_kb": 111, "parts_kb": {"Java Heap": 10}},
        "memory_stats": {"total_used_mb": 5},
        "native_allocations": {"count": 2},
    }
    stale = memory_metrics(report, {"first.snap": first_doc})
    stale_kpis = {item["key"]: item for item in stale["kpis"]}
    assert stale_kpis["pss_total"]["value"] is None
    assert stale_kpis["pss_total"]["status"] == "not_collected"
    assert stale_kpis["java"]["value"] is None
    assert stale["composition"] == []
    assert stale["diff"]["status"] == "not_collected"

    second_doc = {
        "pss": {"total_kb": 222, "parts_kb": {"Java Heap": 20}},
        "memory_stats": {"total_used_mb": 8},
        "native_allocations": {"count": 3},
    }
    fresh = memory_metrics(
        report, {"first.snap": first_doc, "second.snap": second_doc}
    )
    kpis = {item["key"]: item for item in fresh["kpis"]}
    assert kpis["pss_total"]["value"] == pytest.approx(222)
    assert kpis["unity_used"]["value"] == pytest.approx(8.0)
    assert kpis["java"]["value"] == pytest.approx(20)
    assert fresh["composition"] == [{"label": "Java Heap", "value": 20.0}]
    assert fresh["diff"]["status"] == "ok"


def test_evidence_log_mappings_and_path_sandbox(tmp_path, page):
    scene_dir = tmp_path / "scene_perf"
    scene_dir.mkdir(parents=True, exist_ok=True)
    for name in (
        "cpu0.log",
        "mem_java_heap.log",
        "thermal_gpu.log",
        "gpu_stats.log",
        "unity_stats.log",
        "initail_disk.log",
    ):
        (scene_dir / name).write_text("x", encoding="utf-8")
    report = performance_report(tmp_path)
    from perfcattle.report.presentation import ReportPresentation

    page.set_report(report)
    expected = {
        "cpu_core": "cpu0.log",
        "mem_detail": "mem_java_heap.log",
        "thermal": "thermal_gpu.log",
        "gpu_stats": "gpu_stats.log",
        "unity_stats": "unity_stats.log",
        "disk": "initail_disk.log",
    }
    for key, expected_path in expected.items():
        assert page._guess_evidence_path({"kind": "log", "name": key}) == expected_path
    assert page._guess_evidence_path({"kind": "log", "name": "unity_correlation"}) == ""

    presentation = ReportPresentation(
        report_type="performance",
        health="good",
        completeness={},
        kpis=[],
        charts={},
        compositions={},
        hotspots=[],
        evidence=[
            {"kind": "log", "name": "cpu_core", "status": "available"},
            {"kind": "log", "name": "mem_detail", "status": "available"},
            {"kind": "log", "name": "thermal", "status": "available"},
            {"kind": "log", "name": "disk", "status": "available"},
            {"kind": "log", "name": "unity_correlation", "status": "available"},
            {"kind": "log", "name": "unknown_stream", "status": "available"},
            {
                "kind": "log",
                "name": "escape",
                "path": "../../outside.log",
                "status": "available",
            },
        ],
        recommendations=[],
        summary="",
    )
    entries = {entry.get("name"): entry for entry in page._collect_evidence(presentation)}
    assert entries["cpu_core"]["path"] == "cpu0.log"
    assert entries["mem_detail"]["path"] == "mem_java_heap.log"
    assert entries["thermal"]["path"] == "thermal_gpu.log"
    assert entries["disk"]["path"] == "initail_disk.log"
    assert entries["unity_correlation"].get("available") is False
    assert not entries["unity_correlation"].get("path")
    assert entries["unknown_stream"].get("available") is False
    assert entries["escape"].get("available") is False
    assert not entries["escape"].get("path")

    # Rebuild evidence panel from the same presentation: unmapped entries are
    # disabled instead of remaining clickable without a path.
    page._build_presentation_sections(presentation)
    buttons = {button.text(): button for button in page.evidence_panel.buttons()}
    assert buttons["cpu_core"].isEnabled() is True
    assert buttons["mem_detail"].isEnabled() is True
    assert buttons["unity_correlation"].isEnabled() is False
    assert buttons["unknown_stream"].isEnabled() is False
    assert buttons["escape"].isEnabled() is False


def test_evidence_directory_uses_path_opener_and_file_fallback(tmp_path, monkeypatch):
    from perfcattle.desktop.pages import report_detail_page as detail_module

    scene_dir = tmp_path / "scene_perf"
    evidence_dir = scene_dir / "evidence_dir"
    evidence_dir.mkdir(parents=True)
    report = performance_report(tmp_path)
    opened = []
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service, path_opener=lambda path: opened.append(path) or None)
    try:
        page.set_report(report)
        page._on_evidence_activated(
            {"kind": "dir", "label": "dir", "path": "evidence_dir", "available": True}
        )
        assert opened == [str(evidence_dir)]
        assert "已打开证据" in page.status_label.text()

        # File opener returns False -> QDesktopServices false -> file_actions fallback
        # even when no folder_opener was injected.
        fallback_calls = []
        monkeypatch.setattr(
            detail_module,
            "open_in_file_manager",
            lambda path, opener=None: fallback_calls.append((path, opener)) or True,
        )
        monkeypatch.setattr(
            detail_module.QDesktopServices, "openUrl", lambda url: False
        )
        file_page = ReportDetailPage(
            FakeReportService(tmp_path), path_opener=lambda path: False
        )
        try:
            file_page.set_report(report)
            file_path = scene_dir / "cpu_app.log"
            file_path.write_text("x", encoding="utf-8")
            assert file_page._open_evidence_file(str(file_path)) is True
            assert fallback_calls == [(str(file_path), None)]
            # Outside paths cannot be opened through evidence activation.
            file_page._on_evidence_activated(
                {
                    "kind": "log",
                    "label": "outside",
                    "path": "../outside.log",
                    "available": True,
                }
            )
            assert "找不到证据文件" in file_page.status_label.text()
        finally:
            file_page.close()
    finally:
        page.close()


def test_format_value_units_snapshot_diff_and_incomplete_coverage(tmp_path, page):
    from perfcattle.desktop import i18n

    page.set_report(performance_report(tmp_path))
    assert page._format_value_text(0.8, "ratio") == "80%"
    assert page._format_value_text(8192, "B") == "8.00 KB"
    assert page._format_value_text(4, "个") == "4 个"
    assert page._format_value_text(float("nan"), "ms") == "未采集"
    assert page._format_value_text(float("inf"), "ratio") == "未采集"
    assert page._format_value_text(float("-inf"), "B") == "未采集"
    try:
        i18n.set_language("en")
        assert page._format_value_text(4, "个") == "4 items"
        assert page._format_value_text(True) == "Yes"
        assert page._format_value_text(False) == "No"
    finally:
        i18n.set_language("cn")

    positive = memory_report(tmp_path)
    page.set_report(positive)
    text = _labels_text(page.findChild(QWidget, "snapshotDiffSection"))
    assert "增长 +300 KB" in text
    assert "+增长" not in text and "(+增长" not in text

    negative = memory_report(tmp_path)
    negative.captures[0]["summary"]["total_pss_kb"] = 1300
    negative.captures[1]["summary"]["total_pss_kb"] = 1000
    page.set_report(negative)
    text = _labels_text(page.findChild(QWidget, "snapshotDiffSection"))
    assert "下降 -300 KB" in text
    assert "(-下降" not in text and "-下降" not in text

    bad = ReportData(
        scene="scene_bad_cov",
        path=str(tmp_path / "scene_bad_cov"),
        metadata={"app": "com.a", "platform": "Android"},
        result={"model": "normal", "app": "com.a", "platform": "Android"},
        logs={},
        captures=[],
        time_range={},
        presentation={
            "report_type": "incomplete",
            "health": "incomplete",
            "completeness": {"status": "incomplete", "coverage": "not-a-number"},
            "kpis": [],
            "charts": {},
            "compositions": {},
            "hotspots": [],
            "evidence": [],
            "recommendations": [],
            "summary": "不完整 · 无可读报告数据",
        },
    )
    page.set_report(bad)
    assert "未采集" in page.findChild(QLabel, "incompleteMissingLabel").text()


def test_english_mode_unified_incomplete_and_recommendations(tmp_path):
    from perfcattle.desktop import i18n
    from perfcattle.report.presentation import report_summary_text

    try:
        i18n.set_language("en")
        assert (
            i18n.translate_text(
                report_summary_text(
                    "performance", {"status": "incomplete"}, "incomplete"
                )
            )
            == "Performance · Data incomplete · Health: Incomplete"
        )
        service = FakeReportService(tmp_path)
        page = ReportDetailPage(service)
        try:
            page.set_report(unified_report(tmp_path, sync_status="exact"))
            sync_text = _labels_text(page.findChild(QWidget, "unifiedSyncSection"))
            assert "Verification Status: Strictly verified" in sync_text
            assert "Mode: strict_single_step" in sync_text
            assert (
                "Helper: Not collected · Not collected · step=Not collected"
                in sync_text
            )
            kpi_text = _labels_text(page.findChild(QWidget, "unifiedKpiSection"))
            assert "Captures" in kpi_text
            assert "Unity Events" in kpi_text
            assert "Verification Status" in kpi_text
            assert "Strictly verified" in kpi_text

            page.set_report(
                performance_report(tmp_path, _performance_logs(low_fps=True))
            )
            chart_titles = [chart.title() for chart in page.findChildren(LineChartWidget)]
            assert "CPU / GPU Usage (%)" in chart_titles
            assert not any("使用率" in title for title in chart_titles)
            overview = _labels_text(page.findChild(QWidget, "reportOverviewSection"))
            assert "Recommendations:" in overview
            assert "Jank detected; use slow-frame hotspots to locate stalls" in overview
            assert (
                "Thermal peak reached 52.0°C, check cooling or reduce load"
                in overview
            )
            assert "建议" not in overview and "温度峰值" not in overview

            page.set_report(
                ReportData(
                    scene="broken",
                    path=str(tmp_path / "broken"),
                    metadata={},
                    result={},
                    logs={},
                    captures=[],
                    time_range={},
                )
            )
            reason = _labels_text(page.findChild(QWidget, "incompleteSection"))
            assert (
                "Incomplete · Report has no readable data; check whether capture completed"
                in reason
            )
            assert "缺失" not in reason
        finally:
            page.close()
    finally:
        i18n.set_language("cn")


def test_capture_detail_seek_event_and_page_activation_linkage(tmp_path, qtbot):
    doc = {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "events": [
            {
                "index": 0,
                "name": "Clear",
                "type_name": "ClearAll",
                "timestamp_ns": 1_000_000_000,
                "detail": {},
            },
            {
                "index": 1,
                "name": "Draw",
                "type_name": "Mesh",
                "timestamp_ns": 3_000_000_000,
                "detail": {"draw_call_count": 1},
            },
        ],
    }
    detail = CaptureDetail()
    try:
        detail.set_document(doc)
        assert detail.seek_event(event_index=1) is True
        assert detail.current_event_index == 1
        assert detail.tables["events"].currentRow() == 1
        assert "1" in detail.position_label.text()
        assert detail.position_label.isHidden() is False

        # Event timestamps are device-domain; report-relative default time
        # matching must not silently match them.
        assert detail.seek_event(time=1.0) is False
        assert "未匹配事件" in detail.position_label.text()
        assert detail.seek_event(time=1.0, clock_domain="device") is True
        assert detail.current_event_index == 0
        assert detail.tables["events"].currentRow() == 0
        assert detail.seek_event(time=1.1, clock_domain="device") is False
        assert detail.seek_event(time=1.0, match_time=False) is False
        assert detail.select_event(event_index=999) is False
        assert detail.current_event_index == 999
        assert "未匹配事件" in detail.position_label.text()

        detail.clear()
        assert detail.current_event_index is None
        assert detail.current_time is None
        assert detail.position_label.isHidden() is True
    finally:
        detail.close()

    # Page activation before the capture finishes stores a pending seek and
    # applies it when the async capture document arrives.
    report = unity_report(tmp_path)
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service)
    try:
        page.set_report(report)
        page._on_hotspot_activated(
            {"event_index": 1, "label": "Render Opaques", "type": "event"}
        )
        assert qtbot.wait_until(lambda: page.capture_detail.kind == "frame")
        qtbot.process()
        assert page.capture_detail.current_event_index == 1
        assert page.capture_detail.tables["events"].currentRow() == 1

        page._on_chart_point_activated({"series": "FPS", "x": 0.5, "y": 60.0})
        assert page.current_time == pytest.approx(0.5)
        assert page.capture_detail.current_time == pytest.approx(0.5)
        # Frame events have no report-relative timestamps; do not claim the
        # capture event was located.
        assert "未匹配抓取事件" in page.status_label.text()
        assert "已定位" not in page.status_label.text()
    finally:
        page.close()


def test_frame_time_fallback_title_and_series_data_minor_fixes(tmp_path, page):
    from perfcattle.desktop.series_data import _event_time_ms, gpu_capture_metrics

    page.set_report(performance_report(tmp_path))
    titles = [chart.title() for chart in page.findChildren(LineChartWidget)]
    assert "CPU / GPU 使用率 (%)" in titles
    assert not any("帧耗时" in title for title in titles)

    assert _event_time_ms({"detail": {"duration_ms": 12.5}}) == pytest.approx(12.5)
    assert _event_time_ms(
        {"details": {"gpu_time_ns": 2_000_000}}
    ) == pytest.approx(2.0)

    report = {"captures": [{"kind": "gpu", "name": "cap"}], "logs": {}}
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "frame": {"index": 0, "begin_ns": 0, "end_ns": 1000},
        "resources": [],
        "events": [
            {
                "index": 0,
                "kind": "draw",
                "name": "Draw",
                "timestamp_ns": 1,
                "details": {"index_count": 3},
            }
        ],
        "warnings": [],
        "complete": True,
    }
    data = gpu_capture_metrics(report, {"cap": doc})
    kpis = {item["key"]: item for item in data["kpis"]}
    assert kpis["vertex"]["value"] is None
    assert kpis["vertex"]["status"] == "not_collected"

    doc_bytes = dict(doc, gpu_mem_bytes=2 * 1024 * 1024)
    kpis_bytes = {
        item["key"]: item
        for item in gpu_capture_metrics(report, {"cap": doc_bytes})["kpis"]
    }
    assert kpis_bytes["vram"]["value"] == pytest.approx(2.0)
    assert kpis_bytes["vram"]["unit"] == "MB"

# ------------------------------------------------ task 4 review fix round 2


def _gpu_seek_document():
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {"vendor_id": 1, "device_id": 2, "description": "GPU"},
        "frame": {"index": 1, "begin_ns": 1000, "end_ns": 26000},
        "resources": [
            {"id": 1, "kind": "texture2d", "name": "albedo", "width": 4, "height": 4, "format": "R8G8B8A8_UNORM", "length": 0}
        ],
        "events": [
            {
                "index": 0,
                "kind": "clear",
                "name": "Clear",
                "timestamp_ns": 2_000_000_000,
                "details": {},
            },
            {
                "index": 1,
                "kind": "draw",
                "name": "DrawIndexed",
                "timestamp_ns": 3_000_000_000,
                "details": {"index_count": 36, "vertex_count": 24, "instance_count": 1},
            },
        ],
        "warnings": [],
        "complete": True,
    }


def test_gpu_seek_clock_domain_tolerance_and_inner_event_tab():
    detail = CaptureDetail()
    try:
        detail.set_document(_gpu_seek_document(), kind="gpu")
        assert detail.kind == "gpu"
        # Default report-clock time cannot match device timestamp_ns.
        assert detail.seek_event(time=3.0) is False
        assert detail.gpu_detail.events_table.currentRow() == -1
        assert "未匹配事件" in detail.position_label.text()

        # Explicit device-domain match within tight tolerance selects the row.
        assert detail.seek_event(time=3.02, clock_domain="device", match_time=True) is True
        assert detail.current_event_index == 1
        assert detail.gpu_detail.events_table.currentRow() == 1
        # Device aliases such as "gpu" map to the device clock domain.
        assert detail.seek_event(time=3.0, clock_domain="gpu") is True
        assert detail.gpu_detail.events_table.currentRow() == 1

        # Too far from any device timestamp remains unmatched.
        assert detail.seek_event(time=3.5, clock_domain="device") is False
        assert "未匹配事件" in detail.position_label.text()

        # Event-row selection must switch the inner GPU detail tab to Events.
        detail.gpu_detail.tabs.setCurrentIndex(1)
        assert detail.seek_event(event_index=1) is True
        assert detail.gpu_detail.tabs.currentIndex() == 0
        assert detail.gpu_detail.events_table.currentRow() == 1
    finally:
        detail.close()


def test_unified_seek_side_targeting_and_approximate_note(tmp_path):
    from tests.test_unified_capture_desktop import _unified_scene

    report, name = _unified_scene(tmp_path)
    detail = CaptureDetail()
    try:
        detail.set_capture(report, name)
        assert detail.kind == "unified"
        assert detail.unified_unity_detail is not None
        assert detail.unified_gpu_detail is not None

        assert detail.seek_event(event_index=1, side="gpu") is True
        assert detail.unified_gpu_detail.current_event_index == 1
        assert detail.unified_unity_detail.current_event_index is None
        assert detail.tabs.currentWidget() is detail.unified_gpu_detail
        assert "GPU 侧" in detail.position_label.text()

        assert detail.seek_event(event_index=1, side="unity") is True
        assert detail.unified_unity_detail.current_event_index == 1
        assert detail.tabs.currentWidget() is detail.unified_unity_detail
        assert "Unity 侧" in detail.position_label.text()

        # Without explicit side both sides match by index -> approximate note,
        # not a false verified per-event correlation.
        assert detail.seek_event(event_index=1) is True
        assert detail.unified_unity_detail.current_event_index == 1
        assert detail.unified_gpu_detail.current_event_index == 1
        assert "按序号近似定位" in detail.position_label.text()

        # Cleared/inactive side is skipped; a single-side hit is labeled Unity.
        detail.unified_gpu_detail.clear()
        assert detail.seek_event(event_index=3) is True
        assert detail.unified_unity_detail.current_event_index == 3
        assert detail.tabs.currentWidget() is detail.unified_unity_detail
        assert "Unity 侧" in detail.position_label.text()
        assert "按序号近似定位" not in detail.position_label.text()
    finally:
        detail.close()


def test_pending_capture_seek_cleared_on_capture_failure(tmp_path, qtbot):
    report = unity_report(tmp_path)
    report.captures = [{"kind": "frame", "name": "missing.json", "size": 1}]
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service)
    try:
        page.set_report(report)
        page._on_hotspot_activated(
            {"event_index": 1, "label": "event", "type": "event"}
        )
        assert page._pending_capture_seek is not None
        assert page._pending_capture_seek.get("capture_name") == "missing.json"
        assert qtbot.wait_until(lambda: bool(page.capture_detail.error))
        assert page._pending_capture_seek is None
    finally:
        page.close()


def test_capture_preview_unified_refs_and_gpu_counters_scene_sandbox(tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    from perfcattle.desktop.series_data import (
        gpu_capture_metrics,
        unified_capture_metrics,
    )

    scene_dir = tmp_path / "scene"
    (scene_dir / "unity").mkdir(parents=True)
    outside_image = tmp_path / "outside.png"
    image = QImage(4, 4, QImage.Format_ARGB32)
    image.fill(Qt.red)
    assert image.save(str(outside_image))
    report = ReportData(
        scene="scene",
        path=str(scene_dir),
        metadata={},
        result={},
        logs={},
        captures=[],
        time_range={},
    )

    frame_doc = {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "events": [
            {
                "index": 0,
                "name": "Clear",
                "type_name": "ClearAll",
                "detail": {},
            }
        ],
        "preview": {"file": "../outside.png", "width": 4, "height": 4},
    }
    detail = CaptureDetail()
    try:
        detail.set_document(
            frame_doc,
            kind="frame",
            report=report,
            name="frame.frame-debugger.json",
        )
        assert detail.preview_label.isHidden() is True

        bad_unified = {
            "format": "perfcattle-unified-frame",
            "sync": {"status": "exact", "mode": "strict_single_step"},
            "unity": {"json": "../outside_unity.json"},
            "gpu": {"capture_json": "../outside_gpu.json"},
        }
        detail.set_document(
            bad_unified,
            kind="unified",
            report=report,
            name="unified_frame_tok.json",
        )
        assert detail.error
        assert detail.tables == {}
    finally:
        detail.close()

    # GPU counters derived from capture_paths must remain inside scene_dir.
    cap_dir = scene_dir / "gpu" / "cap"
    cap_dir.mkdir(parents=True)
    capture_json = cap_dir / "capture.json"
    capture_json.write_text(json.dumps(_gpu_seek_document()), encoding="utf-8")
    (cap_dir / "gpu_counters.json").write_text(
        json.dumps({"gpu_overdraw": 2.5}), encoding="utf-8"
    )
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_capture = outside_dir / "capture.json"
    outside_capture.write_text("{}", encoding="utf-8")
    (outside_dir / "gpu_counters.json").write_text(
        json.dumps({"gpu_overdraw": 9.9}), encoding="utf-8"
    )
    gpu_report = {
        "captures": [{"kind": "gpu", "name": "cap"}],
        "logs": {},
    }
    gpu_doc = _gpu_seek_document()
    inside_kpis = {
        item["key"]: item
        for item in gpu_capture_metrics(
            gpu_report,
            {"cap": gpu_doc},
            scene_dir=str(scene_dir),
            capture_paths={"cap": str(capture_json)},
        )["kpis"]
    }
    assert inside_kpis["overdraw"]["value"] == pytest.approx(2.5)
    outside_report = {"captures": [{"kind": "gpu", "name": "cap2"}], "logs": {}}
    outside_kpis = {
        item["key"]: item
        for item in gpu_capture_metrics(
            outside_report,
            {"cap2": gpu_doc},
            scene_dir=str(scene_dir),
            capture_paths={"cap2": str(outside_capture)},
        )["kpis"]
    }
    assert outside_kpis["overdraw"]["value"] is None

    # Unified side evidence refs escaping the scene are dropped.
    unified_doc = {
        "format": "perfcattle-unified-frame",
        "sync": {"status": "exact", "mode": "strict_single_step"},
        "unity": {"json": "../outside_unity.json"},
        "gpu": {"capture_json": "../outside_gpu.json"},
    }
    unified_data = unified_capture_metrics(
        {"captures": [{"kind": "unified", "name": "unified.json"}], "logs": {}},
        {"unified.json": unified_doc},
        scene_dir=str(scene_dir),
    )
    assert unified_data["evidence"] == []




# ------------------------------------------------ final review fixes (task 8)


def _trend_logs_with_frame_time():
    logs = _performance_logs(low_fps=True)
    logs.setdefault("unity_stats", {}).setdefault("charts", {})[
        "cpu_frame_ms"
    ] = [
        {"x": 0.0, "y": 16.0},
        {"x": 1.0, "y": 33.0},
    ]
    logs["unity_stats"]["charts"]["render_frame_ms"] = [
        {"x": 0.0, "y": 18.0},
        {"x": 1.0, "y": 35.0},
    ]
    return logs


def test_trend_annotations_match_each_chart_axis_dimension(tmp_path, page):
    page.set_report(
        performance_report(tmp_path, _trend_logs_with_frame_time())
    )
    charts = page.chart_widgets

    fps_chart = charts["fps"]
    fps_values = {
        y for _name, points in fps_chart.series() for _x, y in points
    }
    fps_annotations = fps_chart.annotations()
    assert any(item.get("type") == "slow_frame" for item in fps_annotations)
    # Jank is a count, not an FPS value; it must never be plotted on FPS axis.
    assert all(item.get("type") != "jank" for item in fps_annotations)
    for item in fps_annotations:
        assert item["y"] in fps_values

    jank_chart = charts["jank"]
    jank_values = {
        y for _name, points in jank_chart.series() for _x, y in points
    }
    jank_annotations = jank_chart.annotations()
    assert any(item.get("type") == "jank" for item in jank_annotations)
    for item in jank_annotations:
        assert item["y"] in jank_values

    frame_chart = charts["frame_time"]
    frame_values = {
        y for _name, points in frame_chart.series() for _x, y in points
    }
    frame_annotations = frame_chart.annotations()
    assert frame_annotations
    for item in frame_annotations:
        assert item["y"] in frame_values
        assert item["y"] != pytest.approx(22.0)  # slow-frame FPS value

    memory_chart = charts["memory"]
    memory_values = {
        y for _name, points in memory_chart.series() for _x, y in points
    }
    memory_annotations = memory_chart.annotations()
    assert any(
        item.get("type") == "memory_growth" for item in memory_annotations
    )
    growth = next(
        item
        for item in memory_annotations
        if item.get("type") == "memory_growth"
    )
    # Must use total memory (140 MB) at that time, not the +40 MB delta.
    assert growth["y"] == pytest.approx(140.0)
    assert growth["y"] in memory_values



def _unity_multi_capture_report(tmp_path):
    scene = "scene_unity_multi"
    scene_dir = tmp_path / scene
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir(parents=True)
    first = {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "setpass_calls": 1,
        "details_complete": True,
        "events": [
            {
                "index": 0,
                "name": "First Event",
                "type": 14,
                "type_name": "Mesh",
                "detail": {
                    "draw_call_count": 2,
                    "vertex_count": 120,
                    "index_count": 180,
                    "instance_count": 1,
                    "render_target": {"width": 1280, "height": 720, "format": 1},
                    "render_target_name": "Backbuffer",
                    "real_shader_name": "Unlit/Color",
                    "pass_name": "ForwardBase",
                },
            }
        ],
    }
    second = {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "setpass_calls": 3,
        "details_complete": True,
        "events": [
            {
                "index": 0,
                "name": "Second Big Event",
                "type": 14,
                "type_name": "Mesh",
                "detail": {
                    "draw_call_count": 9,
                    "vertex_count": 999,
                    "index_count": 1998,
                    "instance_count": 2,
                    "render_target": {"width": 1280, "height": 720, "format": 1},
                    "render_target_name": "Backbuffer",
                    "real_shader_name": "Unlit/Other",
                    "pass_name": "ForwardBase",
                },
            }
        ],
    }
    (unity_dir / "first.frame-debugger.json").write_text(
        json.dumps(first), encoding="utf-8"
    )
    (unity_dir / "second.frame-debugger.json").write_text(
        json.dumps(second), encoding="utf-8"
    )
    return ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "com.demo.game", "platform": "Android"},
        result={"model": "unity", "app": "com.demo.game", "platform": "Android"},
        logs={},
        captures=[
            {"kind": "frame", "name": "first.frame-debugger.json", "size": 1024},
            {"kind": "frame", "name": "second.frame-debugger.json", "size": 2048},
        ],
        time_range={"min": 0.0, "max": 0.0},
    )


def test_capture_metrics_honor_selected_capture_name(tmp_path):
    from perfcattle.desktop.series_data import (
        gpu_capture_metrics,
        unified_capture_metrics,
        unity_capture_metrics,
    )

    unity = _unity_multi_capture_report(tmp_path)
    first_doc = {
        "format": "perfcattle-frame-debugger",
        "events": [
            {
                "index": 0,
                "name": "First Event",
                "type_name": "Mesh",
                "detail": {"draw_call_count": 2, "vertex_count": 120},
            }
        ],
    }
    second_doc = {
        "format": "perfcattle-frame-debugger",
        "events": [
            {
                "index": 0,
                "name": "Second Big Event",
                "type_name": "Mesh",
                "detail": {"draw_call_count": 9, "vertex_count": 999},
            }
        ],
    }
    docs = {
        "first.frame-debugger.json": first_doc,
        "second.frame-debugger.json": second_doc,
    }
    selected = unity_capture_metrics(
        unity, docs, selected_name="second.frame-debugger.json"
    )
    assert selected["entry"]["name"] == "second.frame-debugger.json"
    assert selected["slow_events"][0]["name"] == "Second Big Event"
    selected_kpis = {item["key"]: item for item in selected["kpis"]}
    assert selected_kpis["vertices"]["value"] == 999
    fallback = unity_capture_metrics(unity, docs)
    assert fallback["entry"]["name"] == "first.frame-debugger.json"

    gpu_report = {
        "captures": [
            {"kind": "gpu", "name": "cap_one"},
            {"kind": "gpu", "name": "cap_two"},
        ],
        "logs": {},
    }
    gpu_doc_one = _gpu_seek_document()
    gpu_doc_two = _gpu_seek_document()
    gpu_doc_two["frame"] = {"index": 2, "begin_ns": 0, "end_ns": 50_000_000}
    gpu_doc_two["events"][1]["name"] = "SecondDraw"
    gpu_docs = {"cap_one": gpu_doc_one, "cap_two": gpu_doc_two}
    gpu_selected = gpu_capture_metrics(
        gpu_report, gpu_docs, selected_name="cap_two"
    )
    assert gpu_selected["entry"]["name"] == "cap_two"
    gpu_kpis = {item["key"]: item for item in gpu_selected["kpis"]}
    assert gpu_kpis["gpu_frame_time"]["value"] == pytest.approx(50.0)
    assert gpu_selected["document"]["events"][1]["name"] == "SecondDraw"
    gpu_fallback = gpu_capture_metrics(gpu_report, gpu_docs)
    assert gpu_fallback["entry"]["name"] == "cap_one"
    assert gpu_fallback["document"]["events"][1]["name"] == "DrawIndexed"

    unified_report_obj = {
        "captures": [
            {"kind": "unified", "name": "u_one.json"},
            {"kind": "unified", "name": "u_two.json"},
        ],
        "logs": {},
    }
    u_one = {
        "format": "perfcattle-unified-frame",
        "sync": {
            "status": "exact",
            "mode": "strict_single_step",
            "unity": {"frame_hash": 111, "event_count": 1},
            "gpu": {"frame_index": 1, "event_count": 1},
        },
    }
    u_two = {
        "format": "perfcattle-unified-frame",
        "sync": {
            "status": "unverified",
            "mode": "normal_trigger_window",
            "unity": {"frame_hash": 222, "event_count": 2},
            "gpu": {"frame_index": 2, "event_count": 2},
        },
    }
    unified_selected = unified_capture_metrics(
        unified_report_obj,
        {"u_one.json": u_one, "u_two.json": u_two},
        selected_name="u_two.json",
    )
    assert unified_selected["entry"]["name"] == "u_two.json"
    assert unified_selected["sync"]["status"] == "unverified"
    assert unified_selected["sync"]["frame_hash"] == 222



def _table_text(page):
    from PySide6.QtWidgets import QTableWidget

    table = page.findChild(QTableWidget, "unitySlowestTable")
    assert table is not None
    values = []
    for row in range(table.rowCount()):
        for column in range(table.columnCount()):
            item = table.item(row, column)
            if item is not None:
                values.append(item.text())
    return " ".join(values)


def test_switching_selected_capture_rebuilds_detail_sections(tmp_path, qtbot):
    report = _unity_multi_capture_report(tmp_path)
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service)
    try:
        page.set_report(report)
        assert qtbot.wait_until(
            lambda: page.current_capture_name == "first.frame-debugger.json"
            and page.capture_detail.kind == "frame"
            and "First Event" in _table_text(page)
        )
        assert page._select_capture("second.frame-debugger.json") is True
        assert qtbot.wait_until(
            lambda: page.current_capture_name == "second.frame-debugger.json"
            and "Second Big Event" in _table_text(page)
        )
        kpi_text = _labels_text(page.findChild(QWidget, "unityKpiSection"))
        assert "9" in kpi_text
        assert "999" in _table_text(page)
    finally:
        page.close()


def test_seek_capture_does_not_retry_internal_type_errors(tmp_path, monkeypatch):
    page = ReportDetailPage(FakeReportService(tmp_path))
    try:
        calls = []

        def seek_event(event_index=None, time=None, **kwargs):
            calls.append((event_index, time, kwargs))
            raise TypeError("internal seek failure")

        page.capture_detail.kind = "gpu"
        monkeypatch.setattr(page.capture_detail, "seek_event", seek_event)
        assert (
            page._seek_capture(event_index=1, time=1.0, side="gpu") is False
        )
        assert len(calls) == 1
    finally:
        page.close()


def test_memory_prefetch_refreshes_sections_once_per_batch(tmp_path, qtbot):
    report = memory_report(tmp_path)
    page = ReportDetailPage(FakeReportService(tmp_path))
    try:
        page.set_report(report)
        assert qtbot.wait_until(lambda: not page._workers)
        qtbot.process()
        count = {"value": 0}
        original = page._build_presentation_sections

        def tracked(presentation):
            count["value"] += 1
            return original(presentation)

        page._build_presentation_sections = tracked
        token = page._prefetch_seq
        page._on_memory_prefetch_result(
            (token, "memory_first.snap", True, ("memory", {"pss": {"total_kb": 10}}, ""))
        )
        page._on_memory_prefetch_result(
            (token, "memory_second.snap", True, ("memory", {"pss": {"total_kb": 20}}, ""))
        )
        assert count["value"] == 0
        qtbot.process()
        assert count["value"] == 1
    finally:
        page.close()


def test_capture_switch_failure_clears_stale_capture_sections(tmp_path, qtbot):
    report = _unity_multi_capture_report(tmp_path)
    report.captures = [
        {"kind": "frame", "name": "first.frame-debugger.json", "size": 1024},
        {"kind": "frame", "name": "missing.frame-debugger.json", "size": 1},
    ]
    page = ReportDetailPage(FakeReportService(tmp_path))
    try:
        page.set_report(report)
        assert qtbot.wait_until(
            lambda: page.current_capture_name == "first.frame-debugger.json"
            and page.capture_detail.kind == "frame"
            and "First Event" in _table_text(page)
        )
        assert page._select_capture("missing.frame-debugger.json") is True
        assert qtbot.wait_until(
            lambda: page.current_capture_name == "missing.frame-debugger.json"
            and bool(page.capture_detail.error)
            and "First Event" not in _table_text(page)
        )
    finally:
        page.close()
