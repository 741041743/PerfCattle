"""Tests for unified PK / multi-report comparison summaries."""
from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from perfcattle.application import ReportData, ReportInfo
from perfcattle.desktop.pages.analysis_page import AnalysisPage
from perfcattle.desktop.pages.compare_page import ComparePage
from perfcattle.report.presentation import compare_hotspots, compare_kpis


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(predicate, timeout=4.0):
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while True:
        app.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


def report(scene, hotspots=None, report_type="performance", **kpis):
    """Build a minimal report object understood by the comparison helpers."""
    presentation = {
        "report_type": report_type,
        "health": "warning",
        "completeness": {"status": "complete", "coverage": 1.0},
        "kpis": [
            {"key": key, "value": value, "unit": unit}
            for key, value, unit in _kpi_items(kpis)
        ],
        "charts": {},
        "compositions": {},
        "hotspots": list(hotspots or []),
        "evidence": [],
        "recommendations": [],
        "summary": "",
    }
    return {"scene": scene, "presentation": presentation}


def _kpi_items(kpis):
    units = {
        "memory_peak": "MB",
        "memory_growth": "MB",
        "thermal_peak": "°C",
        "cpu_p95": "%",
        "gpu_p95": "%",
        "render_p95": "ms",
        "fps_avg": "fps",
        "fps_p1": "fps",
        "jank_count": "次",
    }
    for key, value in kpis.items():
        yield key, value, units.get(key, "")


# -------------------------------------------------------------- compare_kpis


def test_compare_kpis_marks_memory_regression():
    rows = compare_kpis(
        [
            report("base", memory_peak=100),
            report("new", memory_peak=125),
        ],
        baseline_scene="base",
    )
    row = next(item for item in rows if item["metric"] == "memory_peak")
    assert row["baseline"] == 100
    assert row["current"] == 125
    assert row["delta"] == 25
    assert row["delta_percent"] == 25
    assert row["status"] == "regression"
    assert row["threshold"] == pytest.approx(5.0)
    assert row["scene"] == "new"
    assert row["baseline_scene"] == "base"
    assert row["unit"] == "MB"


def test_compare_kpis_directions_follow_metric_semantics():
    rows = compare_kpis(
        [
            report(
                "base",
                fps_avg=60,
                fps_p1=45,
                cpu_p95=40,
                gpu_p95=50,
                render_p95=10,
                jank_count=2,
                thermal_peak=40,
                memory_peak=100,
            ),
            report(
                "new",
                fps_avg=70,
                fps_p1=35,
                cpu_p95=50,
                gpu_p95=40,
                render_p95=12,
                jank_count=4,
                thermal_peak=46,
                memory_peak=90,
            ),
        ],
        baseline_scene="base",
    )
    by_metric = {item["metric"]: item for item in rows}
    assert by_metric["fps_avg"]["status"] == "improvement"
    assert by_metric["fps_avg"]["delta"] == 10
    assert by_metric["fps_avg"]["delta_percent"] == pytest.approx(16.67, abs=0.01)
    assert by_metric["fps_p1"]["status"] == "regression"
    assert by_metric["cpu_p95"]["status"] == "regression"
    assert by_metric["gpu_p95"]["status"] == "improvement"
    assert by_metric["render_p95"]["status"] == "regression"
    assert by_metric["jank_count"]["status"] == "regression"
    assert by_metric["thermal_peak"]["status"] == "regression"
    assert by_metric["memory_peak"]["status"] == "improvement"


def test_compare_kpis_handles_missing_values_as_not_available():
    rows = compare_kpis(
        [
            report("base", memory_peak=100, cpu_p95=40),
            report("new", memory_peak=None),
        ],
        baseline_scene="base",
    )
    by_metric = {item["metric"]: item for item in rows}
    missing_current = by_metric["memory_peak"]
    assert missing_current["baseline"] == 100
    assert missing_current["current"] is None
    assert missing_current["delta"] is None
    assert missing_current["delta_percent"] is None
    assert missing_current["status"] == "not_available"

    missing_baseline = by_metric["cpu_p95"]
    assert missing_baseline["baseline"] == 40
    assert missing_baseline["current"] is None
    assert missing_baseline["status"] == "not_available"


def test_compare_kpis_does_not_treat_missing_as_zero():
    rows = compare_kpis(
        [
            report("base"),
            report("new", memory_peak=0),
        ],
        baseline_scene="base",
    )
    row = next(item for item in rows if item["metric"] == "memory_peak")
    assert row["status"] == "not_available"
    assert row["current"] == 0
    assert row["baseline"] is None
    assert row["delta"] is None


def test_compare_kpis_threshold_marks_small_changes_unchanged():
    rows = compare_kpis(
        [
            report("base", memory_peak=100),
            report("new", memory_peak=102),
        ],
        baseline_scene="base",
    )
    row = next(item for item in rows if item["metric"] == "memory_peak")
    assert row["delta"] == 2
    assert row["delta_percent"] == 2
    assert row["status"] == "unchanged"


def test_compare_kpis_zero_baseline_has_no_percent():
    rows = compare_kpis(
        [
            report("base", jank_count=0),
            report("new", jank_count=1),
        ],
        baseline_scene="base",
    )
    row = next(item for item in rows if item["metric"] == "jank_count")
    assert row["delta"] == 1
    assert row["delta_percent"] is None
    assert row["status"] == "regression"


def test_compare_kpis_supports_multiple_reports_and_ignores_baseline_row():
    rows = compare_kpis(
        [
            report("base", memory_peak=100),
            report("run_a", memory_peak=80),
            report("run_b", memory_peak=140),
        ],
        baseline_scene="base",
    )
    assert {item["scene"] for item in rows} == {"run_a", "run_b"}
    assert all(item["metric"] == "memory_peak" for item in rows)
    by_scene = {item["scene"]: item for item in rows}
    assert by_scene["run_a"]["status"] == "improvement"
    assert by_scene["run_b"]["status"] == "regression"
    assert by_scene["run_b"]["delta"] == 40
    assert by_scene["run_b"]["delta_percent"] == 40


def test_compare_kpis_baseline_can_be_changed():
    reports = [
        report("base", memory_peak=100),
        report("new", memory_peak=125),
    ]
    rows = compare_kpis(reports, baseline_scene="new")
    row = next(item for item in rows if item["metric"] == "memory_peak")
    assert row["scene"] == "base"
    assert row["baseline"] == 125
    assert row["current"] == 100
    assert row["delta"] == -25
    assert row["delta_percent"] == -20
    assert row["status"] == "improvement"


def test_compare_kpis_accepts_report_data_objects_with_presentations():
    base = ReportData(scene="base", presentation=report("base", memory_peak=100)["presentation"])
    new = ReportData(scene="new", presentation=report("new", memory_peak=130)["presentation"])
    rows = compare_kpis([base, new], baseline_scene="base")
    row = next(item for item in rows if item["metric"] == "memory_peak")
    assert row["status"] == "regression"
    assert row["delta"] == 30


def test_compare_kpis_builds_presentation_from_raw_logs():
    def data(scene, fps_values):
        return {
            "scene": scene,
            "result": {"app": "demo", "platform": "Android", "model": "normal"},
            "logs": {"fps": {"fps": fps_values, "jank": []}},
            "captures": [],
        }

    rows = compare_kpis(
        [
            data("base", [{"x": 0, "y": 60}, {"x": 1, "y": 60}]),
            data("new", [{"x": 0, "y": 30}, {"x": 1, "y": 30}]),
        ],
        baseline_scene="base",
    )
    row = next(item for item in rows if item["metric"] == "fps_avg")
    assert row["baseline"] == pytest.approx(60.0)
    assert row["current"] == pytest.approx(30.0)
    assert row["status"] == "regression"


def test_compare_kpis_missing_baseline_returns_empty():
    assert compare_kpis([report("base", memory_peak=100)], baseline_scene="missing") == []
    assert compare_kpis([], baseline_scene="base") == []


# ----------------------------------------------------------- compare_hotspots


def _hotspot(kind, value, label=None, risk=None):
    item = {
        "type": kind,
        "label": label or kind,
        "time": 1.0,
        "value": value,
        "unit": "fps" if kind == "slow_frame" else ("°C" if kind == "thermal" else "次"),
        "risk": risk or ("critical" if kind == "thermal" and value >= 50 else "warning"),
        "threshold": 30 if kind == "slow_frame" else 45,
    }
    return item


def test_compare_hotspots_ranks_regressions_and_supports_top_n():
    base = report(
        "base",
        hotspots=[
            _hotspot("slow_frame", 25),
            _hotspot("thermal", 44, label="CPU"),
            _hotspot("jank", 1),
        ],
    )
    new = report(
        "new",
        hotspots=[
            _hotspot("slow_frame", 18),
            _hotspot("slow_frame", 20),
            _hotspot("slow_frame", 22),
            _hotspot("thermal", 52, label="CPU"),
            _hotspot("jank", 3),
        ],
    )
    rows = compare_hotspots([base, new], baseline_scene="base")
    assert rows
    assert all(row["status"] == "regression" for row in rows[:3])
    scenes = {row["scene"] for row in rows}
    assert scenes == {"new"}
    scores = [row["score"] for row in rows]
    assert scores == sorted(scores, reverse=True)
    top = compare_hotspots([base, new], baseline_scene="base", top_n=2)
    assert len(top) == 2
    by_type = {row["type"]: row for row in rows}
    assert by_type["slow_frame"]["baseline_count"] == 1
    assert by_type["slow_frame"]["count"] == 3
    assert by_type["slow_frame"]["count_delta"] == 2
    assert by_type["thermal"]["baseline_value"] == 44
    assert by_type["thermal"]["value"] == 52
    assert by_type["thermal"]["delta"] == 8


def test_compare_hotspots_marks_improvements_and_unchanged():
    base = report(
        "base",
        hotspots=[_hotspot("thermal", 52, label="CPU"), _hotspot("jank", 3)],
    )
    improved = report(
        "new",
        hotspots=[_hotspot("thermal", 40, label="CPU")],
    )
    rows = compare_hotspots([base, improved], baseline_scene="base")
    by_type = {row["type"]: row for row in rows}
    assert by_type["thermal"]["status"] == "improvement"
    assert by_type["jank"]["status"] == "improvement"


def test_compare_hotspots_missing_data_is_not_available():
    base = report("base", hotspots=[_hotspot("slow_frame", 20)])
    new = {
        "scene": "new",
        "presentation": {
            "report_type": "incomplete",
            "completeness": {"status": "incomplete"},
            "kpis": [],
            "hotspots": [],
        },
    }
    rows = compare_hotspots([base, new], baseline_scene="base")
    slow = next(row for row in rows if row["type"] == "slow_frame")
    assert slow["status"] == "not_available"
    assert slow["baseline_count"] == 1
    assert slow["count"] is None


def test_compare_hotspots_incomplete_baseline_is_not_available():
    base = {
        "scene": "base",
        "presentation": {
            "report_type": "incomplete",
            "completeness": {"status": "incomplete"},
            "kpis": [],
            "hotspots": [],
        },
    }
    new = report("new", hotspots=[_hotspot("jank", 2)])
    rows = compare_hotspots([base, new], baseline_scene="base")
    assert rows
    assert all(row["status"] == "not_available" for row in rows)


# ------------------------------------------------------------- compare page


class FakeReportService:
    def __init__(self):
        from PySide6.QtCore import QObject, QThreadPool

        class _Service(QObject):
            pass

        self._obj = _Service()
        self.reports = []
        self.documents = {}
        self.load_errors = {}
        self.load_calls = []
        self.list_calls = []
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)
        self.is_closed = False

    def __getattr__(self, name):
        if name in ("eventReceived", "errorOccurred"):
            return getattr(self._obj, name)
        raise AttributeError(name)

    def list_reports(self):
        self.list_calls.append(True)
        return list(self.reports)

    def load_report(self, scene):
        self.load_calls.append(scene)
        if scene in self.load_errors:
            raise self.load_errors[scene]
        if scene not in self.documents:
            raise ValueError("scene not found: {}".format(scene))
        return self.documents[scene]


def _logs(fps=60.0, jank=0.0, mem=100.0, cpu=20.0):
    return {
        "cpu": {
            "cpuAppData": [{"x": 0.0, "y": cpu}, {"x": 1.0, "y": cpu}],
            "cpuSysData": [],
        },
        "mem": {"memTotalData": [{"x": 0.0, "y": mem}, {"x": 1.0, "y": mem}]},
        "fps": {
            "fps": [{"x": 0.0, "y": fps}, {"x": 1.0, "y": fps}],
            "jank": [{"x": 0.0, "y": jank}],
        },
        "thermal": {
            "thermal": {"CPU": [{"x": 0.0, "y": 40.0}, {"x": 1.0, "y": 41.0}]}
        },
        "gpu": {"gpu": []},
    }


def _report_data(scene, logs, metadata=None):
    if metadata is None:
        metadata = {
            "app": "com.demo.game",
            "platform": "Android",
            "devices": "serial-1",
            "ctime": "2026-01-01-10-00-00",
        }
    return ReportData(
        scene=scene,
        path="",
        metadata=metadata,
        result=dict(metadata),
        logs=logs,
        captures=[],
        time_range={"min": 0.0, "max": 1.0},
    )


def test_compare_page_shows_baseline_diff_cards_table_and_hotspots():
    service = FakeReportService()
    service.reports = [
        ReportInfo(scene="scene_b", app="com.demo.game", platform="Android"),
        ReportInfo(scene="scene_a", app="com.demo.game", platform="Android"),
    ]
    service.documents["scene_a"] = _report_data(
        "scene_a", _logs(fps=60.0, mem=100.0, jank=0.0)
    )
    service.documents["scene_b"] = _report_data(
        "scene_b", _logs(fps=30.0, mem=125.0, jank=2.0)
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.baseline_combo.count() == 2)
        assert _wait_until(lambda: page.diff_table.rowCount() > 0)
        assert page.baseline_scene() == "scene_a"
        assert page.diff_table.rowCount() == len(page.diff_rows)
        assert page.hotspot_table.rowCount() == len(page.hotspot_rows)

        metric_by_label = {}
        for row in range(page.diff_table.rowCount()):
            label = page.diff_table.item(row, 1).text()
            metric_by_label[label] = [
                page.diff_table.item(row, col).text()
                for col in range(page.diff_table.columnCount())
            ]
        memory_row = next(
            (cells for label, cells in metric_by_label.items() if label.startswith("内存峰值")),
            None,
        )
        assert memory_row is not None
        assert "100" in memory_row
        assert "125" in memory_row
        assert any("退化" in cell or "regression" in cell.lower() for cell in memory_row)

        assert page.kpi_diff_cards
        texts = []
        for card in page.kpi_diff_cards:
            from PySide6.QtWidgets import QLabel

            texts.extend(label.text() for label in card.findChildren(QLabel))
        joined = " ".join(texts)
        assert "内存峰值" in joined or "memory_peak" in joined
        assert "退化" in joined

        assert page.hotspot_table.rowCount() >= 1
        hotspot_texts = [
            page.hotspot_table.item(row, 1).text()
            for row in range(page.hotspot_table.rowCount())
        ]
        assert hotspot_texts

        # Changing baseline re-renders comparison without reloading reports.
        index = page.baseline_combo.findData("scene_b")
        assert index >= 0
        page.baseline_combo.setCurrentIndex(index)
        assert _wait_until(lambda: page.baseline_scene() == "scene_b")
        assert len(service.load_calls) == 2
        assert any(row["scene"] == "scene_a" for row in page.diff_rows)
        assert any(
            row["metric"] == "memory_peak" and row["status"] == "improvement"
            for row in page.diff_rows
        )
    finally:
        page.close()


def test_compare_page_keeps_chart_table_and_allows_set_baseline():
    service = FakeReportService()
    service.documents["scene_a"] = _report_data("scene_a", _logs(fps=60.0))
    service.documents["scene_b"] = _report_data("scene_b", _logs(fps=50.0))
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"], metric="fps")
        assert _wait_until(lambda: page.chart.has_data() and page.diff_table.rowCount() > 0)
        assert page.table.rowCount() == 2
        assert page.set_baseline("scene_b") is True
        assert _wait_until(lambda: page.baseline_scene() == "scene_b")
        assert page.set_baseline("missing") is False
    finally:
        page.close()


def test_compare_page_rejects_mismatched_app_or_platform():
    service = FakeReportService()
    service.documents["scene_a"] = _report_data(
        "scene_a", _logs(), metadata={"app": "com.a", "platform": "Android"}
    )
    service.documents["scene_b"] = _report_data(
        "scene_b", _logs(), metadata={"app": "com.b", "platform": "Android"}
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: "不一致" in page.log_panel.text())
        assert _wait_until(lambda: page.baseline_combo.count() == 1)
        assert "scene_b" not in page._reports
        assert page.baseline_scene() == "scene_a"
    finally:
        page.close()


def test_compare_page_diff_labels_translate():
    from perfcattle.desktop import i18n

    service = FakeReportService()
    service.documents["scene_a"] = _report_data("scene_a", _logs(mem=100.0))
    service.documents["scene_b"] = _report_data("scene_b", _logs(mem=125.0))
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() > 0)
        i18n.set_language("en")
        i18n.apply_language(page)
        headers = [
            page.diff_table.horizontalHeaderItem(col).text()
            for col in range(page.diff_table.columnCount())
        ]
        assert "Baseline" in headers
        assert "Status" in headers
        assert "Regression" in page.diff_table.item(
            page.diff_table.rowCount() - 1, headers.index("Status")
        ).text() or any(
            "Regression" in page.diff_table.item(row, headers.index("Status")).text()
            for row in range(page.diff_table.rowCount())
        )
    finally:
        i18n.set_language("cn")
        page.close()


# --------------------------------------------------------- analysis page PK


def test_analysis_page_pk_report_uses_unified_comparison(tmp_path):
    service = FakeReportService()
    scene_dir = tmp_path / "pk_scene"
    scene_dir.mkdir()
    (scene_dir / "cpu_app1.log").write_text("10:00:00=10\n10:00:01=20\n", encoding="utf-8")
    (scene_dir / "cpu_app2.log").write_text("10:00:00=30\n10:00:01=40\n", encoding="utf-8")
    (scene_dir / "mem1.log").write_text("10:00:00=100\n10:00:01=110\n", encoding="utf-8")
    (scene_dir / "mem2.log").write_text("10:00:00=130\n10:00:01=140\n", encoding="utf-8")
    (scene_dir / "fps1.log").write_text("10:00:00=60\n10:00:01=60\n", encoding="utf-8")
    (scene_dir / "fps2.log").write_text("10:00:00=55\n10:00:01=58\n", encoding="utf-8")
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "model": "pk",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    report_data = ReportData(
        scene="pk_scene",
        path=str(scene_dir),
        metadata=metadata,
        result=dict(metadata),
        logs={},
        captures=[],
        time_range={"min": 0.0, "max": 1.0},
    )
    service.reports = [
        ReportInfo(
            scene="pk_scene",
            app="com.demo.game",
            platform="Android",
            ctime="2026-01-01-10-00-00",
        )
    ]
    service.documents["pk_scene"] = report_data
    page = AnalysisPage(service)
    try:
        page.reload()
        assert _wait_until(lambda: page.pk_diff_table.rowCount() > 0)
        assert page.pk_diff_table.isHidden() is False
        rows = page.pk_diff_table.rowCount()
        metrics = [
            page.pk_diff_table.item(row, 0).text() for row in range(rows)
        ]
        assert any("CPU" in metric or "内存" in metric or "FPS" in metric for metric in metrics)
        assert page.pk_rows
    finally:
        page.close()
