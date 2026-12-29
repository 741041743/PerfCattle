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
    assert row["threshold_applicable"] is False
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


def test_compare_kpis_threshold_boundary_nan_unknown_and_duplicate_scene():
    boundary = compare_kpis(
        [
            report("base", memory_peak=100, coverage=0.8),
            report("new", memory_peak=105, coverage=0.85),
        ],
        baseline_scene="base",
    )
    by_metric = {row["metric"]: row for row in boundary}
    assert by_metric["memory_peak"]["delta_percent"] == 5
    assert by_metric["memory_peak"]["status"] == "regression"
    assert by_metric["coverage"]["delta"] == pytest.approx(0.05)
    assert by_metric["coverage"]["status"] == "improvement"

    below = compare_kpis(
        [
            report("base", memory_peak=100),
            report("new", memory_peak=104.9),
        ],
        baseline_scene="base",
    )
    assert next(
        row for row in below if row["metric"] == "memory_peak"
    )["status"] == "unchanged"

    base = report("base", memory_peak=100)
    base["presentation"]["kpis"].append(
        {"key": "custom_metric", "value": 10, "unit": "x"}
    )
    new = report("new", memory_peak=float("nan"))
    new["presentation"]["kpis"].append(
        {"key": "custom_metric", "value": 20, "unit": "x"}
    )
    rows = compare_kpis([base, new], baseline_scene="base")
    by_metric = {row["metric"]: row for row in rows}
    assert by_metric["memory_peak"]["status"] == "not_available"
    assert by_metric["custom_metric"]["delta"] == 10
    assert by_metric["custom_metric"]["status"] == "changed"
    assert by_metric["custom_metric"]["label"] == "custom_metric"

    non_numeric = report("new", memory_peak="not-a-number")
    rows = compare_kpis([base, non_numeric], baseline_scene="base")
    assert next(
        row for row in rows if row["metric"] == "memory_peak"
    )["status"] == "not_available"

    duplicates = compare_kpis(
        [
            report("base", memory_peak=100),
            report("new", memory_peak=110),
            {"scene": "new", "memory_peak": 200},
        ],
        baseline_scene="base",
    )
    memory_rows = [
        row for row in duplicates if row["metric"] == "memory_peak"
    ]
    assert len(memory_rows) == 1
    assert memory_rows[0]["current"] == 110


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


def test_compare_kpis_missing_baseline_reports_not_available():
    rows = compare_kpis(
        [report("base", memory_peak=100)], baseline_scene="missing"
    )
    assert rows
    assert all(row["status"] == "not_available" for row in rows)
    row = next(item for item in rows if item["metric"] == "memory_peak")
    assert row["baseline"] is None
    assert row["current"] == 100
    assert row["baseline_scene"] == "missing"
    assert row["baseline_available"] is False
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


def test_compare_hotspots_report_level_not_available_when_no_keys():
    base = report("base")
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
    assert rows
    assert rows[0]["scene"] == "new"
    assert rows[0]["type"] == "report"
    assert rows[0]["status"] == "not_available"
    assert rows[0]["baseline_available"] is True
    assert rows[0]["current_available"] is False


def test_compare_hotspots_missing_baseline_reports_not_available():
    rows = compare_hotspots(
        [report("base", hotspots=[_hotspot("jank", 2)])],
        baseline_scene="missing",
    )
    assert rows
    assert all(row["status"] == "not_available" for row in rows)
    assert all(row["baseline_available"] is False for row in rows)


def test_compare_hotspots_full_series_count_and_instances_not_truncated():
    def logs(values):
        return {
            "fps": {
                "fps": [
                    {"x": float(index), "y": value}
                    for index, value in enumerate(values)
                ],
                "jank": [],
            }
        }

    base = {
        "scene": "base",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": logs([20.0] * 10),
        "captures": [],
    }
    new = {
        "scene": "new",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": logs([20.0] * 30),
        "captures": [],
    }
    rows = compare_hotspots([base, new], baseline_scene="base")
    slow = next(row for row in rows if row["type"] == "slow_frame")
    assert slow["baseline_count"] == 10
    assert slow["count"] == 30
    assert slow["count_delta"] == 20
    assert slow["status"] == "regression"
    assert slow["instances"]
    assert "time" in slow["instances"][0]
    assert slow["time"] is not None
    assert slow["worst_time"] is not None


def test_compare_hotspots_count_drop_with_value_regression_is_regression():
    base = report(
        "base",
        hotspots=[
            _hotspot("thermal", 45, label="CPU"),
            _hotspot("thermal", 46, label="CPU"),
        ],
    )
    new = report(
        "new",
        hotspots=[
            _hotspot("thermal", 55, label="CPU", risk="critical"),
        ],
    )
    rows = compare_hotspots([base, new], baseline_scene="base")
    row = next(row for row in rows if row["type"] == "thermal")
    assert row["count_delta"] == -1
    assert row["value"] == 55
    assert row["status"] == "regression"


def test_compare_hotspots_top_n_prefers_regressions():
    base = report(
        "base",
        hotspots=[
            _hotspot("thermal", 52, label="CPU"),
            _hotspot("jank", 3),
        ],
    )
    new = report(
        "new",
        hotspots=[
            _hotspot("thermal", 40, label="CPU"),
            _hotspot("jank", 4),
        ],
    )
    rows = compare_hotspots([base, new], baseline_scene="base", top_n=5)
    assert rows[0]["status"] == "regression"
    top = compare_hotspots([base, new], baseline_scene="base", top_n=1)
    assert len(top) == 1
    assert top[0]["type"] == "jank"
    assert top[0]["status"] == "regression"


def test_compare_hotspots_partial_report_missing_fps_channel_is_not_available():
    base = {
        "scene": "base",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "cpu": {"cpuAppData": [{"x": 0, "y": 10.0}]},
            "mem": {"memTotalData": [{"x": 0, "y": 100.0}]},
            "fps": {
                "fps": [
                    {"x": float(index), "y": 20.0} for index in range(10)
                ],
                "jank": [],
            },
        },
        "captures": [],
    }
    current = {
        "scene": "new",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "cpu": {"cpuAppData": [{"x": 0, "y": 10.0}]},
            "mem": {"memTotalData": [{"x": 0, "y": 120.0}]},
        },
        "captures": [],
    }
    rows = compare_hotspots([base, current], baseline_scene="base")
    slow = next(row for row in rows if row["type"] == "slow_frame")
    assert slow["status"] == "not_available"
    assert slow["baseline_count"] == 10
    assert slow["count"] is None
    assert slow["current_available"] is False
    assert slow["unavailable_side"] == "current"


def test_compare_hotspots_capture_and_performance_mixed_is_not_available():
    perf = {
        "scene": "perf",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "fps": {
                "fps": [{"x": 0.0, "y": 20.0}, {"x": 1.0, "y": 20.0}],
                "jank": [],
            }
        },
        "captures": [],
    }
    capture = {
        "scene": "gpu_cap",
        "presentation": {
            "report_type": "gpu_frame",
            "health": "good",
            "completeness": {"status": "complete", "coverage": 1.0},
            "kpis": [],
            "charts": {},
            "compositions": {},
            "hotspots": [],
            "evidence": [],
            "recommendations": [],
            "summary": "",
        },
    }
    rows = compare_hotspots([perf, capture], baseline_scene="perf")
    slow = next(row for row in rows if row["type"] == "slow_frame")
    assert slow["status"] == "not_available"
    assert slow["baseline_count"] == 2
    assert slow["count"] is None
    assert slow["current_available"] is False


def test_compare_hotspots_score_does_not_reward_count_improvement():
    base = report(
        "base",
        hotspots=[
            _hotspot("thermal", 49, label="CPU") for _ in range(5)
        ],
    )
    new = report(
        "new",
        hotspots=[
            _hotspot("thermal", 55, label="CPU", risk="critical")
        ],
    )
    rows = compare_hotspots([base, new], baseline_scene="base")
    row = next(row for row in rows if row["type"] == "thermal")
    assert row["count_delta"] == -4
    assert row["status"] == "regression"
    assert row["score"] == pytest.approx(37.24, abs=0.05)


def test_compare_hotspots_partial_charts_keep_unrebuilt_standard_hotspots():
    base = report(
        "base",
        hotspots=[
            _hotspot("slow_frame", 25),
        ],
    )
    new = {
        "scene": "new",
        "presentation": {
            "report_type": "performance",
            "completeness": {
                "status": "complete",
                "channels": {"fps": True, "jank": True, "thermal": False},
            },
            "kpis": [],
            "charts": {
                "fps": {"status": "not_collected", "series": []},
                "jank": {
                    "status": "ok",
                    "series": [
                        {
                            "name": "Jank",
                            "points": [{"x": 0.0, "y": 2.0}],
                        }
                    ],
                },
                "thermal": {"status": "not_collected", "series": []},
            },
            "hotspots": [
                {
                    "type": "slow_frame",
                    "label": "低帧率帧",
                    "value": 20,
                    "time": 1.0,
                    "risk": "warning",
                    "unit": "fps",
                }
            ],
        },
    }
    rows = compare_hotspots([base, new], baseline_scene="base")
    slow = next(row for row in rows if row["type"] == "slow_frame")
    assert slow["count"] == 1
    assert slow["value"] == 20
    assert slow["status"] == "regression"


def test_compare_hotspots_baseline_clean_current_missing_fps_channel():
    base = {
        "scene": "base",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "cpu": {"cpuAppData": [{"x": 0, "y": 10.0}]},
            "mem": {"memTotalData": [{"x": 0, "y": 100.0}]},
            "fps": {
                "fps": [
                    {"x": float(index), "y": 60.0} for index in range(10)
                ],
                "jank": [{"x": 0.0, "y": 0.0}],
            },
        },
        "captures": [],
    }
    current = {
        "scene": "new",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "cpu": {"cpuAppData": [{"x": 0, "y": 10.0}]},
            "mem": {"memTotalData": [{"x": 0, "y": 120.0}]},
        },
        "captures": [],
    }
    rows = compare_hotspots([base, current], baseline_scene="base")
    assert rows, "missing channel must produce an explicit not_available row"
    slow = next(row for row in rows if row["type"] == "slow_frame")
    assert slow["status"] == "not_available"
    assert slow["baseline_count"] == 0
    assert slow["count"] is None
    assert slow["current_available"] is False
    assert slow["unavailable_side"] == "current"
    assert slow["score"] is None
    assert slow["risk"] == ""


def test_compare_hotspots_not_available_rows_have_no_score_or_baseline_risk():
    base = report(
        "base",
        hotspots=[_hotspot("slow_frame", 20, risk="critical")],
    )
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
    assert rows
    for row in rows:
        assert row["status"] == "not_available"
        assert row["score"] is None
        assert row["risk"] == ""
    report_rows = compare_hotspots(
        [report("base"), new], baseline_scene="base"
    )
    assert report_rows[0]["status"] == "not_available"
    assert report_rows[0]["score"] is None
    assert report_rows[0]["risk"] == ""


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
        assert any("100" in cell for cell in memory_row)
        assert any("125" in cell for cell in memory_row)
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
        assert _wait_until(
            lambda: page.baseline_scene() == "scene_b"
            and any(row["scene"] == "scene_a" for row in page.diff_rows)
        )
        assert len(service.load_calls) == 2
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


def _presentation_report(scene, kpis, hotspots=None):
    report = _report_data(scene, _logs())
    report.presentation = {
        "report_type": "performance",
        "health": "warning",
        "completeness": {"status": "complete", "coverage": 1.0},
        "kpis": list(kpis),
        "charts": {},
        "compositions": {},
        "hotspots": list(hotspots or []),
        "evidence": [],
        "recommendations": [],
        "summary": "",
    }
    return report


def test_format_compare_helpers_handle_ratio_and_invalid_values():
    from perfcattle.desktop.series_data import (
        format_compare_delta,
        format_compare_value,
    )

    assert format_compare_value(0.83, "ratio") == "83%"
    assert format_compare_delta(0.05, "ratio") == "+5%"
    assert format_compare_delta(-25, "MB") == "-25 MB"
    assert format_compare_value(float("nan"), "ratio") is None
    assert format_compare_value(None, "ratio") is None
    assert format_compare_delta("bad", "ratio") is None


def test_compare_page_formats_ratio_values_and_deltas_consistently():
    service = FakeReportService()
    service.documents["scene_a"] = _presentation_report(
        "scene_a",
        [
            {
                "key": "coverage",
                "label": "覆盖率",
                "value": 0.80,
                "unit": "ratio",
                "status": "ok",
            },
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": 100,
                "unit": "MB",
                "status": "ok",
            },
        ],
    )
    service.documents["scene_b"] = _presentation_report(
        "scene_b",
        [
            {
                "key": "coverage",
                "label": "覆盖率",
                "value": 0.85,
                "unit": "ratio",
                "status": "ok",
            },
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": 125,
                "unit": "MB",
                "status": "ok",
            },
        ],
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() == 2)
        rows = {}
        for row in range(page.diff_table.rowCount()):
            label = page.diff_table.item(row, 1).text()
            rows[label] = [
                page.diff_table.item(row, col).text()
                for col in range(page.diff_table.columnCount())
            ]
        coverage = rows["覆盖率"]
        assert coverage[2] == "80%"
        assert coverage[3] == "85%"
        assert coverage[4] == "+5%"
        assert "+0.05" not in " ".join(coverage)
        assert "ratio" not in " ".join(coverage)

        coverage_card = next(
            card
            for card in page.kpi_diff_cards
            if card.property("metric") == "coverage"
        )
        assert "80% → 85%" in coverage_card.text()
        assert "+5%" in coverage_card.text()
        assert "ratio" not in coverage_card.text()
        assert "+0.05" not in coverage_card.text()
    finally:
        page.close()


def test_compare_page_zero_baseline_threshold_shows_not_applicable():
    service = FakeReportService()
    service.documents["scene_a"] = _presentation_report(
        "scene_a",
        [
            {
                "key": "jank_count",
                "label": "Jank 次数",
                "value": 0,
                "unit": "次",
                "status": "ok",
            }
        ],
    )
    service.documents["scene_b"] = _presentation_report(
        "scene_b",
        [
            {
                "key": "jank_count",
                "label": "Jank 次数",
                "value": 1,
                "unit": "次",
                "status": "ok",
            }
        ],
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() == 1)
        assert page.diff_table.item(0, 4).text() == "+1 次"
        assert page.diff_table.item(0, 6).text() == "退化"
        assert page.diff_table.item(0, 7).text() == "不适用"
    finally:
        page.close()


def test_compare_page_eight_reports_limit_and_pending_baseline_cleanup():
    service = FakeReportService()
    scenes = ["scene_{}".format(index) for index in range(8)]
    for index, scene in enumerate(scenes):
        service.documents[scene] = _presentation_report(
            scene,
            [
                {
                    "key": "memory_peak",
                    "label": "内存峰值",
                    "value": 100 + index,
                    "unit": "MB",
                    "status": "ok",
                }
            ],
        )
    page = ComparePage(service)
    try:
        page.compare(scenes)
        assert _wait_until(lambda: page.baseline_combo.count() == 8)
        assert _wait_until(lambda: len(page.diff_rows) == 7)
        assert len({row["scene"] for row in page.diff_rows}) == 7

        page._pending_baseline = "scene_1"
        page._on_compare_result(((page._compare_seq,), False, "boom"))
        assert page._pending_baseline is None
        page._pending_baseline = "scene_1"
        page.close()
        assert page._pending_baseline is None
    finally:
        page.close()


def test_compare_page_not_available_baseline_logs_missing_scene():
    service = FakeReportService()
    service.documents["scene_a"] = _presentation_report(
        "scene_a",
        [
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": 100,
                "unit": "MB",
                "status": "ok",
            }
        ],
    )
    service.documents["scene_b"] = _presentation_report(
        "scene_b",
        [
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": 120,
                "unit": "MB",
                "status": "ok",
            }
        ],
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"], baseline="missing_scene")
        assert _wait_until(lambda: page.baseline_combo.count() == 2)
        assert _wait_until(lambda: "基线报告不存在" in page.log_panel.text())
        assert page.baseline_scene() == "scene_a"
        assert page.set_baseline("missing_scene") is False
        assert page.log_panel.text().count("基线报告不存在") >= 1
    finally:
        page.close()


def test_compare_page_diff_hint_translates_item_count():
    from perfcattle.desktop import i18n

    service = FakeReportService()
    service.documents["scene_a"] = _presentation_report(
        "scene_a",
        [
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": 100,
                "unit": "MB",
                "status": "ok",
            }
        ],
    )
    service.documents["scene_b"] = _presentation_report(
        "scene_b",
        [
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": 125,
                "unit": "MB",
                "status": "ok",
            }
        ],
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() == 1)
        i18n.set_language("en")
        i18n.apply_language(page)
        assert "item(s)" in page.diff_cards_hint.text()
        assert "项" not in page.diff_cards_hint.text()
        assert "Baseline" in page.diff_cards_hint.text()
    finally:
        i18n.set_language("cn")
        page.close()


def test_compare_page_hotspot_table_shows_not_available_rows():
    service = FakeReportService()
    base_logs = _logs(fps=20.0, jank=0.0, mem=100.0, cpu=20.0)
    base_logs["fps"]["fps"] = [
        {"x": float(index), "y": 20.0} for index in range(10)
    ]
    partial_logs = {
        "cpu": {"cpuAppData": [{"x": 0.0, "y": 20.0}]},
        "mem": {"memTotalData": [{"x": 0.0, "y": 100.0}]},
    }
    service.documents["scene_a"] = _report_data("scene_a", base_logs)
    service.documents["scene_b"] = _report_data("scene_b", partial_logs)
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.hotspot_table.rowCount() > 0)
        assert page.hotspot_table.rowCount() == len(page.hotspot_display_rows)
        assert all(
            row.get("status") == "not_available"
            for row in page.not_available_hotspot_rows
        )
        status_cells = [
            page.hotspot_table.item(row, 5).text()
            for row in range(page.hotspot_table.rowCount())
        ]
        assert "未采集" in status_cells
        assert "报告未采集/不完整" in page.hotspot_summary_label.text()
        assert "暂无回归热点" not in page.hotspot_summary_label.text()
    finally:
        page.close()


def test_compare_page_hotspot_table_maps_report_level_rows():
    service = FakeReportService()
    healthy_logs = _logs(fps=60.0, jank=0.0, mem=100.0, cpu=20.0)
    service.documents["scene_a"] = _report_data("scene_a", healthy_logs)
    incomplete = _report_data("scene_b", {})
    incomplete.presentation = {
        "report_type": "incomplete",
        "health": "incomplete",
        "completeness": {"status": "incomplete"},
        "kpis": [],
        "charts": {},
        "compositions": {},
        "hotspots": [],
        "evidence": [],
        "recommendations": [],
        "summary": "",
    }
    service.documents["scene_b"] = incomplete
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.hotspot_table.rowCount() > 0)
        assert any(
            row.get("type") == "report"
            and row.get("status") == "not_available"
            for row in page.hotspot_rows
        )
        type_cells = [
            page.hotspot_table.item(row, 1).text()
            for row in range(page.hotspot_table.rowCount())
        ]
        assert "报告状态" in type_cells
        label_cells = [
            page.hotspot_table.item(row, 2).text()
            for row in range(page.hotspot_table.rowCount())
        ]
        assert "报告状态" in label_cells
        assert "报告未采集/不完整" in page.hotspot_summary_label.text()
    finally:
        page.close()


def test_compare_page_missing_value_threshold_is_not_applicable_text():
    service = FakeReportService()
    service.documents["scene_a"] = _presentation_report(
        "scene_a",
        [
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": 100,
                "unit": "MB",
                "status": "ok",
            }
        ],
    )
    service.documents["scene_b"] = _presentation_report(
        "scene_b",
        [
            {
                "key": "memory_peak",
                "label": "内存峰值",
                "value": None,
                "unit": "MB",
                "status": "not_collected",
            }
        ],
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() == 1)
        assert page.diff_table.item(0, 6).text() == "未采集"
        threshold = page.diff_table.item(0, 7).text()
        assert threshold in ("--", "未采集")
        assert threshold != "不适用"
    finally:
        page.close()


def test_compare_page_caches_comparison_by_reports_and_baseline(monkeypatch):
    import perfcattle.desktop.pages.compare_page as compare_page_module

    calls = {"kpi": 0, "hotspot": 0}
    original_kpi = compare_page_module.compare_kpis
    original_hotspot = compare_page_module.compare_hotspots

    def tracked_kpi(*args, **kwargs):
        calls["kpi"] += 1
        return original_kpi(*args, **kwargs)

    def tracked_hotspot(*args, **kwargs):
        calls["hotspot"] += 1
        return original_hotspot(*args, **kwargs)

    monkeypatch.setattr(compare_page_module, "compare_kpis", tracked_kpi)
    monkeypatch.setattr(
        compare_page_module, "compare_hotspots", tracked_hotspot
    )
    service = FakeReportService()
    service.documents["scene_a"] = _report_data(
        "scene_a", _logs(fps=60.0, mem=100.0)
    )
    service.documents["scene_b"] = _report_data(
        "scene_b", _logs(fps=50.0, mem=120.0)
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() > 0)
        assert calls == {"kpi": 1, "hotspot": 1}

        index = page.metric_combo.findData("fps")
        assert index >= 0
        page.metric_combo.setCurrentIndex(index)
        assert calls == {"kpi": 1, "hotspot": 1}

        page.retranslate()
        assert calls == {"kpi": 1, "hotspot": 1}

        index = page.baseline_combo.findData("scene_b")
        assert index >= 0
        page.baseline_combo.setCurrentIndex(index)
        assert _wait_until(lambda: page.baseline_scene() == "scene_b")
        assert calls == {"kpi": 2, "hotspot": 2}

        index = page.baseline_combo.findData("scene_a")
        page.baseline_combo.setCurrentIndex(index)
        assert _wait_until(lambda: page.baseline_scene() == "scene_a")
        assert calls == {"kpi": 2, "hotspot": 2}
    finally:
        page.close()


# --------------------------------------------------------- analysis page PK


def _write_pk_logs(scene_dir, *, network=True, file_io=True):
    scene_dir.mkdir(parents=True, exist_ok=True)
    (scene_dir / "cpu_app1.log").write_text("10:00:00=10\n10:00:01=20\n", encoding="utf-8")
    (scene_dir / "cpu_app2.log").write_text("10:00:00=30\n10:00:01=40\n", encoding="utf-8")
    (scene_dir / "mem1.log").write_text("10:00:00=100\n10:00:01=110\n", encoding="utf-8")
    (scene_dir / "mem2.log").write_text("10:00:00=130\n10:00:01=140\n", encoding="utf-8")
    (scene_dir / "fps1.log").write_text("10:00:00=60\n10:00:01=60\n", encoding="utf-8")
    (scene_dir / "fps2.log").write_text("10:00:00=55\n10:00:01=58\n", encoding="utf-8")
    if network:
        (scene_dir / "network1.log").write_text("10:00:00=1024\n", encoding="utf-8")
        (scene_dir / "network2.log").write_text("10:00:00=2048\n", encoding="utf-8")
    if file_io:
        (scene_dir / "file_read1.log").write_text("10:00:00=1024\n", encoding="utf-8")
        (scene_dir / "file_read2.log").write_text("10:00:00=4096\n", encoding="utf-8")


def _pk_service(scene_dir, scene, metadata):
    service = FakeReportService()
    report_data = ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata=dict(metadata),
        result=dict(metadata),
        logs={},
        captures=[],
        time_range={"min": 0.0, "max": 1.0},
    )
    service.reports = [
        ReportInfo(
            scene=scene,
            app="com.demo.game",
            platform="Android",
            ctime="2026-01-01-10-00-00",
        )
    ]
    service.documents[scene] = report_data
    return service


def test_analysis_page_pk_report_uses_unified_comparison(tmp_path):
    scene_dir = tmp_path / "pk_scene"
    _write_pk_logs(scene_dir)
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "model": "pk",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    service = _pk_service(scene_dir, "pk_scene", metadata)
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


@pytest.mark.parametrize("model", ["2-devices", "2-app"])
def test_analysis_page_pk_real_models_compare_network_and_file_io(
    tmp_path, model
):
    scene_dir = tmp_path / ("pk_" + model.replace("-", "_"))
    _write_pk_logs(scene_dir)
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "model": model,
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    service = _pk_service(scene_dir, "pk_scene", metadata)
    page = AnalysisPage(service)
    try:
        page.reload()
        assert _wait_until(lambda: page.pk_diff_table.rowCount() > 0)
        assert not page.pk_section.isHidden()
        rows = {}
        for row in range(page.pk_diff_table.rowCount()):
            label = page.pk_diff_table.item(row, 0).text()
            rows[label] = [
                page.pk_diff_table.item(row, col).text()
                for col in range(page.pk_diff_table.columnCount())
            ]
        network = next(
            cells
            for label, cells in rows.items()
            if label.startswith("网络流量")
        )
        assert network[1] == "1 MB"
        assert network[2] == "2 MB"
        assert network[3] == "+1 MB"
        assert network[5] == "退化"

        file_io = next(
            cells for label, cells in rows.items() if label.startswith("文件 IO")
        )
        assert file_io[1] == "1 MB"
        assert file_io[2] == "4 MB"
        assert file_io[3] == "+3 MB"
        assert file_io[5] == "退化"

        # Metrics missing on both sides stay visible as not collected.
        gpu_row = next(
            row for row in page.pk_rows if row["metric"] == "gpu_p95"
        )
        assert gpu_row["status"] == "not_available"
        assert gpu_row["baseline"] is None and gpu_row["current"] is None
        gpu_cells = next(
            cells
            for label, cells in rows.items()
            if label.startswith("GPU P95")
        )
        assert gpu_cells[1] == "未采集"
        assert gpu_cells[2] == "未采集"
        assert gpu_cells[5] == "未采集"
    finally:
        page.close()


def test_analysis_page_pk_detected_from_paired_logs_without_model(tmp_path):
    scene_dir = tmp_path / "pk_pairs"
    _write_pk_logs(scene_dir, network=False, file_io=False)
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    service = _pk_service(scene_dir, "pk_pairs", metadata)
    page = AnalysisPage(service)
    try:
        page.reload()
        assert _wait_until(lambda: page.pk_diff_table.rowCount() > 0)
        assert not page.pk_section.isHidden()
        metrics = [
            page.pk_diff_table.item(row, 0).text()
            for row in range(page.pk_diff_table.rowCount())
        ]
        assert any("CPU" in metric for metric in metrics)
        assert any("内存" in metric for metric in metrics)
    finally:
        page.close()


def test_analysis_page_pk_comparison_builds_in_worker_thread(
    tmp_path, monkeypatch
):
    import perfcattle.desktop.pages.analysis_page as analysis_page_module

    compare_threads = []
    build_threads = []
    original_compare = analysis_page_module.compare_kpis
    original_build = analysis_page_module.build_presentation

    def tracked_compare(*args, **kwargs):
        compare_threads.append(threading.get_ident())
        return original_compare(*args, **kwargs)

    def tracked_build(*args, **kwargs):
        build_threads.append(threading.get_ident())
        return original_build(*args, **kwargs)

    monkeypatch.setattr(
        analysis_page_module, "compare_kpis", tracked_compare
    )
    monkeypatch.setattr(
        analysis_page_module, "build_presentation", tracked_build
    )
    scene_dir = tmp_path / "pk_worker"
    _write_pk_logs(scene_dir)
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "model": "2-devices",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    service = _pk_service(scene_dir, "pk_worker", metadata)
    page = AnalysisPage(service)
    try:
        main_thread = threading.get_ident()
        page.reload()
        assert _wait_until(lambda: page.pk_diff_table.rowCount() > 0)
        assert compare_threads
        assert all(tid != main_thread for tid in compare_threads)
        assert build_threads
        assert all(tid != main_thread for tid in build_threads)
    finally:
        page.close()


def test_analysis_page_pk_ratio_values_use_percentage_formatting(tmp_path):
    scene_dir = tmp_path / "pk_ratio"
    _write_pk_logs(scene_dir, network=False, file_io=False)
    (scene_dir / "fps2.log").unlink()
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "model": "2-app",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    service = _pk_service(scene_dir, "pk_ratio", metadata)
    page = AnalysisPage(service)
    try:
        page.reload()
        assert _wait_until(lambda: page.pk_diff_table.rowCount() > 0)
        coverage = next(
            [
                page.pk_diff_table.item(row, col).text()
                for col in range(page.pk_diff_table.columnCount())
            ]
            for row in range(page.pk_diff_table.rowCount())
            if page.pk_diff_table.item(row, 0).text().startswith("覆盖率")
        )
        assert coverage[1] == "100%"
        assert coverage[2] == "66.7%"
        assert coverage[3] == "-33.33%"
        assert coverage[5] == "退化"
    finally:
        page.close()


def test_analysis_page_pk_summary_translates_baseline_and_items(tmp_path):
    from perfcattle.desktop import i18n

    scene_dir = tmp_path / "pk_i18n"
    _write_pk_logs(scene_dir)
    metadata = {
        "app": "com.demo.game",
        "platform": "Android",
        "model": "2-app",
        "devices": "serial-1",
        "ctime": "2026-01-01-10-00-00",
    }
    service = _pk_service(scene_dir, "pk_i18n", metadata)
    page = AnalysisPage(service)
    try:
        page.reload()
        assert _wait_until(lambda: page.pk_diff_table.rowCount() > 0)
        i18n.set_language("en")
        i18n.apply_language(page)
        summary = page.pk_summary_label.text()
        assert "Baseline" in summary
        assert "item(s)" in summary
        assert "项" not in summary
        i18n.set_language("cn")
        i18n.apply_language(page)
        summary = page.pk_summary_label.text()
        assert "基线" in summary
        assert "项" in summary
    finally:
        i18n.set_language("cn")
        page.close()


def test_compare_page_comparison_and_baseline_change_run_in_worker_thread(
    monkeypatch,
):
    import perfcattle.desktop.pages.compare_page as compare_page_module

    main_thread = threading.get_ident()
    threads = {"kpi": [], "hotspot": []}
    original_kpi = compare_page_module.compare_kpis
    original_hotspot = compare_page_module.compare_hotspots

    def tracked_kpi(*args, **kwargs):
        threads["kpi"].append(threading.get_ident())
        return original_kpi(*args, **kwargs)

    def tracked_hotspot(*args, **kwargs):
        threads["hotspot"].append(threading.get_ident())
        return original_hotspot(*args, **kwargs)

    monkeypatch.setattr(compare_page_module, "compare_kpis", tracked_kpi)
    monkeypatch.setattr(
        compare_page_module, "compare_hotspots", tracked_hotspot
    )
    service = FakeReportService()
    service.documents["scene_a"] = _report_data(
        "scene_a", _logs(fps=60.0, mem=100.0)
    )
    service.documents["scene_b"] = _report_data(
        "scene_b", _logs(fps=50.0, mem=120.0)
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() > 0)
        assert threads["kpi"] and threads["hotspot"]
        assert all(tid != main_thread for tid in threads["kpi"])
        assert all(tid != main_thread for tid in threads["hotspot"])

        index = page.baseline_combo.findData("scene_b")
        assert index >= 0
        page.baseline_combo.setCurrentIndex(index)
        assert _wait_until(
            lambda: len(threads["kpi"]) == 2
            and len(threads["hotspot"]) == 2
            and page.diff_rows
            and any(row["scene"] == "scene_a" for row in page.diff_rows)
        )
        assert all(tid != main_thread for tid in threads["kpi"])
        assert all(tid != main_thread for tid in threads["hotspot"])
    finally:
        page.close()


def test_compare_hotspots_empty_channel_metadata_is_not_available():
    base = {
        "scene": "base",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "cpu": {"cpuAppData": [{"x": 0, "y": 10.0}]},
            "mem": {"memTotalData": [{"x": 0, "y": 100.0}]},
            "fps": {
                "fps": [{"x": float(i), "y": 60.0} for i in range(5)],
                "jank": [{"x": 0.0, "y": 0.0}],
            },
        },
        "captures": [],
    }
    current = {
        "scene": "new",
        "presentation": {
            "report_type": "performance",
            "completeness": {"status": "complete", "channels": {}},
            "kpis": [],
            "charts": {},
            "hotspots": [],
        },
    }
    rows = compare_hotspots([base, current], baseline_scene="base")
    assert rows
    assert any(
        row["type"] == "slow_frame" and row["status"] == "not_available"
        for row in rows
    )


def test_compare_page_english_units_are_translated():
    from perfcattle.desktop import i18n

    service = FakeReportService()
    service.documents["scene_a"] = _presentation_report(
        "scene_a",
        [{"key": "jank_count", "label": "Jank 次数", "value": 1, "unit": "次"}],
    )
    service.documents["scene_b"] = _presentation_report(
        "scene_b",
        [{"key": "jank_count", "label": "Jank 次数", "value": 3, "unit": "次"}],
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() == 1)
        i18n.set_language("en")
        i18n.apply_language(page)
        cells = " ".join(
            page.diff_table.item(0, col).text()
            for col in range(page.diff_table.columnCount())
        )
        assert "times" in cells
        assert "次" not in cells
    finally:
        i18n.set_language("cn")
        page.close()


def test_compare_page_worker_none_does_not_recurse(monkeypatch):
    service = FakeReportService()
    service.documents["scene_a"] = _report_data("scene_a", _logs(fps=60.0))
    service.documents["scene_b"] = _report_data("scene_b", _logs(fps=50.0))
    page = ComparePage(service, worker_runner=lambda *a, **k: None)
    try:
        page._reports = {
            "scene_a": service.documents["scene_a"],
            "scene_b": service.documents["scene_b"],
        }
        page._compare_scenes = ["scene_a", "scene_b"]
        page._populate_baseline_combo(["scene_a", "scene_b"])
        page.compare(["scene_a", "scene_b"])
        assert page.status_label.text() in ("服务已关闭", "对比失败")
        # Cache miss must not recurse when the worker runner returns None.
        page._render_comparison()
        assert page.status_label.text() in ("服务已关闭", "对比失败")
        assert page.diff_rows == []
    finally:
        page.close()


def test_compare_page_closed_service_does_not_dispatch_worker():
    service = FakeReportService()
    service.documents["scene_a"] = _report_data("scene_a", _logs(fps=60.0))
    service.documents["scene_b"] = _report_data("scene_b", _logs(fps=50.0))
    page = ComparePage(service)
    try:
        page._reports = {
            "scene_a": service.documents["scene_a"],
            "scene_b": service.documents["scene_b"],
        }
        page._compare_scenes = ["scene_a", "scene_b"]
        page._populate_baseline_combo(["scene_a", "scene_b"])
        service.is_closed = True
        page._render_comparison()
        assert "服务已关闭" in page.status_label.text()
        assert page.diff_rows == []
        assert page.hotspot_rows == []
    finally:
        page.close()


def test_compare_page_main_worker_exception_reports_failure(monkeypatch):
    import perfcattle.desktop.pages.compare_page as compare_page_module

    def boom(*_args, **_kwargs):
        raise RuntimeError("compare exploded")

    monkeypatch.setattr(compare_page_module, "compare_kpis", boom)
    service = FakeReportService()
    service.documents["scene_a"] = _report_data("scene_a", _logs(fps=60.0))
    service.documents["scene_b"] = _report_data("scene_b", _logs(fps=50.0))
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: "对比失败" in page.status_label.text())
        assert "compare exploded" in page.log_panel.text()
        assert page._pending_baseline is None
    finally:
        page.close()


def test_compare_page_recompare_keeps_non_first_baseline_without_cache_miss(
    monkeypatch,
):
    import perfcattle.desktop.pages.compare_page as compare_page_module

    calls = {"kpi": 0, "hotspot": 0}
    original_kpi = compare_page_module.compare_kpis
    original_hotspot = compare_page_module.compare_hotspots

    def tracked_kpi(*args, **kwargs):
        calls["kpi"] += 1
        return original_kpi(*args, **kwargs)

    def tracked_hotspot(*args, **kwargs):
        calls["hotspot"] += 1
        return original_hotspot(*args, **kwargs)

    monkeypatch.setattr(compare_page_module, "compare_kpis", tracked_kpi)
    monkeypatch.setattr(
        compare_page_module, "compare_hotspots", tracked_hotspot
    )
    service = FakeReportService()
    service.documents["scene_a"] = _report_data(
        "scene_a", _logs(fps=60.0, mem=100.0)
    )
    service.documents["scene_b"] = _report_data(
        "scene_b", _logs(fps=50.0, mem=125.0)
    )
    page = ComparePage(service)
    try:
        page.compare(["scene_a", "scene_b"])
        assert _wait_until(lambda: page.diff_table.rowCount() > 0)
        index = page.baseline_combo.findData("scene_b")
        assert index >= 0
        page.baseline_combo.setCurrentIndex(index)
        assert _wait_until(
            lambda: page.baseline_scene() == "scene_b"
            and any(row["scene"] == "scene_a" for row in page.diff_rows)
        )
        calls_before = dict(calls)

        page.compare(["scene_a", "scene_b"])
        assert _wait_until(
            lambda: page.baseline_scene() == "scene_b"
            and any(
                row.get("metric") == "memory_peak"
                and row.get("status") == "improvement"
                for row in page.diff_rows
            )
        )
        # Recompare computes exactly once using the retained baseline.
        assert calls["kpi"] == calls_before["kpi"] + 1
        assert calls["hotspot"] == calls_before["hotspot"] + 1
        time.sleep(0.05)
        QApplication.processEvents()
        assert calls["kpi"] == calls_before["kpi"] + 1
        assert service.load_calls[-2:] == ["scene_a", "scene_b"]
    finally:
        page.close()


def test_compare_hotspots_adds_missing_channel_row_when_other_keys_exist():
    base = {
        "scene": "base",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "cpu": {"cpuAppData": [{"x": 0, "y": 10.0}]},
            "mem": {"memTotalData": [{"x": 0, "y": 100.0}]},
            "fps": {
                "fps": [{"x": float(i), "y": 60.0} for i in range(5)],
                "jank": [{"x": 0.0, "y": 0.0}],
            },
            "thermal": {
                "thermal": {"CPU": [{"x": 0.0, "y": 52.0}]}
            },
        },
        "captures": [],
    }
    current = {
        "scene": "new",
        "result": {"app": "demo", "platform": "Android", "model": "normal"},
        "logs": {
            "cpu": {"cpuAppData": [{"x": 0, "y": 10.0}]},
            "mem": {"memTotalData": [{"x": 0, "y": 100.0}]},
            "thermal": {
                "thermal": {"CPU": [{"x": 0.0, "y": 40.0}]}
            },
        },
        "captures": [],
    }
    rows = compare_hotspots([base, current], baseline_scene="base")
    assert any(row["type"] == "thermal" for row in rows)
    slow = next(row for row in rows if row["type"] == "slow_frame")
    assert slow["status"] == "not_available"
    assert slow["current_available"] is False
    assert slow["score"] is None
