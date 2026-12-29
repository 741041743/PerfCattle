"""Desktop report, analysis, compare, settings, and capture-detail tests.

All tests run headless with Qt's ``offscreen`` platform plugin so no display
server or real device is required.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QThreadPool, Qt, Signal
from PySide6.QtGui import QImage
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QLabel, QTableWidget, QWidget

from perfcattle.application import (
    EventBus,
    PerfCattleService,
    ReportData,
    ReportInfo,
)
from perfcattle.application.service import build_html_summary
from perfcattle.core.selection_cache import ApmSelectionCache
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop.pages.analysis_page import AnalysisPage
from perfcattle.desktop.pages.compare_page import ComparePage
from perfcattle.desktop.pages.report_detail_page import ReportDetailPage
from perfcattle.desktop.pages.reports_page import ReportsPage
from perfcattle.desktop.pages.settings_page import SettingsPage
from perfcattle.desktop.widgets.capture_detail import CaptureDetail
from perfcattle.desktop.widgets.charts import LineChartWidget
from perfcattle.desktop.widgets.report_table import ReportTable
from perfcattle.desktop.series_data import (
    extract_metric,
    log_point_counts,
    log_tree,
    series_stats,
)
from perfcattle.report.manager import ReportStore
from tests.snapshot_fixture import build_snapshot, make_snapshot_entries


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(predicate, timeout=4.0):
    """Spin the Qt event loop until ``predicate()`` is true (or timeout)."""
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while True:
        app.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


def _process_events(count=20):
    app = QApplication.instance()
    for _ in range(count):
        app.processEvents()
        time.sleep(0.002)


# ------------------------------------------------------------------ fixtures


def _detail(**overrides):
    detail = {
        "render_target_name": "Backbuffer",
        "original_shader_name": "Hidden/Internal-Colored",
        "real_shader_name": "Unlit/Color",
        "pass_light_mode": "ForwardBase",
        "pass_name": "Forward",
        "draw_call_count": 4,
        "vertex_count": 24,
        "index_count": 36,
        "instance_count": 1,
        "render_target": {
            "width": 1280,
            "height": 720,
            "format": 1,
            "dimension": 2,
            "load_action": 1,
            "store_action": 1,
        },
        "render_target_count": 1,
        "render_target_has_depth_texture": True,
        "render_target_memoryless": False,
        "render_target_is_back_buffer": True,
        "shader_info": {
            "keywords": [{"name": "LIGHTING_ON"}],
            "floats": [{"name": "_Time"}],
            "ints": [{"name": "_Layer"}],
            "vectors": [{"name": "_Color"}],
            "matrices": [{"name": "_World"}],
            "textures": [{"name": "_MainTex", "texture_name": "atlas_albedo"}],
        },
        "mesh": {
            "name": "Cube",
            "vertex_count": 24,
            "bounds": {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
            "submesh_count": 1,
            "submeshes": [{"index_count": 36, "first_index": 0}],
        },
    }
    detail.update(overrides)
    return detail


def _frame_document(preview_file=None):
    empty_detail = _detail(
        real_shader_name="",
        original_shader_name="",
        pass_name="",
        pass_light_mode="",
        draw_call_count=0,
        vertex_count=0,
        index_count=0,
        instance_count=0,
        mesh={"name": "", "vertex_count": 0},
        shader_info={"keywords": [], "textures": []},
    )
    shadow_detail = _detail(
        render_target_name="RT_Shadow",
        real_shader_name="Shadow/Caster",
        original_shader_name="Shadow/Caster",
        pass_name="ShadowCaster",
        draw_call_count=1,
        vertex_count=12,
        index_count=18,
        instance_count=1,
        render_target={
            "width": 1024,
            "height": 1024,
            "format": 2,
            "dimension": 2,
            "load_action": 1,
            "store_action": 1,
        },
        render_target_is_back_buffer=False,
        shader_info={"keywords": [], "textures": []},
        mesh={
            "name": "ShadowMesh",
            "vertex_count": 12,
            "bounds": {"min": [0.0, 0.0, 0.0], "max": [2.0, 2.0, 2.0]},
            "submesh_count": 1,
            "submeshes": [{"index_count": 18, "first_index": 0}],
        },
    )
    events = [
        {
            "index": 0,
            "name": "Clear (color+Z)",
            "type": 7,
            "type_name": "ClearAll",
            "detail": empty_detail,
        },
        {
            "index": 1,
            "name": "Render Opaques",
            "type": 14,
            "type_name": "Mesh",
            "detail": _detail(draw_call_count=6),
        },
        {
            "index": 2,
            "name": "SetRenderTarget",
            "type": 8,
            "type_name": "SetRenderTarget",
            "detail": dict(
                empty_detail,
                render_target_name="RT_Shadow",
                render_target={
                    "width": 1024,
                    "height": 1024,
                    "format": 2,
                    "dimension": 2,
                    "load_action": 1,
                    "store_action": 1,
                },
                render_target_is_back_buffer=False,
            ),
        },
        {
            "index": 3,
            "name": "Render Shadows",
            "type": 27,
            "type_name": "SRPBatch",
            "detail": shadow_detail,
        },
    ]
    document = {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "product_name": "Demo Game",
        "unity_version": "2022.3.42f1",
        "captured_at": "2026-01-01T10:00:00",
        "details_complete": True,
        "setpass_calls": 5,
        "events": events,
    }
    if preview_file:
        document["preview"] = {
            "file": preview_file,
            "width": 4,
            "height": 4,
            "event_index": 1,
        }
    return document


def _write_result(scene_dir, scene, app="com.demo.game", platform="Android"):
    scene_dir.mkdir(parents=True, exist_ok=True)
    result = {
        "app": app,
        "platform": platform,
        "model": "normal",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
        "cores": 2,
    }
    (scene_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False), encoding="utf-8"
    )
    return result


def _write_logs(scene_dir):
    (scene_dir / "cpu_app.log").write_text(
        "10:00:01=10\n10:00:02=20\n10:00:03=30\n", encoding="utf-8"
    )
    (scene_dir / "cpu_sys.log").write_text(
        "10:00:01=30\n10:00:02=40\n10:00:03=50\n", encoding="utf-8"
    )
    (scene_dir / "mem_total.log").write_text(
        "10:00:01=100\n10:00:02=120\n", encoding="utf-8"
    )
    (scene_dir / "mem_swap.log").write_text("10:00:01=5\n", encoding="utf-8")
    (scene_dir / "fps.log").write_text(
        "10:00:01=60\n10:00:02=59\n", encoding="utf-8"
    )
    (scene_dir / "jank.log").write_text("10:00:01=0\n10:00:02=1\n", encoding="utf-8")
    (scene_dir / "gpu.log").write_text(
        "10:00:01=40.0\n10:00:02=44.5\n", encoding="utf-8"
    )
    (scene_dir / "battery_level.log").write_text("10:00:01=90\n", encoding="utf-8")
    (scene_dir / "battery_tem.log").write_text("10:00:01=31.5\n", encoding="utf-8")
    (scene_dir / "upflow.log").write_text("10:00:01=1024\n", encoding="utf-8")
    (scene_dir / "downflow.log").write_text("10:00:01=2048\n", encoding="utf-8")
    (scene_dir / "file_read.log").write_text("10:00:01=1024\n", encoding="utf-8")
    (scene_dir / "file_write.log").write_text("10:00:01=2048\n", encoding="utf-8")
    (scene_dir / "disk_used.log").write_text("10:00:01=1000\n", encoding="utf-8")
    (scene_dir / "disk_free.log").write_text("10:00:01=2000\n", encoding="utf-8")
    (scene_dir / "thermal_cpu.log").write_text("10:00:01=45\n", encoding="utf-8")


def _make_frame_report(tmp_path, scene="scene_a", preview=False):
    scene_dir = tmp_path / scene
    _write_result(scene_dir, scene)
    _write_logs(scene_dir)
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir()
    preview_file = None
    if preview:
        preview_file = "preview.png"
        image = QImage(4, 4, QImage.Format_ARGB32)
        image.fill(Qt.red)
        assert image.save(str(unity_dir / preview_file))
    document = _frame_document(preview_file=preview_file)
    (unity_dir / "frame.frame-debugger.json").write_text(
        json.dumps(document), encoding="utf-8"
    )
    return scene_dir


def _synthetic_logs():
    return {
        "cpu": {
            "cpuAppData": [
                {"x": 0.0, "y": 10.0},
                {"x": 1.0, "y": 20.0},
                {"x": 2.0, "y": 30.0},
            ],
            "cpuSysData": [{"x": 0.0, "y": 30.0}, {"x": 1.0, "y": 40.0}],
        },
        "mem": {
            "memTotalData": [{"x": 0.0, "y": 100.0}, {"x": 1.0, "y": 120.0}],
            "memSwapData": [],
        },
        "mem_detail": {
            "memory_detail": {"java_heap": [{"x": 0.0, "y": 50.0}]}
        },
        "thermal": {
            "thermal": {"CPU": [{"x": 0.0, "y": 45.0}, {"x": 1.0, "y": 46.0}]}
        },
        "battery": {
            "batteryLevel": [{"x": 0.0, "y": 90.0}],
            "batteryTem": [{"x": 0.0, "y": 31.5}],
        },
        "flow": {
            "upFlow": [{"x": 0.0, "y": 5.0}],
            "downFlow": [{"x": 0.0, "y": 8.0}],
        },
        "file_io": {"read": [{"x": 0.0, "y": 10.0}], "write": [{"x": 0.0, "y": 20.0}]},
        "fps": {
            "fps": [{"x": 0.0, "y": 60.0}, {"x": 1.0, "y": 59.0}],
            "jank": [{"x": 0.0, "y": 0.0}, {"x": 1.0, "y": 1.0}],
        },
        "gpu": {"gpu": [{"x": 0.0, "y": 40.0}, {"x": 1.0, "y": 44.5}]},
        "gpu_stats": {
            "avg": {"gpu_util": 42.0},
            "charts": {
                "gpu_util": [{"x": 0.0, "y": 40.0}, {"x": 1.0, "y": 44.0}],
                "gpu_temp": [{"x": 0.0, "y": 48.0}],
            },
        },
        "unity_stats": {
            "avg": {"draw_calls": 105.0},
            "charts": {
                "draw_calls": [{"x": 0.0, "y": 100.0}, {"x": 1.0, "y": 110.0}],
                "frame": [{"x": 0.0, "y": 1.0}, {"x": 1.0, "y": 2.0}],
            },
        },
        "unity_correlation": {"charts": {}},
        "disk": {
            "used": [{"x": 0.0, "y": 1000.0}],
            "free": [{"x": 0.0, "y": 2000.0}],
        },
        "cpu_core": {"cores": 2, "cpu_core": {"cpu0": [{"x": 0.0, "y": 5.0}]}},
    }


def _card_presentation(
    fps=33.0,
    cpu=55.0,
    mem=256.0,
    *,
    report_type="gpu_frame",
    health="warning",
    hotspots=None,
    summary="补全摘要",
    status="complete",
    sample_count=1,
    channels=None,
):
    return {
        "report_type": report_type,
        "health": health,
        "completeness": {
            "status": status,
            "coverage": 1.0,
            "sample_count": sample_count,
            "channels": channels if channels is not None else {},
        },
        "kpis": [
            {"key": "fps_p1", "value": fps, "unit": "fps"},
            {"key": "cpu_p95", "value": cpu, "unit": "%"},
            {"key": "memory_peak", "value": mem, "unit": "MB"},
        ],
        "charts": {},
        "compositions": {},
        "hotspots": hotspots if hotspots is not None else [{}],
        "evidence": [],
        "recommendations": [],
        "summary": summary,
    }


def _report_data(scene, scene_dir=None, captures=None, logs=None, metadata=None):
    if metadata is None:
        metadata = {
            "app": "com.demo.game",
            "platform": "Android",
            "devices": "serial-1",
            "ctime": "2026-01-01-10-00-00",
        }
    return ReportData(
        scene=scene,
        path=str(scene_dir or ""),
        metadata=metadata,
        result=dict(metadata),
        logs=_synthetic_logs() if logs is None else logs,
        captures=list(captures or []),
        time_range={"min": 0.0, "max": 2.0},
    )


def _report_table_rows(table):
    if isinstance(table, QTableWidget):
        return table.rowCount()
    return len(table)


class FakeReportService(QObject):
    """Qt-free-ish bridge fake implementing the report methods pages use."""

    eventReceived = Signal(object)
    errorOccurred = Signal(str)

    def __init__(self, report_dir=None):
        super().__init__()
        self.reports = []
        self.documents = {}
        self.list_error = None
        self.load_errors = {}
        self.export_error = None
        self.html_error = None
        self.list_calls = []
        self.load_calls = []
        self.export_calls = []
        self.html_calls = []
        self.list_threads = []
        self.load_threads = []
        self.export_threads = []
        self.html_threads = []
        self.closed = 0
        self.is_closed = False
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)
        self.core = SimpleNamespace(
            store=SimpleNamespace(report_dir=str(report_dir or "report"))
        )

    def list_reports(self):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        self.list_threads.append(threading.get_ident())
        self.list_calls.append(True)
        if self.list_error is not None:
            raise self.list_error
        return list(self.reports)

    def load_report(self, scene):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        self.load_threads.append(threading.get_ident())
        self.load_calls.append(scene)
        if scene in self.load_errors:
            raise self.load_errors[scene]
        if scene not in self.documents:
            raise ValueError("scene not found: {}".format(scene))
        return self.documents[scene]

    def export_report(self, scene, destination):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        self.export_threads.append(threading.get_ident())
        self.export_calls.append((scene, destination))
        if self.export_error is not None:
            raise self.export_error
        if scene not in self.documents:
            raise ValueError("scene not found: {}".format(scene))
        path = Path(destination)
        if path.is_dir():
            path = path / (scene + "_export.zip")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"PK fake")
        return str(path)

    def export_html(self, scene, destination=None):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        self.html_threads.append(threading.get_ident())
        self.html_calls.append((scene, destination))
        if self.html_error is not None:
            raise self.html_error
        if scene not in self.documents:
            raise ValueError("scene not found: {}".format(scene))
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("<html><body>{}</body></html>".format(scene), encoding="utf-8")
        return str(path)

    def close(self):
        self.closed += 1
        self.is_closed = True


# ------------------------------------------------------------------ charts


def test_line_chart_handles_empty_invalid_single_and_large_series():
    chart = LineChartWidget()
    assert not chart.has_data()
    assert chart.series() == []
    assert not chart.grab().isNull()

    chart.set_series(
        [
            ("valid", [(0.0, 1.0), (1.0, float("nan")), (2.0, None), (3.0, 4.0)]),
            ("empty", []),
            ("tuple", [(0, 5), (1, 6)]),
        ]
    )
    assert chart.has_data()
    series = chart.series()
    assert [name for name, _ in series] == ["valid", "tuple"]
    assert series[0][1] == [(0.0, 1.0), (3.0, 4.0)]

    chart.set_series([("single", [(2.0, 7.0)])])
    assert chart.has_data()
    assert not chart.grab().isNull()

    chart.set_title("Large")
    chart.set_x_label("时间 (s)")
    chart.set_y_label("Value")
    large = [("big", [(float(i), float(i % 17)) for i in range(6000)])]
    chart.set_series(large)
    assert len(chart.series()[0][1]) <= 2001
    assert chart.series()[0][1][0][0] == 0.0
    assert chart.series()[0][1][-1][0] == 5999.0
    assert not chart.grab().isNull()

    chart.set_series(None)
    assert not chart.has_data()
    chart.set_series([("bad", "not-points")])
    assert not chart.has_data()
    assert not chart.grab().isNull()


def test_series_data_extracts_logs_stats_and_tree():
    logs = _synthetic_logs()
    cpu = extract_metric(logs, "cpu_app")
    assert cpu and cpu[0][0] == "CPU 应用"
    assert cpu[0][1] == [(0.0, 10.0), (1.0, 20.0), (2.0, 30.0)]

    stats = series_stats(cpu[0][1])
    assert stats["count"] == 3
    assert stats["min"] == 10.0
    assert stats["max"] == 30.0
    assert stats["avg"] == 20.0
    assert stats["latest"] == 30.0

    thermal = extract_metric(logs, "thermal")
    assert thermal[0][0] == "CPU"
    assert extract_metric(logs, "missing") == []
    assert extract_metric({}, "cpu_app") == []

    unity = extract_metric(logs, "unity_stats")
    assert [name for name, _ in unity] == ["draw_calls"]

    counts = dict(log_point_counts(logs))
    assert counts["CPU"] == 5
    assert counts["FPS"] == 4
    assert counts["GPU 状态"] >= 3
    tree = log_tree(logs)
    cpu_tree = [(children, total) for title, total, children in tree if title == "CPU"]
    assert cpu_tree and cpu_tree[0][1] == 5


# --------------------------------------------------------------- report table


def test_report_table_populates_selection_activation_and_preserves_selection():
    table = ReportTable()
    selection_spy = QSignalSpy(table.selectionChanged)
    activation_spy = QSignalSpy(table.reportActivated)

    reports = [
        ReportInfo(scene="scene_a", app="com.a", platform="Android",
                   devices="serial-1", ctime="2026-01-02-00-00-00"),
        ReportInfo(scene="scene_b", app="com.b", platform="iOS",
                   devices="udid-1", ctime="2026-01-01-00-00-00"),
    ]
    table.set_reports(reports)
    assert table.rowCount() == 2
    assert table.columnCount() >= 5
    assert table.selected_scene() == "scene_a"
    assert selection_spy.count() == 0  # population must not emit selection spam

    assert table.select_scene("scene_b") is True
    assert table.selected_scene() == "scene_b"
    assert selection_spy.count() == 1
    assert selection_spy.at(0)[0] == "scene_b"
    assert table.select_scene("missing") is False

    # Replacing the model keeps a still-existing selection.
    table.set_reports(list(reversed(reports)))
    assert table.selected_scene() == "scene_b"

    # Reversed order now lists scene_b first.
    table.table.cellDoubleClicked.emit(0, 0)
    assert activation_spy.count() == 1
    assert activation_spy.at(0)[0] == "scene_b"

    table.set_reports([])
    assert table.rowCount() == 0
    assert table.selected_scene() is None


def test_report_table_type_health_summary_headers_are_translated():
    from perfcattle.desktop import i18n

    table = ReportTable()
    table.set_reports([
        ReportInfo(
            scene="scene_a",
            app="com.demo.game",
            platform="Android",
            devices="serial-1",
            ctime="2026-01-01-10-00-00",
            report_type="gpu_frame",
            health="warning",
            summary="GPU 抓帧 · 1 个捕获 · 未严格校验",
        )
    ])
    try:
        assert table.table.item(0, 5).text() == "GPU 抓帧"
        assert table.table.item(0, 6).text() == "警告"
        assert table.table.item(0, 7).text() == "GPU 抓帧 · 1 个捕获 · 未严格校验"

        i18n.set_language("en")
        i18n.apply_language(table)
        headers = [
            table.table.horizontalHeaderItem(col).text()
            for col in range(table.columnCount())
        ]
        assert headers[:5] == ["Scene", "App", "Platform", "Device", "Created"]
        assert headers[5:8] == ["Type", "Health", "Summary"]
        assert headers[8:] == ["Anomalies", "Completeness"]
        assert table.table.item(0, 5).text() == "GPU Capture"
        assert table.table.item(0, 6).text() == "Warning"
        assert table.table.item(0, 7).text() == (
            "GPU Capture · 1 capture(s) · Not strictly verified"
        )

        i18n.set_language("cn")
        i18n.apply_language(table)
        headers = [
            table.table.horizontalHeaderItem(col).text()
            for col in range(table.columnCount())
        ]
        assert headers == [
            "场景", "应用", "平台", "设备", "创建时间",
            "类型", "健康度", "摘要", "异常数", "完整度",
        ]
        assert table.table.item(0, 5).text() == "GPU 抓帧"
        assert table.table.item(0, 6).text() == "警告"
        assert table.table.item(0, 7).text() == "GPU 抓帧 · 1 个捕获 · 未严格校验"
    finally:
        i18n.set_language("cn")


def test_report_summary_dynamic_phrases_translate_to_english():
    from perfcattle.desktop import i18n

    try:
        i18n.set_language("en")
        cases = {
            "无可读报告数据": "No readable report data",
            "普通性能 · 数据不完整": "Performance · Data incomplete",
            "普通性能 · 覆盖率 100%": "Performance · Coverage 100%",
            "综合抓帧 · 2 个捕获 · 已校验": (
                "Unified Capture · 2 capture(s) · Verified"
            ),
            "GPU 抓帧 · 1 个捕获 · 校验失败": (
                "GPU Capture · 1 capture(s) · Validation failed"
            ),
            "内存快照 · 1 个捕获 · 部分不完整": (
                "Memory Snapshot · 1 capture(s) · Partially incomplete"
            ),
            "GPU 抓帧 · 未找到捕获": "GPU Capture · No capture found",
        }
        for source, expected in cases.items():
            assert i18n.translate_text(source) == expected
    finally:
        i18n.set_language("cn")


# -------------------------------------------------------------- reports page


def test_completeness_text_ignores_non_finite_values():
    from perfcattle.desktop.widgets.report_table import completeness_text

    assert completeness_text(
        {"status": "complete", "coverage": float("nan")}
    ) == "完整"
    assert completeness_text(
        {"status": "incomplete", "coverage": float("inf")}
    ) == "不完整"
    assert completeness_text({"coverage": float("nan")}) == "未采集"


def test_reports_page_card_view_retranslates_after_language_switch(tmp_path):
    from perfcattle.desktop import i18n

    service = FakeReportService(tmp_path)
    page = ReportsPage(
        service, worker_runner=lambda fn, **kw: object()
    )
    try:
        page._apply_reports([
            {
                "scene": "scene_a",
                "report_type": "gpu_frame",
                "health": "warning",
                "summary": "GPU 抓帧 · 1 个捕获 · 未严格校验",
                "anomaly_count": 1,
                "completeness": {"status": "complete", "coverage": 1.0},
            }
        ])
        page.toggle_view("card")
        assert "GPU 抓帧" in page.card_view.card_for("scene_a").text()
        i18n.set_language("en")
        i18n.apply_language(page)
        assert "GPU Capture" in page.card_view.card_for("scene_a").text()
        assert page.card_view.selected_scene() == "scene_a"
        i18n.set_language("cn")
        i18n.apply_language(page)
        assert "GPU 抓帧" in page.card_view.card_for("scene_a").text()
        assert "异常数: 1" in page.card_view.card_for("scene_a").text()
        assert page.card_view.selected_scene() == "scene_a"
    finally:
        i18n.set_language("cn")
        page.close()


def test_report_table_adds_anomaly_and_completeness_columns():
    from perfcattle.desktop import i18n

    table = ReportTable()
    table.set_reports([
        ReportInfo(
            scene="scene_a",
            app="com.demo.game",
            platform="Android",
            report_type="gpu_frame",
            health="warning",
            anomaly_count=2,
            completeness={
                "status": "partial",
                "coverage": 0.8,
                "missing_count": 1,
            },
            summary="GPU 抓帧 · 1 个捕获 · 未严格校验",
        )
    ])
    try:
        assert table.columnCount() == 10
        headers = [
            table.table.horizontalHeaderItem(col).text()
            for col in range(table.columnCount())
        ]
        assert headers[-2:] == ["异常数", "完整度"]
        assert table.table.item(0, 8).text() == "2"
        completeness_cell = table.table.item(0, 9).text()
        assert "部分" in completeness_cell
        assert "80%" in completeness_cell
        assert "1" in completeness_cell

        i18n.set_language("en")
        i18n.apply_language(table)
        assert table.table.horizontalHeaderItem(8).text() == "Anomalies"
        assert table.table.horizontalHeaderItem(9).text() == "Completeness"
        completeness_cell = table.table.item(0, 9).text()
        assert "Partial" in completeness_cell
        assert "Coverage" in completeness_cell
        assert "Missing" in completeness_cell
    finally:
        i18n.set_language("cn")


def test_report_info_card_metric_fields_have_compatible_defaults():
    info = ReportInfo(scene="scene_a")
    assert info.fps_p1 is None
    assert info.cpu_p95 is None
    assert info.cpu_p95_unit == ""
    assert info.memory_peak is None
    assert info.memory_peak_unit == ""
    assert info.fingerprint == ""

    payload = info.to_dict()
    assert payload["scene"] == "scene_a"
    assert payload["report_type"] == ""
    assert payload["anomaly_count"] is None
    assert payload["completeness"] == {}
    assert payload["fps_p1"] is None
    assert payload["cpu_p95"] is None
    assert payload["cpu_p95_unit"] == ""
    assert payload["memory_peak"] is None
    assert payload["memory_peak_unit"] == ""
    assert payload["fingerprint"] == ""


def test_reports_page_filters_by_report_type_health_and_keyword(tmp_path):
    service = FakeReportService(tmp_path)
    page = ReportsPage(service)
    try:
        page._apply_reports([
            {"scene": "a", "report_type": "performance", "health": "good"},
            {"scene": "b", "report_type": "gpu_frame", "health": "warning"},
            {"scene": "c", "report_type": "gpu_frame", "health": "good"},
        ])
        assert [row["scene"] for row in page.table.reports()] == ["a", "b", "c"]

        page.set_type_filter("gpu_frame")
        assert [row["scene"] for row in page.table.reports()] == ["b", "c"]
        assert page.type_combo.currentData() == "gpu_frame"
        assert "显示 2 / 3 个" in page.table_title_label.text()

        page.set_health_filter("warning")
        assert [row["scene"] for row in page.table.reports()] == ["b"]
        assert page.health_combo.currentData() == "warning"

        page.filter_edit.setText("zzz")
        assert page.table.reports() == []
        page.filter_edit.setText("b")
        assert [row["scene"] for row in page.table.reports()] == ["b"]
        page.filter_edit.setText("")

        page.health_combo.setCurrentIndex(page.health_combo.findData("good"))
        assert page.health_filter == "good"
        assert [row["scene"] for row in page.table.reports()] == ["c"]

        page.set_type_filter("")
        page.set_health_filter("")
        assert [row["scene"] for row in page.table.reports()] == ["a", "b", "c"]
        assert "共 3 个" in page.table_title_label.text()
    finally:
        page.close()


def test_reports_page_reload_preserves_type_health_filters_and_card_view(tmp_path):
    service = FakeReportService(tmp_path)
    service.reports = [
        ReportInfo(
            scene="scene_a",
            app="com.demo.game",
            platform="Android",
            ctime="2026-01-01-10-00-00",
            report_type="performance",
            health="good",
        ),
        ReportInfo(
            scene="scene_b",
            app="com.demo.game",
            platform="Android",
            ctime="2026-01-01-09-00-00",
            report_type="gpu_frame",
            health="warning",
        ),
    ]
    page = ReportsPage(service)
    try:
        page.reload()
        assert _wait_until(lambda: page.table.rowCount() == 2)

        page.set_type_filter("gpu_frame")
        page.set_health_filter("warning")
        page.filter_edit.setText("scene")
        assert [row.scene for row in page.table.reports()] == ["scene_b"]
        assert page.table.selected_scene() == "scene_b"
        page.toggle_view("card")
        assert page.view_mode == "card"
        assert [row.scene for row in page.card_view.reports()] == ["scene_b"]
        assert page.card_view.selected_scene() == "scene_b"
        assert page.card_view.card_for("scene_b").isChecked()

        service.reports.append(
            ReportInfo(
                scene="scene_c",
                app="com.demo.game",
                platform="Android",
                ctime="2026-01-01-08-00-00",
                report_type="gpu_frame",
                health="warning",
            )
        )
        page.reload()
        assert _wait_until(
            lambda: len(service.list_calls) == 2 and len(page.reports) == 3
        )
        assert page.report_type_filter == "gpu_frame"
        assert page.health_filter == "warning"
        assert page.filter_edit.text() == "scene"
        assert page.view_mode == "card"
        assert page.view_stack.currentWidget() is page.card_view
        assert [row.scene for row in page.table.reports()] == [
            "scene_b",
            "scene_c",
        ]
        assert [row.scene for row in page.card_view.reports()] == [
            "scene_b",
            "scene_c",
        ]
        assert page.table.selected_scene() == "scene_b"
        assert page.card_view.selected_scene() == "scene_b"
        assert page.card_view.card_for("scene_b").isChecked()
        assert not page.card_view.card_for("scene_c").isChecked()
    finally:
        page.close()


def test_reports_page_card_view_shows_metrics_and_opens_report(tmp_path):
    service = FakeReportService(tmp_path)
    report = _report_data("scene_a", logs={})
    report.presentation = {
        "report_type": "gpu_frame",
        "health": "warning",
        "completeness": {
            "status": "partial",
            "coverage": 0.8,
            "missing_count": 1,
        },
        "kpis": [
            {"key": "fps_p1", "value": 28.5, "unit": "fps"},
            {"key": "cpu_p95", "value": 62.0, "unit": "%"},
            {"key": "memory_peak", "value": 512.0, "unit": "MB"},
        ],
        "charts": {},
        "compositions": {},
        "hotspots": [{}, {}],
        "evidence": [],
        "recommendations": [],
        "summary": "GPU 抓帧 · 1 个捕获 · 未严格校验",
    }
    service.documents["scene_a"] = report
    page = ReportsPage(service)
    try:
        assert page.view_mode == "table"
        assert page.view_stack.currentWidget() is page.table
        page._apply_reports([
            {
                "scene": "scene_a",
                "app": "com.demo.game",
                "platform": "Android",
                "report_type": "gpu_frame",
                "health": "warning",
                "summary": "GPU 抓帧 · 1 个捕获 · 未严格校验",
                "anomaly_count": 2,
                "completeness": {
                    "status": "partial",
                    "coverage": 0.8,
                    "missing_count": 1,
                },
                "fps_p1": 28.5,
                "cpu_p95": 62.0,
                "cpu_p95_unit": "%",
                "memory_peak": 512.0,
                "memory_peak_unit": "MB",
            },
            {
                "scene": "scene_b",
                "app": "com.demo.game",
                "platform": "Android",
                "report_type": "performance",
                "health": "incomplete",
                "completeness": {"status": "incomplete"},
            },
        ])

        page.toggle_view("card")
        assert page.view_mode == "card"
        assert page.view_stack.currentWidget() is page.card_view
        assert len(page.card_view.cards) == 2
        assert _wait_until(
            lambda: not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        service.load_calls.clear()

        card_a = page.card_view.card_for("scene_a")
        text_a = card_a.text()
        for expected in (
            "scene_a",
            "GPU 抓帧",
            "警告",
            "28.5",
            "62%",
            "512",
            "MB",
            "2",
            "部分",
            "80%",
            "未严格校验",
        ):
            assert expected in text_a
        card_b = page.card_view.card_for("scene_b")
        assert "未采集" in card_b.text()

        card_a.click()
        assert _wait_until(lambda: service.load_calls == ["scene_a"])
        assert _wait_until(lambda: page.current_report is not None)
        assert page.current_report.scene == "scene_a"
        assert service.load_calls == ["scene_a"]

        page.toggle_view("table")
        assert page.view_mode == "table"
        assert page.view_stack.currentWidget() is page.table
    finally:
        page.close()


def test_reports_page_card_view_and_filter_labels_translate(tmp_path):
    from perfcattle.desktop import i18n

    service = FakeReportService(tmp_path)
    page = ReportsPage(service)
    try:
        page._apply_reports([
            {
                "scene": "scene_a",
                "app": "com.demo.game",
                "platform": "Android",
                "report_type": "gpu_frame",
                "health": "warning",
                "summary": "GPU 抓帧 · 1 个捕获 · 未严格校验",
                "anomaly_count": 1,
                "completeness": {"status": "complete", "coverage": 1.0},
            }
        ])
        i18n.set_language("en")
        i18n.apply_language(page)
        assert page.type_combo.itemText(0) == "All Types"
        assert page.health_combo.itemText(0) == "All Health"
        assert page.table_view_button.text() == "Table View"
        assert page.card_view_button.text() == "Card View"
        assert page.load_more_button.text() == "Load More"
        assert page.table.table.horizontalHeaderItem(8).text() == "Anomalies"
        assert page.table.table.horizontalHeaderItem(9).text() == "Completeness"

        page.toggle_view("card")
        text = page.card_view.card_for("scene_a").text()
        assert "GPU Capture" in text
        assert "Warning" in text
        assert "Complete" in text
        assert "Anomalies: 1" in text
        assert "Not collected" in text
        assert "Not strictly verified" in text
    finally:
        i18n.set_language("cn")
        page.close()


def test_reports_page_card_enriches_real_metrics_from_load_report(
    tmp_path, monkeypatch
):
    from perfcattle.desktop.widgets.report_table import format_metric

    report_dir = tmp_path / "report"
    scene_dir = report_dir / "scene_real"
    _write_result(scene_dir, "scene_real", app="com.demo.game", platform="Android")
    _write_logs(scene_dir)
    service = _real_service(tmp_path, monkeypatch)
    loaded = service.load_report("scene_real")
    kpis = {
        item["key"]: item for item in loaded.presentation.get("kpis", [])
    }
    assert kpis["fps_p1"]["value"] is not None
    assert kpis["cpu_p95"]["value"] is not None
    assert kpis["memory_peak"]["value"] is not None
    validation = (
        loaded.presentation.get("completeness", {}).get(
            "capture_validation"
        )
        or {}
    )
    expected_anomaly = len(loaded.presentation.get("hotspots") or []) + int(
        validation.get("invalid") or 0
    )

    calls = []
    original_load = service.load_report

    def tracked(scene):
        calls.append(scene)
        return original_load(scene)

    monkeypatch.setattr(service, "load_report", tracked)
    page = ReportsPage(service)
    try:
        reports = service.list_reports()
        assert reports[0].fps_p1 is None
        assert reports[0].anomaly_count is None
        expected_fps = format_metric(kpis["fps_p1"]["value"])
        expected_cpu = format_metric(
            kpis["cpu_p95"]["value"], kpis["cpu_p95"]["unit"]
        )
        expected_mem = format_metric(
            kpis["memory_peak"]["value"], kpis["memory_peak"]["unit"]
        )
        page._apply_reports(reports)
        assert page.card_view.rowCount() == 0
        assert _wait_until(
            lambda: calls == ["scene_real"]
            and len(page._card_enrichment_cache) == 1
            and not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        assert page.table.table.item(0, 8).text() == str(expected_anomaly)

        page.toggle_view("card")
        card = page.card_view.card_for("scene_real")
        assert card is not None
        text = card.text()
        assert "FPS P1%: {}".format(expected_fps) in text
        assert "CPU P95: {}".format(expected_cpu) in text
        assert "内存峰值: {}".format(expected_mem) in text
        assert "异常数: {}".format(expected_anomaly) in text
        assert calls == ["scene_real"]

        # Cached scene+ctime/mtime metrics are reused when returning to cards.
        page.toggle_view("table")
        assert calls == ["scene_real"]
        page.toggle_view("card")
        rebuilt = page.card_view.card_for("scene_real")
        assert rebuilt is not None
        assert expected_fps in rebuilt.text()
        assert expected_mem in rebuilt.text()
        assert calls == ["scene_real"]
    finally:
        page.close()


def test_reports_page_card_enrichment_failure_shows_uncollected(tmp_path):
    service = FakeReportService(tmp_path)
    service.load_errors["scene_no_logs"] = ValueError("no logs")
    page = ReportsPage(service)
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_no_logs",
                app="com.demo.game",
                platform="Android",
                report_type="performance",
                health="incomplete",
                anomaly_count=None,
                completeness={"status": "incomplete"},
            )
        ])
        assert page.table.table.item(0, 8).text() == "未采集"

        page.toggle_view("card")
        card = page.card_view.card_for("scene_no_logs")
        assert "异常数: 未采集" in card.text()
        assert "FPS P1%: 未采集" in card.text()
        assert _wait_until(lambda: service.load_calls == ["scene_no_logs"])
        assert _wait_until(
            lambda: not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        assert "异常数: 未采集" in card.text()
        assert "FPS P1%: 未采集" in card.text()
    finally:
        page.close()


def test_reports_page_distinguishes_known_zero_and_uncollected_anomalies(
    tmp_path,
):
    service = FakeReportService(tmp_path)
    page = ReportsPage(
        service, worker_runner=lambda fn, **kw: object()
    )
    try:
        page._apply_reports([
            {"scene": "known_zero", "anomaly_count": 0},
            {"scene": "unknown"},
        ])
        assert page.table.table.item(0, 8).text() == "0"
        assert page.table.table.item(1, 8).text() == "未采集"
        page.toggle_view("card")
        assert "异常数: 0" in page.card_view.card_for("known_zero").text()
        assert "异常数: 未采集" in page.card_view.card_for("unknown").text()
    finally:
        page.close()


def test_reports_page_card_selection_opens_and_exports_selected(
    tmp_path, monkeypatch
):
    from perfcattle.desktop.pages import reports_page as reports_page_module

    service = FakeReportService(tmp_path)
    service.documents["scene_a"] = _report_data("scene_a", logs={})
    service.documents["scene_b"] = _report_data("scene_b", logs={})
    service.load_errors["scene_b"] = RuntimeError("boom")
    page = ReportsPage(service)
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_a",
                report_type="performance",
                health="good",
            ),
            ReportInfo(
                scene="scene_b",
                report_type="performance",
                health="good",
            ),
        ])
        page.toggle_view("card")
        assert _wait_until(
            lambda: not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        service.load_calls.clear()

        card_a = page.card_view.card_for("scene_a")
        card_b = page.card_view.card_for("scene_b")
        assert page.card_view.selected_scene() == "scene_a"
        assert page.table.selected_scene() == "scene_a"
        assert card_a.isChecked() and not card_b.isChecked()

        # Clicking updates selection immediately even though load will fail.
        card_b.click()
        assert page.card_view.selected_scene() == "scene_b"
        assert card_b.isChecked() and not card_a.isChecked()
        assert page.table.selected_scene() == "scene_b"
        assert page.selected_scene() == "scene_b"
        assert _wait_until(lambda: "boom" in page.log_panel.text())
        assert page.selected_scene() == "scene_b"

        destination = tmp_path / "out" / "scene_b.zip"
        monkeypatch.setattr(
            reports_page_module.QFileDialog,
            "getSaveFileName",
            staticmethod(
                lambda *args, **kwargs: (
                    str(destination),
                    "ZIP (*.zip)",
                )
            ),
        )
        page.export_button.click()
        assert _wait_until(
            lambda: service.export_calls
            == [("scene_b", str(destination))]
            and destination.is_file()
        )
        assert page.selected_scene() == "scene_b"

        service.load_errors.pop("scene_b", None)
        service.load_calls.clear()
        page.open_button.click()
        assert _wait_until(lambda: service.load_calls == ["scene_b"])
        assert _wait_until(
            lambda: page.current_report is not None
            and page.current_report.scene == "scene_b"
        )
    finally:
        page.close()


def test_reports_page_card_view_rebuilds_lazily_for_many_reports(tmp_path):
    service = FakeReportService(tmp_path)
    reports = [
        ReportInfo(
            scene="scene_{:03d}".format(index),
            app="com.demo.game",
            platform="Android",
            report_type="gpu_frame" if index % 2 == 0 else "performance",
            health="warning" if index % 2 == 0 else "good",
            completeness={"status": "complete", "coverage": 1.0},
        )
        for index in range(60)
    ]
    page = ReportsPage(
        service, worker_runner=lambda fn, **kw: object()
    )
    try:
        page._apply_reports(reports)
        assert page.table.rowCount() == 60
        assert page.card_view.rowCount() == 0
        assert len(page.card_view.cards) == 0

        page.set_type_filter("gpu_frame")
        assert page.table.rowCount() == 30
        assert len(page.card_view.cards) == 0

        page.toggle_view("card")
        assert page.card_view.rowCount() == 30
        assert len(page.card_view.cards) == 30

        # Hidden card view is marked dirty, not rebuilt on every filter.
        page.toggle_view("table")
        page.set_health_filter("good")
        assert page.table.rowCount() == 0
        assert len(page.card_view.cards) == 30
        page.toggle_view("card")
        assert page.card_view.rowCount() == 0
        assert len(page.card_view.cards) == 0

        page.toggle_view("table")
        page.set_type_filter("")
        page.set_health_filter("")
        assert page.table.rowCount() == 60
        page._apply_reports(reports[:10])
        assert page.table.rowCount() == 10
        assert len(page.card_view.cards) == 0
        page.toggle_view("card")
        assert page.card_view.rowCount() == 10
        assert len(page.card_view.cards) == 10
    finally:
        page.close()


def test_reports_page_no_capture_capture_reports_stay_uncollected(
    tmp_path, monkeypatch
):
    report_dir = tmp_path / "report"
    for scene, model, ctime in (
        ("scene_gpu", "gpu", "2026-01-02-10-00-00"),
        ("scene_mem", "memory", "2026-01-01-10-00-00"),
    ):
        scene_dir = report_dir / scene
        scene_dir.mkdir(parents=True)
        (scene_dir / "result.json").write_text(
            json.dumps({
                "app": "com.demo.game",
                "platform": "Android",
                "model": model,
                "devices": "serial-1",
                "ctime": ctime,
            }),
            encoding="utf-8",
        )
    service = _real_service(tmp_path, monkeypatch)
    reports = service.list_reports()
    by_scene = {info.scene: info for info in reports}
    assert by_scene["scene_gpu"].report_type == "gpu_frame"
    assert by_scene["scene_mem"].report_type == "memory"
    assert by_scene["scene_gpu"].anomaly_count is None
    assert by_scene["scene_mem"].anomaly_count is None

    page = ReportsPage(service)
    try:
        page._apply_reports(reports)
        row_by_scene = {
            page.table.table.item(row, 0).text(): row
            for row in range(page.table.rowCount())
        }
        assert page.table.table.item(
            row_by_scene["scene_gpu"], 8
        ).text() == "未采集"
        assert page.table.table.item(
            row_by_scene["scene_mem"], 8
        ).text() == "未采集"

        page.toggle_view("card")
        for scene in ("scene_gpu", "scene_mem"):
            card = page.card_view.card_for(scene)
            assert card is not None
            assert "异常数: 未采集" in card.text()
        assert _wait_until(
            lambda: len(page._card_enrichment_cache) == 2
            and not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        for scene in ("scene_gpu", "scene_mem"):
            assert "异常数: 未采集" in page.card_view.card_for(scene).text()
        for enrichment in page._card_enrichment_cache.values():
            assert enrichment["anomaly_count"] is None
    finally:
        page.close()


def test_reports_page_filters_and_card_toggle_do_not_scan_filesystem(
    tmp_path, monkeypatch
):
    import os as real_os
    from perfcattle.desktop.pages import reports_page as reports_page_module

    report_dir = tmp_path / "report"
    scene_dir = report_dir / "scene_real"
    _write_result(scene_dir, "scene_real", app="com.demo.game", platform="Android")
    _write_logs(scene_dir)
    service = _real_service(tmp_path, monkeypatch)
    reports = service.list_reports()
    assert reports[0].fingerprint
    page = ReportsPage(service)
    try:
        page._apply_reports(reports)
        assert _wait_until(
            lambda: len(page._card_enrichment_cache) == 1
            and not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        current_health = str(
            page._report_value(page.reports[0], "health") or ""
        )
        calls = []

        class _GuardedOS:
            def __getattr__(self, name):
                if name in ("scandir", "stat", "listdir"):
                    calls.append(name)
                    raise AssertionError(
                        "GUI thread filesystem scan: {}".format(name)
                    )
                return getattr(real_os, name)

        monkeypatch.setattr(reports_page_module, "os", _GuardedOS())
        page.set_type_filter("performance")
        page.set_health_filter(current_health)
        page.filter_edit.setText("scene")
        page.toggle_view("card")
        card = page.card_view.card_for("scene_real")
        assert card is not None
        assert "FPS P1%" in card.text()
        page.toggle_view("table")
        page.toggle_view("card")
        page.filter_edit.setText("")
        page.set_type_filter("")
        page.set_health_filter("")
        assert _wait_until(lambda: page.card_view.rowCount() == 1)
        assert calls == []
    finally:
        page.close()


def test_reports_page_card_enrichment_keeps_failed_markers_for_truncated_batch(
    tmp_path,
):
    service = FakeReportService(tmp_path)
    reports = [
        ReportInfo(
            scene="scene_{:02d}".format(index),
            ctime="2026-01-01-00-00-{:02d}".format(index),
        )
        for index in range(20)
    ]
    page = ReportsPage(
        service, worker_runner=lambda fn, **kw: object()
    )
    try:
        page._apply_reports(reports)
        page.view_mode = "card"
        page._card_enrich_inflight = set()
        page._card_enrich_pending = []
        keys = [page._card_cache_key(report) for report in reports]
        page._card_enrich_failed = set(keys)
        page._schedule_card_enrichment(reports)
        assert page._card_enrich_failed == set(keys[12:])
        assert len(page._card_enrich_inflight) == 2
        assert len(page._card_enrich_pending) == 10
    finally:
        page.close()


def test_reports_page_card_footer_shows_remaining_and_load_more(tmp_path):
    service = FakeReportService(tmp_path)
    for index in range(3):
        report = _report_data("scene_{}".format(index), logs={})
        report.presentation = _card_presentation(fps=10.0 + index)
        service.documents["scene_{}".format(index)] = report
    page = ReportsPage(service)
    page.CARD_ENRICH_BATCH_SIZE = 1
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_{}".format(index),
                ctime="t-{}".format(index),
            )
            for index in range(3)
        ])
        # Table view exposes the same enrichment footer/load-more controls.
        assert not page.card_footer.isHidden()
        assert "2" in page.card_enrich_status_label.text()
        page.toggle_view("card")
        assert not page.card_footer.isHidden()
        assert "2" in page.card_enrich_status_label.text()

        assert _wait_until(
            lambda: "10" in page.card_view.card_for("scene_0").text()
        )
        assert not page.card_footer.isHidden()
        assert "2" in page.card_enrich_status_label.text()

        page.load_more_button.click()
        assert _wait_until(
            lambda: "11" in page.card_view.card_for("scene_1").text()
        )
        assert "1" in page.card_enrich_status_label.text()

        page.load_more_button.click()
        assert _wait_until(
            lambda: "12" in page.card_view.card_for("scene_2").text()
        )
        assert _wait_until(lambda: page.card_footer.isHidden())
    finally:
        page.close()


def test_reports_page_card_incomplete_enrichment_keeps_uncollected(tmp_path):
    service = FakeReportService(tmp_path)
    service.documents["scene_empty"] = _report_data("scene_empty", logs={})
    page = ReportsPage(service)
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_empty",
                app="com.demo.game",
                platform="Android",
                report_type="performance",
                health="incomplete",
                anomaly_count=None,
                completeness={"status": "incomplete"},
            )
        ])
        page.toggle_view("card")
        card = page.card_view.card_for("scene_empty")
        assert "异常数: 未采集" in card.text()
        assert _wait_until(lambda: service.load_calls == ["scene_empty"])
        assert _wait_until(
            lambda: not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        enrichment = next(iter(page._card_enrichment_cache.values()))
        assert enrichment["anomaly_count"] is None
        assert enrichment["fps_p1"] is None
        assert "异常数: 未采集" in card.text()
    finally:
        page.close()


def test_reports_page_card_enrichment_limits_batch_and_concurrency(tmp_path):
    class _Runner:
        def __init__(self):
            self.calls = []

        def __call__(self, fn, *, on_result=None, on_error=None):
            self.calls.append((fn, on_result))
            return object()

    service = FakeReportService(tmp_path)
    reports = [
        ReportInfo(
            scene="scene_{:02d}".format(index),
            app="com.demo.game",
            platform="Android",
            ctime="2026-01-01-00-00-{:02d}".format(index),
        )
        for index in range(30)
    ]
    runner = _Runner()
    page = ReportsPage(service, worker_runner=runner)
    try:
        page._apply_reports(reports)
        page.toggle_view("card")
        assert len(page.card_view.cards) == 30
        assert len(runner.calls) == 2
        assert len(page._card_enrich_inflight) == 2
        assert len(page._card_enrich_pending) == (
            page.CARD_ENRICH_BATCH_SIZE - 2
        )

        started = []
        index = 0
        max_inflight = 0
        while index < len(runner.calls):
            fn, on_result = runner.calls[index]
            index += 1
            outcome = fn()
            started.append(outcome[0][1])
            on_result(outcome)
            max_inflight = max(
                max_inflight, len(page._card_enrich_inflight)
            )
        assert max_inflight <= page.CARD_ENRICH_CONCURRENCY
        assert len(started) == page.CARD_ENRICH_BATCH_SIZE
        assert len(set(started)) == page.CARD_ENRICH_BATCH_SIZE
        assert len(service.load_calls) == page.CARD_ENRICH_BATCH_SIZE
        assert page._card_enrich_pending == []
        assert page._card_enrich_inflight == set()
    finally:
        page.close()


def test_reports_page_card_enrichment_keeps_inflight_and_caches_stale_token(
    tmp_path,
):
    class _Runner:
        def __init__(self):
            self.calls = []

        def __call__(self, fn, *, on_result=None, on_error=None):
            self.calls.append((fn, on_result))
            return object()

    service = FakeReportService(tmp_path)
    report_a = _report_data("scene_a", logs={})
    report_a.presentation = _card_presentation(fps=33.0)
    report_b = _report_data("scene_b", logs={})
    report_b.presentation = _card_presentation(fps=44.0, hotspots=[])
    service.documents["scene_a"] = report_a
    service.documents["scene_b"] = report_b
    runner = _Runner()
    page = ReportsPage(service, worker_runner=runner)
    try:
        page._apply_reports([
            ReportInfo(scene="scene_a", ctime="t-a"),
            ReportInfo(scene="scene_b", ctime="t-b"),
        ])
        page.toggle_view("card")
        assert len(runner.calls) == 2
        assert len(page._card_enrich_inflight) == 2
        token_before = page._card_enrich_token

        page.toggle_view("table")
        assert len(page._card_enrich_inflight) == 2
        assert page._card_enrich_pending == []
        page.toggle_view("card")
        assert page._card_enrich_token != token_before
        assert len(runner.calls) == 2
        assert len(page._card_enrich_inflight) == 2

        fn_a, on_result_a = runner.calls[0]
        outcome_a = fn_a()
        assert outcome_a[0][1] == "scene_a"
        on_result_a(outcome_a)
        assert len(page._card_enrich_inflight) == 1
        # Stale token still refreshes the currently visible valid card.
        card_a = page.card_view.card_for("scene_a")
        assert "33" in card_a.text()
        assert len(runner.calls) == 2

        page.toggle_view("table")
        page.toggle_view("card")
        assert "33" in page.card_view.card_for("scene_a").text()
        assert len(runner.calls) == 2

        fn_b, on_result_b = runner.calls[1]
        outcome_b = fn_b()
        assert outcome_b[0][1] == "scene_b"
        on_result_b(outcome_b)
        assert page._card_enrich_inflight == set()
        card_b = page.card_view.card_for("scene_b")
        assert "44" in card_b.text()

        page.toggle_view("table")
        page.toggle_view("card")
        assert "44" in page.card_view.card_for("scene_b").text()
        assert len(runner.calls) == 2
        assert service.load_calls == ["scene_a", "scene_b"]
    finally:
        page.close()


def test_reports_page_card_enrichment_close_cleans_inflight(tmp_path):
    class _Runner:
        def __init__(self):
            self.calls = []

        def __call__(self, fn, *, on_result=None, on_error=None):
            self.calls.append((fn, on_result))
            return object()

    service = FakeReportService(tmp_path)
    service.documents["scene_a"] = _report_data("scene_a", logs={})
    service.documents["scene_b"] = _report_data("scene_b", logs={})
    runner = _Runner()
    page = ReportsPage(service, worker_runner=runner)
    page._apply_reports([
        ReportInfo(scene="scene_a", ctime="t-a"),
        ReportInfo(scene="scene_b", ctime="t-b"),
        ReportInfo(scene="scene_c", ctime="t-c"),
    ])
    page.toggle_view("card")
    assert len(runner.calls) == 2
    inflight_before = set(page._card_enrich_inflight)
    page.close()
    assert page._card_enrich_pending == []
    assert page._card_enrich_inflight == inflight_before
    for fn, on_result in list(runner.calls):
        on_result(fn())
    assert page._card_enrich_inflight == set()
    assert len(runner.calls) == 2


def test_reports_page_card_enrichment_retries_after_failure(tmp_path):
    service = FakeReportService(tmp_path)
    service.load_errors["scene_a"] = RuntimeError("transient")
    page = ReportsPage(service)
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_a",
                app="com.demo.game",
                platform="Android",
                ctime="t-a",
                report_type="gpu_frame",
                health="warning",
            )
        ])
        page.toggle_view("card")
        assert _wait_until(lambda: service.load_calls == ["scene_a"])
        assert _wait_until(
            lambda: not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        assert page._card_enrich_failed
        card = page.card_view.card_for("scene_a")
        assert "FPS P1%: 未采集" in card.text()

        service.load_errors.pop("scene_a")
        report = _report_data("scene_a", logs={})
        report.presentation = _card_presentation(fps=33.0)
        service.documents["scene_a"] = report
        page.toggle_view("table")
        page.toggle_view("card")
        assert _wait_until(
            lambda: "33" in page.card_view.card_for("scene_a").text()
        )
        assert service.load_calls == ["scene_a", "scene_a"]
    finally:
        page.close()


def test_reports_page_card_enrichment_keeps_type_and_updates_trusted_metadata(
    tmp_path,
):
    service = FakeReportService(tmp_path)
    report = _report_data("scene_a", logs={})
    report.presentation = _card_presentation(
        report_type="gpu_frame",
        health="critical",
        summary="补全摘要",
    )
    report.presentation["completeness"]["capture_validation"] = {
        "status": "ok",
        "total": 1,
        "invalid": 0,
    }
    service.documents["scene_a"] = report
    page = ReportsPage(service)
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_a",
                app="com.demo.game",
                platform="Android",
                ctime="t-a",
                report_type="performance",
                health="good",
                summary="列表摘要",
                completeness={"status": "complete", "coverage": 1.0},
            )
        ])
        page.set_type_filter("performance")
        page.toggle_view("card")
        assert _wait_until(
            lambda: "33" in page.card_view.card_for("scene_a").text()
        )
        text = page.card_view.card_for("scene_a").text()
        assert "普通性能" in text
        assert "GPU 抓帧" not in text
        assert "严重" in text
        assert "补全摘要" in text
        assert "列表摘要" not in text
        assert page.report_type_filter == "performance"

        # Health filter stays consistent after trusted metadata refresh.
        page.toggle_view("table")
        page.set_health_filter("good")
        assert page.table.rowCount() == 0
        page.set_health_filter("critical")
        assert page.table.rowCount() == 1
        assert page.table.table.item(0, 6).text() == "严重"
        assert page.table.table.item(0, 8).text() == "1"
    finally:
        page.close()


def test_reports_page_reload_clears_failed_and_prunes_cache(tmp_path):
    service = FakeReportService(tmp_path)
    page = ReportsPage(
        service, worker_runner=lambda fn, **kw: object()
    )
    try:
        page._apply_reports([
            ReportInfo(scene="scene_a", ctime="t-a"),
            ReportInfo(scene="scene_b", ctime="t-b"),
        ])
        from perfcattle.desktop.pages.reports_page import ReportsPage as _Page

        key_a = _Page._card_cache_key(page.reports[0])
        key_b = _Page._card_cache_key(page.reports[1])
        page._card_enrichment_cache[key_a] = {"fps_p1": 1.0}
        page._card_enrichment_cache[key_b] = {"fps_p1": 2.0}
        page._card_enrich_failed.update({key_a, key_b})
        token_before = page._card_enrich_token

        page._apply_reports([ReportInfo(scene="scene_a", ctime="t-a")])

        assert page._card_enrich_token > token_before
        assert page._card_enrich_failed == set()
        assert key_a in page._card_enrichment_cache
        assert key_b not in page._card_enrichment_cache
    finally:
        page.close()


def test_reports_page_reload_open_export_in_workers(tmp_path):
    service = FakeReportService(tmp_path)
    service.reports = [
        ReportInfo(scene="scene_a", app="com.demo.game", platform="Android",
                   devices="serial-1", ctime="2026-01-01-10-00-00"),
        ReportInfo(scene="scene_b", app="com.demo.game", platform="Android",
                   devices="serial-1", ctime="2026-01-01-09-00-00"),
    ]
    report = _report_data("scene_a", tmp_path / "scene_a", logs={})
    service.documents["scene_a"] = report
    service.documents["scene_b"] = _report_data("scene_b", tmp_path / "scene_b", logs={})

    page = ReportsPage(service)
    opened = QSignalSpy(page.reportOpened)
    scenes = QSignalSpy(page.sceneOpened)
    exported = QSignalSpy(page.reportExported)
    try:
        assert service.list_calls == []
        page.reload()
        assert _wait_until(
            lambda: page.table.rowCount() == 2
            and "共 2 个报告" in page.status_label.text()
        )
        assert service.list_threads and service.list_threads[0] != threading.get_ident()
        assert page.table.selected_scene() == "scene_a"

        page.open_report("scene_a")
        assert _wait_until(lambda: opened.count() == 1)
        assert opened.at(0)[0].scene == "scene_a"
        assert scenes.at(0)[0] == "scene_a"
        assert service.load_threads and service.load_threads[0] != threading.get_ident()
        assert "scene_a" in page.log_panel.text()

        destination = tmp_path / "out" / "scene_a_export.zip"
        page.export_report("scene_a", str(destination))
        assert _wait_until(lambda: exported.count() == 1)
        assert exported.at(0)[0] == str(destination)
        assert destination.is_file()
        assert service.export_calls[0] == ("scene_a", str(destination))
        assert service.export_threads[0] != threading.get_ident()
        assert str(destination) in page.log_panel.text()
    finally:
        page.close()


def test_reports_page_load_and_open_errors_are_logged(tmp_path):
    service = FakeReportService(tmp_path)
    service.list_error = RuntimeError("report dir unreadable")
    service.load_errors["bad"] = ValueError("corrupt scene")
    service.documents["bad"] = _report_data("bad")

    page = ReportsPage(service)
    opened = QSignalSpy(page.reportOpened)
    try:
        page.reload()
        assert _wait_until(
            lambda: "report dir unreadable" in page.log_panel.text()
            and "失败" in page.status_label.text()
        )
        assert page.table.rowCount() == 0

        service.list_error = None
        service.reports = [
            ReportInfo(scene="bad", app="com.demo.game", platform="Android")
        ]
        page.reload()
        assert _wait_until(lambda: page.table.rowCount() == 1)
        page.open_report("bad")
        assert _wait_until(lambda: "corrupt scene" in page.log_panel.text())
        assert opened.count() == 0
        assert "失败" in page.status_label.text()
    finally:
        page.close()


def test_reports_page_export_error_is_logged(tmp_path):
    service = FakeReportService(tmp_path)
    service.documents["scene_a"] = _report_data("scene_a", logs={})
    service.export_error = RuntimeError("disk full")
    page = ReportsPage(service)
    exported = QSignalSpy(page.reportExported)
    try:
        page.export_report("scene_a", str(tmp_path / "out.zip"))
        assert _wait_until(lambda: "disk full" in page.log_panel.text())
        assert exported.count() == 0
        assert "失败" in page.status_label.text()
    finally:
        page.close()


def test_reports_page_open_folder_is_injectable(tmp_path):
    scene_dir = _make_frame_report(tmp_path, "scene_a")
    service = FakeReportService(tmp_path)
    opened = []
    page = ReportsPage(
        service, folder_opener=lambda folder: opened.append(folder) or True
    )
    try:
        assert page.open_folder("scene_a") is True
        assert opened == [os.path.abspath(str(scene_dir))]
        assert str(scene_dir) in page.log_panel.text()
    finally:
        page.close()


def test_reports_page_guards_closed_service(tmp_path):
    service = FakeReportService(tmp_path)
    page = ReportsPage(service)
    try:
        service.close()
        page.reload()
        page.open_report("scene_a")
        page.export_report("scene_a", str(tmp_path / "x.zip"))
        _process_events()
        assert "服务已关闭" in page.log_panel.text()
        assert service.list_calls == []
        assert service.load_calls == []
        assert service.export_calls == []
    finally:
        page.close()


# ------------------------------------------------------------ capture detail


def test_capture_detail_frame_renders_analysis_tables(tmp_path):
    scene = "scene_a"
    scene_dir = _make_frame_report(tmp_path, scene)
    report = _report_data(
        scene,
        scene_dir,
        captures=[{"name": "frame.frame-debugger.json", "size": 10, "kind": "frame"}],
    )

    detail = CaptureDetail()
    try:
        detail.set_capture(report, "frame.frame-debugger.json")
        assert detail.kind == "frame"
        assert detail.error == ""
        assert detail.document is not None
        summary = detail.summary
        assert summary["event_count"] == 4
        assert summary["draw_calls"] == 7
        assert summary["vertices"] == 36
        assert summary["indices"] == 54
        assert summary["setpass"] == 5
        assert summary["pass_switches"] == 1
        assert "Draw Calls" in detail.summary_label.text()
        assert "Pass" in detail.summary_label.text()

        tables = detail.tables
        assert tables["passes"].rowCount() == 2
        assert tables["shaders"].rowCount() == 2
        assert tables["render_targets"].rowCount() == 2
        assert tables["textures"].rowCount() == 1
        assert tables["meshes"].rowCount() == 2
        assert tables["events"].rowCount() == 4
        # Shader names flow through to the shader table.
        shader_text = " ".join(
            tables["shaders"].item(row, 0).text()
            for row in range(tables["shaders"].rowCount())
        )
        assert "Unlit/Color" in shader_text
        assert "Shadow/Caster" in shader_text
        # Event table contains kind/pass/vertices columns.
        assert tables["events"].columnCount() >= 9
        assert tables["events"].item(1, 2).text() == "draw"
        assert tables["events"].item(1, 7).text() == "24"
        # Missing preview metadata is skipped silently.
        assert detail.preview_label.isHidden()

        assert detail.event_count == 4
        detail.clear()
        assert detail.kind is None
        assert detail.document is None
        assert detail.error == ""
        assert detail.event_count == 0
        assert detail.status_label.text() == "请选择抓取文件"
    finally:
        detail.close()


def test_capture_detail_frame_loads_screenshot_preview(tmp_path):
    scene = "scene_preview"
    scene_dir = _make_frame_report(tmp_path, scene, preview=True)
    report = _report_data(
        scene,
        scene_dir,
        captures=[{"name": "frame.frame-debugger.json", "size": 10, "kind": "frame"}],
    )
    detail = CaptureDetail()
    try:
        detail.set_capture(report, "frame.frame-debugger.json")
        assert detail.kind == "frame"
        assert not detail.preview_label.isHidden()
        assert detail.preview_label.pixmap() is not None
        assert not detail.preview_label.pixmap().isNull()
        assert "4" in detail.preview_meta_label.text()

        # A preview that points to a missing file is ignored gracefully.
        document = _frame_document(preview_file="gone.png")
        detail.set_document(document)
        assert detail.kind == "frame"
        assert detail.preview_label.isHidden()
    finally:
        detail.close()


def test_capture_detail_memory_capture_renders_without_crashing(tmp_path):
    scene = "scene_mem"
    scene_dir = tmp_path / scene
    _write_result(scene_dir, scene)
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir()
    name = "mem_1.snap"
    build_snapshot(str(unity_dir / name), make_snapshot_entries())
    report = _report_data(
        scene,
        scene_dir,
        captures=[{"name": name, "size": 100, "kind": "memory"}],
    )
    detail = CaptureDetail()
    try:
        detail.set_capture(report, name)
        assert detail.error == ""
        assert detail.kind == "memory"
        assert detail.document is not None
        assert detail.summary_label.text()
        assert "memory_overview" in detail.tables
        assert detail.tables["memory_overview"].rowCount() >= 1
    finally:
        detail.close()


def test_capture_detail_malformed_missing_and_traversal_show_errors(tmp_path):
    scene = "scene_bad"
    scene_dir = tmp_path / scene
    _write_result(scene_dir, scene)
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir()
    (unity_dir / "bad.frame-debugger.json").write_text("not json", encoding="utf-8")
    report = _report_data(scene, scene_dir)
    detail = CaptureDetail()
    try:
        detail.set_capture(report, "bad.frame-debugger.json")
        assert detail.kind is None
        assert detail.error
        assert detail.error in detail.status_label.text()
        assert detail.tables == {}

        detail.set_capture(report, "missing.frame-debugger.json")
        assert detail.error
        assert detail.kind is None
        assert detail.event_count == 0

        detail.set_capture(report, "../result.json")
        assert detail.error
        assert detail.kind is None

        # set_document with an analysis-free document still works.
        detail.set_document(_frame_document())
        assert detail.kind == "frame"
        assert detail.tables["events"].rowCount() == 4
    finally:
        detail.close()


# --------------------------------------------------------- report detail page


def test_report_detail_page_renders_metadata_logs_captures_and_capture(tmp_path):
    scene = "scene_detail"
    scene_dir = _make_frame_report(tmp_path, scene)
    report = _report_data(
        scene,
        scene_dir,
        captures=[
            {"name": "meta.json", "size": 64, "kind": "other"},
            {"name": "frame.frame-debugger.json", "size": 2048, "kind": "frame"},
        ],
    )
    service = FakeReportService(tmp_path)
    service.documents[scene] = report
    page = ReportDetailPage(service)
    back = QSignalSpy(page.backRequested)
    exported = QSignalSpy(page.reportExported)
    try:
        page.set_report(report)
        assert page.title_label.text() == scene
        meta = page.meta_label.text()
        for value in ("com.demo.game", "Android", "serial-1", "2026-01-01-10-00-00"):
            assert value in meta
        assert "时间范围" in meta
        assert "0.00 – 2.00 秒" in meta
        assert page.log_table.rowCount() == len(log_point_counts(report.logs))
        logs_text = " ".join(
            page.log_table.item(row, 0).text()
            for row in range(page.log_table.rowCount())
        )
        assert "CPU" in logs_text
        assert "FPS" in logs_text
        assert page.capture_list.count() == 1
        assert "frame.frame-debugger.json" in page.capture_list.item(0).text()
        assert "meta.json" not in page.log_panel.text()
        assert _wait_until(lambda: page.capture_detail.kind == "frame")
        assert page.capture_detail.tables["events"].rowCount() == 4

        page.back_button.click()
        assert back.count() == 1

        destination = tmp_path / "export" / "scene_detail.html"
        page.export_html(str(destination))
        assert _wait_until(lambda: exported.count() == 1)
        assert exported.at(0)[0] == str(destination)
        assert destination.is_file()
        assert service.html_calls[0] == (scene, str(destination))
        assert service.html_threads[0] != threading.get_ident()
        assert str(destination) in page.log_panel.text()

        service.html_error = RuntimeError("write denied")
        page.export_html(str(tmp_path / "export" / "second.html"))
        assert _wait_until(lambda: "write denied" in page.log_panel.text())
    finally:
        page.close()


def test_report_detail_page_handles_empty_and_partial_reports(tmp_path):
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service)
    try:
        page.set_report(
            ReportData(scene="broken", path="", metadata={}, logs={},
                       captures=[], time_range={})
        )
        assert page.title_label.text() == "broken"
        assert page.log_table.rowCount() == 0
        assert page.capture_list.count() == 0
        assert page.capture_detail.kind is None
        assert page.capture_detail.status_label.text() == "请选择抓取文件"
        assert "未加载" not in page.status_label.text()
        assert page.findChild(QWidget, "reportOverviewSection") is not None
        assert page.findChild(QWidget, "incompleteSection") is not None
        assert page.findChild(QWidget, "evidenceSection") is not None
        assert page.findChild(QWidget, "performanceKpiSection") is None
        assert "不完整" in page.findChild(QLabel, "reportCompletenessLabel").text()
    finally:
        page.close()


def test_report_detail_page_performance_missing_presentation_and_summary(tmp_path):
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service)
    try:
        report = ReportData(
            scene="scene_missing",
            path=str(tmp_path / "scene_missing"),
            metadata={"app": "com.a", "platform": "Android"},
            result={"app": "com.a", "platform": "Android", "model": "normal"},
            logs={},
            captures=[],
            time_range={},
        )
        page.set_report(report)
        section = page.findChild(QWidget, "performanceKpiSection")
        assert section is not None
        assert page.findChild(QWidget, "hotspotSection") is not None
        assert page.findChild(QWidget, "performanceTrendSection") is not None
        labels = [label.text() for label in section.findChildren(QLabel)]
        assert "未采集" in " ".join(labels)
        assert page.findChild(QWidget, "unityKpiSection") is None
        assert "不完整" in page.findChild(QLabel, "reportCompletenessLabel").text()
    finally:
        page.close()


def test_report_detail_page_does_not_mutate_report_metadata(tmp_path):
    service = FakeReportService(tmp_path)
    page = ReportDetailPage(service)
    try:
        report = ReportData(
            scene="scene_meta",
            path="",
            metadata={"app": "com.a"},
            result={"app": "ignored", "platform": "Android"},
            logs={},
            captures=[],
            time_range={},
        )
        page.set_report(report)
        assert report.metadata == {"app": "com.a"}
        assert "Android" in page.meta_label.text()
    finally:
        page.close()


def test_report_detail_page_loads_captures_off_thread_and_discards_stale(tmp_path):
    scene = "scene_async"
    scene_dir = _make_frame_report(tmp_path, scene)
    unity_dir = scene_dir / "unity"
    first_doc = _frame_document()
    first_doc["product_name"] = "First"
    second_doc = _frame_document()
    second_doc["product_name"] = "Second"
    (unity_dir / "first.frame-debugger.json").write_text(
        json.dumps(first_doc), encoding="utf-8"
    )
    (unity_dir / "second.frame-debugger.json").write_text(
        json.dumps(second_doc), encoding="utf-8"
    )
    report = _report_data(
        scene,
        scene_dir,
        captures=[
            {"name": "first.frame-debugger.json", "size": 10, "kind": "frame"},
            {"name": "second.frame-debugger.json", "size": 10, "kind": "frame"},
        ],
    )
    service = FakeReportService(tmp_path)
    service.documents[scene] = report
    started = threading.Event()
    release = threading.Event()
    loader_threads = []

    def blocking_loader(loaded_report, name):
        loader_threads.append(threading.get_ident())
        if name.startswith("first"):
            started.set()
            release.wait(2.0)
            return "frame", first_doc
        return "frame", second_doc

    page = ReportDetailPage(service, capture_loader=blocking_loader)
    try:
        before = time.monotonic()
        page.set_report(report)
        assert time.monotonic() - before < 0.5
        assert started.wait(1.0)
        _process_events(5)
        assert page.capture_detail.kind is None
        assert "正在加载" in page.capture_detail.status_label.text()
        assert loader_threads and loader_threads[0] != threading.get_ident()

        # Selecting a second capture while the first is still loading must not
        # block the GUI thread either, and its result applies immediately.
        page.capture_list.setCurrentRow(1)
        assert _wait_until(
            lambda: page.capture_detail.kind == "frame"
            and page.capture_detail.document is not None
            and page.capture_detail.document.get("product_name") == "Second"
        )
        release.set()
        _process_events(20)
        assert page.capture_detail.document.get("product_name") == "Second"
        assert all(tid != threading.get_ident() for tid in loader_threads)
    finally:
        release.set()
        page.close()


def test_report_detail_page_open_folder_is_injectable(tmp_path):
    scene = "scene_folder"
    scene_dir = _make_frame_report(tmp_path, scene)
    report = _report_data(scene, scene_dir)
    service = FakeReportService(tmp_path)
    opened = []
    page = ReportDetailPage(
        service, folder_opener=lambda folder: opened.append(folder) or True
    )
    try:
        page.set_report(report)
        assert page.open_folder() is True
        assert opened == [os.path.abspath(str(scene_dir))]
        assert str(scene_dir) in page.log_panel.text()
    finally:
        page.close()


# -------------------------------------------------------------- analysis page


def test_analysis_page_loads_charts_switches_metrics_and_empty_data(tmp_path):
    service = FakeReportService(tmp_path)
    service.reports = [
        ReportInfo(scene="scene_a", app="com.demo.game", platform="Android",
                   devices="serial-1", ctime="2026-01-01-10-00-00"),
    ]
    report = _report_data(
        "scene_a",
        tmp_path / "scene_a",
        captures=[
            {"name": "frame.frame-debugger.json", "size": 100, "kind": "frame"}
        ],
    )
    service.documents["scene_a"] = report

    page = AnalysisPage(service)
    loaded = QSignalSpy(page.reportLoaded)
    try:
        assert service.list_calls == []
        page.reload()
        assert _wait_until(
            lambda: page.scene_combo.count() == 1 and page.chart.has_data()
        )
        assert loaded.count() == 1
        assert service.list_threads[0] != threading.get_ident()
        assert service.load_threads[0] != threading.get_ident()
        assert "scene_a" in page.scene_meta_label.text()
        assert page.current_metric_key() == "cpu_app"
        assert page.chart.series()[0][0] == "CPU 应用"
        assert page.stats["CPU 应用"]["max"] == 30.0
        assert "30" in page.stats_label.text()
        assert page.tree.topLevelItemCount() >= 5
        assert page.timeline_table.rowCount() == 1
        assert page.timeline_table.item(0, 0).text() == "frame.frame-debugger.json"

        # Switch metric and verify the chart follows the selection.
        index = page.metric_combo.findData("fps")
        assert index >= 0
        page.metric_combo.setCurrentIndex(index)
        assert _wait_until(lambda: page.chart.series()[0][0] == "FPS")
        assert page.stats["FPS"]["latest"] == 59.0

        # Composite metric with multiple series.
        index = page.metric_combo.findData("gpu_stats")
        assert index >= 0
        page.metric_combo.setCurrentIndex(index)
        assert _wait_until(lambda: len(page.chart.series()) == 2)

        # Metric with no data shows a clear no-data state.
        index = page.metric_combo.findData("unity_correlation")
        assert index >= 0
        page.metric_combo.setCurrentIndex(index)
        assert _wait_until(lambda: not page.chart.has_data())
        assert "无数据" in page.stats_label.text()
    finally:
        page.close()


def test_analysis_page_empty_reports_and_load_error(tmp_path):
    service = FakeReportService(tmp_path)
    page = AnalysisPage(service)
    try:
        page.reload()
        assert _wait_until(lambda: "暂无报告" in page.status_label.text())
        assert page.scene_combo.count() == 0
        assert not page.chart.has_data()

        service.reports = [
            ReportInfo(scene="bad", app="com.demo.game", platform="Android")
        ]
        service.load_errors["bad"] = RuntimeError("report vanished")
        page.reload()
        assert _wait_until(lambda: "report vanished" in page.log_panel.text())
        assert not page.chart.has_data()
    finally:
        page.close()


# --------------------------------------------------------------- compare page


def test_compare_page_compares_two_scenes_into_table_and_chart(tmp_path):
    service = FakeReportService(tmp_path)
    service.reports = [
        ReportInfo(scene="scene_a", app="com.demo.game", platform="Android"),
        ReportInfo(scene="scene_b", app="com.demo.game", platform="Android"),
    ]
    logs_b = _synthetic_logs()
    logs_b["cpu"]["cpuAppData"] = [{"x": 0.0, "y": 40.0}, {"x": 1.0, "y": 50.0}]
    logs_b["fps"]["fps"] = [{"x": 0.0, "y": 30.0}, {"x": 1.0, "y": 31.0}]
    service.documents["scene_a"] = _report_data("scene_a", logs=_synthetic_logs())
    service.documents["scene_b"] = _report_data("scene_b", logs=logs_b)

    page = ComparePage(service)
    compared = QSignalSpy(page.compared)
    try:
        page.ensure_loaded()
        assert _wait_until(lambda: page.report_list.count() == 2)
        assert service.list_calls == [True]
        page.set_scene_selection(["scene_a", "scene_b"])
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: compared.count() == 1)
        assert page.table.rowCount() == 2
        assert page.chart.has_data()
        names = [name for name, _ in page.chart.series()]
        assert any("scene_a" in name for name in names)
        assert any("scene_b" in name for name in names)
        assert service.load_threads
        assert all(tid != threading.get_ident() for tid in service.load_threads)
        assert "CPU 应用" in page.comparable_label.text()
        # Row for scene_b has the avg of 40 and 50.
        rows = [
            [
                page.table.item(row, col).text()
                for col in range(page.table.columnCount())
            ]
            for row in range(page.table.rowCount())
        ]
        scene_b_rows = [row for row in rows if row[0] == "scene_b"]
        assert scene_b_rows and "45" in scene_b_rows[0]

        # Switching metric recalculates the chart/table without reloading.
        index = page.metric_combo.findData("fps")
        assert index >= 0
        page.metric_combo.setCurrentIndex(index)
        assert _wait_until(
            lambda: page.chart.has_data()
            and page.stats.get("scene_b", {}).get("latest") == 31.0
        )
        assert len(service.load_calls) == 2
    finally:
        page.close()


def test_compare_page_validates_scenes_and_reports_load_errors(tmp_path):
    service = FakeReportService(tmp_path)
    service.reports = [
        ReportInfo(scene="scene_a", app="com.demo.game", platform="Android"),
        ReportInfo(scene="scene_b", app="com.demo.game", platform="Android"),
    ]
    service.documents["scene_a"] = _report_data("scene_a")
    service.documents["scene_b"] = _report_data("scene_b")
    service.load_errors["missing"] = ValueError("scene not found: missing")

    page = ComparePage(service)
    try:
        page.compare(["scene_a"])
        assert _wait_until(lambda: "2-8" in page.log_panel.text())
        assert service.load_calls == []

        page.compare(["scene_a", "scene_b", "c3", "c4", "c5", "c6", "c7", "c8", "c9"])
        assert _wait_until(lambda: "2-8" in page.status_label.text())
        assert service.load_calls == []

        page.compare(["scene_a", "missing"])
        assert _wait_until(
            lambda: "scene not found: missing" in page.log_panel.text()
        )
        assert "missing" in page.log_panel.text()
        assert page.table.rowCount() == 1
        assert page.chart.has_data()
    finally:
        page.close()


# -------------------------------------------------------------- settings page


@pytest.fixture
def temp_caches(tmp_path, monkeypatch):
    settings_path = tmp_path / "config" / "apm_settings.json"
    selection_path = tmp_path / "config" / "apm_selection.json"
    monkeypatch.setattr(ApmSettingsCache, "CACHE_PATH", str(settings_path))
    monkeypatch.setattr(ApmSelectionCache, "CACHE_PATH", str(selection_path))
    return settings_path, selection_path


def test_settings_page_load_save_round_trip(tmp_path, temp_caches):
    settings_path, _selection_path = temp_caches
    service = FakeReportService(tmp_path)
    page = SettingsPage(service)
    try:
        assert str(tmp_path) in page.report_dir_label.text()
        assert page.report_dir_label.textInteractionFlags() & Qt.TextSelectableByMouse
        assert page.language_combo.currentData() == "cn"
        assert page.platform_combo.currentText() == "Android"
        assert page.collect_checks["collectCpu"].isChecked()
        assert "暂无" in page.selection_label.text()

        page.language_combo.setCurrentIndex(page.language_combo.findData("en"))
        page.platform_combo.setCurrentText("iOS")
        page.package_edit.setText("com.saved.app")
        page.process_edit.setText("123:com.saved.app:main")
        page.duration_spin.setValue(120)
        page.cpu_warning_spin.setValue(75)
        page.record_max_size_edit.setText("1080")
        page.record_no_audio_check.setChecked(False)
        page.collect_checks["collectCpu"].setChecked(False)
        page.collect_checks["collectGpuStats"].setChecked(True)
        assert page.save() is True
        assert "已保存" in page.status_label.text()
        assert settings_path.is_file()

        stored = json.loads(settings_path.read_text(encoding="utf-8"))
        assert stored["language"] == "en"
        assert stored["platform"] == "iOS"
        assert stored["defaultPackageName"] == "com.saved.app"
        assert stored["duration"] == 120
        assert stored["cpuWarning"] == 75
        assert stored["recordMaxSize"] == "1080"
        assert stored["recordNoAudio"] == "0"
        assert stored["collectCpu"] == "0"
        assert stored["collectGpuStats"] == "1"

        second = SettingsPage(service)
        try:
            assert second.language_combo.currentData() == "en"
            assert second.platform_combo.currentText() == "iOS"
            assert second.package_edit.text() == "com.saved.app"
            assert second.process_edit.text() == "123:com.saved.app:main"
            assert second.duration_spin.value() == 120
            assert second.cpu_warning_spin.value() == 75
            assert second.record_max_size_edit.text() == "1080"
            assert second.record_no_audio_check.isChecked() is False
            assert second.collect_checks["collectCpu"].isChecked() is False
            assert second.collect_checks["collectGpuStats"].isChecked() is True
        finally:
            second.close()
    finally:
        page.close()


def test_settings_page_handles_corrupt_cache_and_selection_clear(tmp_path, temp_caches):
    settings_path, selection_path = temp_caches
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text("{not json", encoding="utf-8")
    selection_path.write_text("[]", encoding="utf-8")

    service = FakeReportService(tmp_path)
    page = SettingsPage(service)
    try:
        assert page.language_combo.currentData() == "cn"
        assert page.platform_combo.currentText() == "Android"
        assert "暂无" in page.selection_label.text()

        ApmSelectionCache.save_selection(
            "Android", "serial-1", package_name="com.persisted.app"
        )
        page.load()
        assert "com.persisted.app" in page.selection_label.text()
        assert "serial-1" in page.selection_label.text()

        assert page.clear_selections() is True
        assert "暂无" in page.selection_label.text()
        assert ApmSelectionCache.load_all() == {}
        assert "已清空" in page.status_label.text()
    finally:
        page.close()


# ------------------------------------------------------- html export service


class _DummyUnity:
    def stop(self, *args, **kwargs):
        return {}

    def finalize(self):
        return None


def _real_service(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report").mkdir(exist_ok=True)
    store = ReportStore()
    return PerfCattleService(
        devices=object(),
        store=store,
        unity=_DummyUnity(),
        selection_cache=ApmSelectionCache,
        event_bus=EventBus(),
    )


def test_build_html_summary_and_service_export_html(tmp_path, monkeypatch):
    report_dir = tmp_path / "report"
    scene_dir = report_dir / "scene_html"
    _write_result(scene_dir, "scene_html")
    _write_logs(scene_dir)
    service = _real_service(tmp_path, monkeypatch)

    summary = build_html_summary(service.store, "Android", "scene_html")
    assert summary["app"] == "com.demo.game"
    assert summary["devices"] == "serial-1"
    assert summary["cpu_charts"]["cpuAppData"]
    assert summary["fps_charts"]
    assert summary["jank_charts"]
    assert summary["unity_correlation_charts"] is not None
    assert summary["time_range"]["max"] >= 1.0
    for key in (
        "cpu_app", "cpu_sys", "mem_total", "mem_peak", "mem_swap", "fps",
        "frame_stability", "jank", "level", "tem", "net_send", "net_recv",
        "gpu", "jank_charts", "gpu_charts", "gpu_stats", "unity_stats_charts",
    ):
        assert key in summary
    assert summary["cpu_app"] == "20.0%"
    assert summary["cpu_sys"] == "40.0%"
    assert summary["mem_total"] == "110.0MB"
    assert summary["mem_peak"] == "120.0MB"
    assert summary["mem_swap"] == "5.0MB"
    assert summary["fps"] == "59FPS"
    assert summary["frame_stability"] not in ("", None, 0)
    assert summary["jank"] == "60/min"
    assert summary["level"] == "90%"
    assert summary["tem"] == "31.5°C"
    assert summary["net_send"] == "1.0MB"
    assert summary["net_recv"] == "2.0MB"
    assert summary["file_read"] == "1.0MB"
    assert summary["file_write"] == "2.0MB"
    assert summary["gpu"] == 42.25
    assert summary["thermal_cpu_avg"] == "45°C"
    assert summary["thermal_gpu_avg"] == 0

    override_summary = build_html_summary(
        service.store,
        "Android",
        "scene_html",
        overrides={"cpu_app": "99%", "cpu_sys": "", "gpu": "88.5"},
    )
    assert override_summary["cpu_app"] == "99%"
    assert override_summary["cpu_sys"] == "40.0%"
    assert override_summary["gpu"] == "88.5"

    destination = tmp_path / "exports" / "scene_html.html"
    path = service.export_html("scene_html", str(destination))
    assert path == str(destination)
    assert destination.is_file()
    html = destination.read_text(encoding="utf-8")
    assert "com.demo.game" in html
    assert "scene_html" in html
    assert "Avg: </div>" not in html
    assert "Max: </div>" not in html
    assert "Final: </div>" not in html
    assert "Avg: 20.0%" in html
    assert "Avg: 42.25%" in html
    assert "Avg: 45°C" in html
    assert "60/min" in html
    assert "1.0MB" in html
    assert "2.0MB" in html

    default_path = service.export_html("scene_html")
    assert Path(default_path).is_file()
    assert Path(default_path).parent == scene_dir

    with pytest.raises(ValueError):
        service.export_html("missing", str(destination))

    ios_dir = report_dir / "scene_ios"
    _write_result(ios_dir, "scene_ios", platform="iOS")
    _write_logs(ios_dir)
    (ios_dir / "battery_current.log").write_text(
        "10:00:01=100\n10:00:02=200\n", encoding="utf-8"
    )
    (ios_dir / "battery_voltage.log").write_text(
        "10:00:01=4000\n", encoding="utf-8"
    )
    (ios_dir / "battery_power.log").write_text(
        "10:00:01=3900\n", encoding="utf-8"
    )
    ios_summary = build_html_summary(service.store, "iOS", "scene_ios")
    assert ios_summary["cpu_app"] == "20.0%"
    assert ios_summary["cpu_sys"] == "40.0%"
    assert ios_summary["mem_total"] == "110.0MB"
    assert ios_summary["mem_peak"] == "120.0MB"
    assert ios_summary["gpu"] == 42.25
    assert ios_summary["fps"] == "59FPS"
    assert ios_summary["frame_stability"] not in ("", None, 0)
    assert ios_summary["tem"] == 31
    assert ios_summary["current"] == 150
    assert ios_summary["voltage"] == 4000
    assert ios_summary["power"] == 3900
    assert ios_summary["net_send"] == "1.0MB"
    assert ios_summary["net_recv"] == "2.0MB"

    ios_dest = tmp_path / "exports" / "scene_ios.html"
    service.export_html("scene_ios", str(ios_dest))
    assert ios_dest.is_file()
    ios_html = ios_dest.read_text(encoding="utf-8")
    assert "Avg: </div>" not in ios_html
    assert "Final: </div>" not in ios_html
    assert "Avg: 20.0%" in ios_html
    assert "Avg: 42.25%" in ios_html
    assert "Avg: 150mA" in ios_html
    assert "Avg: 4000mW" in ios_html
    assert "Avg: 3900mV" in ios_html
    assert "Final: 31" in ios_html
    assert "1.0MB" in ios_html
    assert "2.0MB" in ios_html


def test_build_html_summary_propagates_store_errors(tmp_path, monkeypatch):
    report_dir = tmp_path / "report"
    scene_dir = report_dir / "scene_err"
    _write_result(scene_dir, "scene_err")
    _write_logs(scene_dir)
    service = _real_service(tmp_path, monkeypatch)

    def fail(*_args, **_kwargs):
        raise RuntimeError("fps log unreadable")

    monkeypatch.setattr(service.store, "getFpsLog", fail)
    with pytest.raises(RuntimeError, match="fps log unreadable"):
        build_html_summary(service.store, "Android", "scene_err")
    with pytest.raises(RuntimeError, match="fps log unreadable"):
        service.export_html("scene_err", str(tmp_path / "out.html"))


def test_desktop_pages_import_does_not_import_flask():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["QT_QPA_PLATFORM"] = "offscreen"
    code = (
        "import sys; "
        "import perfcattle.desktop.main_window; "
        "import perfcattle.desktop.pages.reports_page; "
        "import perfcattle.desktop.pages.report_detail_page; "
        "import perfcattle.desktop.pages.analysis_page; "
        "import perfcattle.desktop.pages.compare_page; "
        "import perfcattle.desktop.pages.settings_page; "
        "import perfcattle.desktop.widgets.capture_detail; "
        "import perfcattle.desktop.widgets.charts; "
        "import perfcattle.desktop.widgets.report_table; "
        "assert 'flask' not in sys.modules, 'flask imported'; "
        "print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


# ------------------------------------------------------------------ main window


def test_main_window_wires_real_pages_navigation_and_back(tmp_path):
    from perfcattle.desktop.main_window import MainWindow

    service = FakeReportService(tmp_path)
    service.reports = [
        ReportInfo(scene="scene_a", app="com.demo.game", platform="Android",
                   devices="serial-1", ctime="2026-01-01-10-00-00")
    ]
    service.documents["scene_a"] = _report_data(
        "scene_a",
        captures=[{"name": "frame.frame-debugger.json", "size": 1, "kind": "frame"}],
    )
    window = MainWindow(service)
    try:
        labels = [
            window.nav_list.item(index).text()
            for index in range(window.nav_list.count())
        ]
        assert labels == ["实时采集", "报告", "分析", "对比", "设置"]
        assert window.stack.count() == 5
        assert window.stack.widget(1) is window.reports_stack
        assert window.reports_stack.widget(0) is window.reports_page
        assert window.reports_stack.widget(1) is window.report_detail_page
        assert isinstance(window.analysis_page, AnalysisPage)
        assert isinstance(window.compare_page, ComparePage)
        assert isinstance(window.settings_page, SettingsPage)
        # Construction must not touch reports/devices.
        assert service.list_calls == []
        assert service.load_calls == []

        window.nav_list.setCurrentRow(1)
        assert _wait_until(lambda: window.reports_page.table.rowCount() == 1)
        assert window.reports_stack.currentWidget() is window.reports_page

        window.reports_page.open_report("scene_a")
        assert _wait_until(
            lambda: window.reports_stack.currentWidget()
            is window.report_detail_page
            and window.report_detail_page.title_label.text() == "scene_a"
        )
        window.report_detail_page.back_button.click()
        assert window.reports_stack.currentWidget() is window.reports_page

        window.nav_list.setCurrentRow(2)
        assert _wait_until(lambda: window.analysis_page.scene_combo.count() == 1)
        window.nav_list.setCurrentRow(3)
        assert _wait_until(lambda: window.compare_page.report_list.count() == 1)
        window.nav_list.setCurrentRow(4)
        assert window.stack.currentWidget() is window.settings_page
    finally:
        window.close()
    assert service.closed == 1


def test_reports_page_table_view_enriches_anomaly_count_and_metadata(tmp_path):
    class _Runner:
        def __init__(self):
            self.calls = []

        def __call__(self, fn, *, on_result=None, on_error=None):
            self.calls.append((fn, on_result))
            return object()

    service = FakeReportService(tmp_path)
    report = _report_data("scene_a", logs={})
    report.presentation = _card_presentation(
        fps=28.5,
        health="critical",
        summary="补全摘要",
        hotspots=[{}, {}],
        report_type="performance",
    )
    service.documents["scene_a"] = report
    runner = _Runner()
    page = ReportsPage(service, worker_runner=runner)
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_a",
                app="com.demo.game",
                platform="Android",
                ctime="t-a",
                report_type="performance",
                health="good",
                summary="列表摘要",
                anomaly_count=None,
                completeness={"status": "complete", "coverage": 1.0},
            )
        ])
        assert page.view_mode == "table"
        assert page.table.table.item(0, 8).text() == "未采集"
        assert runner.calls, "table view must schedule report enrichment"

        fn, on_result = runner.calls[0]
        on_result(fn())
        assert page.table.table.item(0, 8).text() == "2"
        assert page.table.table.item(0, 6).text() == "严重"
        assert page.table.table.item(0, 7).text() == "补全摘要"
        assert service.load_calls == ["scene_a"]

        # Enriched health filter matches the refreshed row.
        page.set_health_filter("good")
        assert page.table.rowCount() == 0
        page.set_health_filter("critical")
        assert page.table.rowCount() == 1
        page.toggle_view("card")
        assert "异常数: 2" in page.card_view.card_for("scene_a").text()
        assert "严重" in page.card_view.card_for("scene_a").text()
    finally:
        page.close()


def test_reports_page_enrichment_builds_presentation_in_worker_thread(
    tmp_path, monkeypatch
):
    import perfcattle.report.presentation as presentation_module

    main_thread = threading.get_ident()
    build_threads = []
    original_build = presentation_module.build_presentation

    def tracked_build(*args, **kwargs):
        build_threads.append(threading.get_ident())
        return original_build(*args, **kwargs)

    monkeypatch.setattr(presentation_module, "build_presentation", tracked_build)
    service = FakeReportService(tmp_path)
    report = _report_data("scene_a", logs={})
    report.presentation = {}
    service.documents["scene_a"] = report
    page = ReportsPage(service)
    try:
        page._apply_reports([ReportInfo(scene="scene_a", ctime="t-a")])
        assert _wait_until(
            lambda: len(page._card_enrichment_cache) == 1
            and not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        assert build_threads
        assert all(tid != main_thread for tid in build_threads)
    finally:
        page.close()


def test_reports_page_table_view_footer_loads_more_and_finishes(tmp_path):
    service = FakeReportService(tmp_path)
    for index in range(4):
        report = _report_data("scene_{}".format(index), logs={})
        report.presentation = _card_presentation(
            fps=20.0 + index, report_type="performance"
        )
        service.documents["scene_{}".format(index)] = report
    page = ReportsPage(service)
    page.CARD_ENRICH_BATCH_SIZE = 2
    try:
        page._apply_reports([
            ReportInfo(
                scene="scene_{}".format(index),
                ctime="t-{}".format(index),
                report_type="performance",
            )
            for index in range(4)
        ])
        assert page.view_mode == "table"
        assert not page.card_footer.isHidden()
        assert _wait_until(
            lambda: len(page._card_enrichment_cache) == 2
            and not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        assert not page.card_footer.isHidden()
        assert "2" in page.card_enrich_status_label.text()
        page.load_more_button.click()
        assert _wait_until(
            lambda: len(page._card_enrichment_cache) == 4
            and not page._card_enrich_pending
            and not page._card_enrich_inflight
        )
        assert _wait_until(lambda: page.card_footer.isHidden())
        assert all(
            page.table.table.item(row, 8).text() != "未采集"
            for row in range(page.table.rowCount())
        )
    finally:
        page.close()
