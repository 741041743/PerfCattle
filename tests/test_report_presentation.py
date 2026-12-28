"""Tests for the pure report presentation model and type classification."""
from __future__ import annotations

import pytest

from perfcattle.report.presentation import (
    ReportPresentation,
    build_presentation,
    classify_report,
    health_state,
    report_completeness,
)


# ------------------------------------------------------------ classification


def test_classify_report_prioritizes_strict_unified_frame():
    report = {"captures": [
        {"kind": "unity_frame"},
        {"kind": "gpu", "complete": True},
        {"kind": "unified", "sync_status": "strict"},
    ]}
    assert classify_report(report) == "unified_frame"


@pytest.mark.parametrize("sync_status", ["strict", "exact", "unverified"])
def test_classify_report_accepts_existing_unified_sync_statuses(sync_status):
    report = {
        "captures": [
            {"kind": "unified", "sync_status": sync_status},
        ]
    }
    assert classify_report(report) == "unified_frame"


def test_classify_report_gpu_frame_wins_over_unity_frame():
    assert classify_report({
        "captures": [
            {"kind": "unity_frame"},
            {"kind": "gpu", "complete": True},
        ]
    }) == "gpu_frame"
    assert classify_report({
        "captures": [{"kind": "gpu_frame", "complete": True}]
    }) == "gpu_frame"


def test_classify_report_unity_frame_supports_legacy_frame_kind():
    assert classify_report({
        "captures": [{"kind": "unity_frame"}]
    }) == "unity_frame"
    assert classify_report({
        "captures": [{"kind": "frame", "name": "frame_debugger_1.json"}]
    }) == "unity_frame"


def test_classify_report_memory_snapshot():
    assert classify_report({
        "captures": [{"kind": "memory", "name": "snapshot_1.snap"}]
    }) == "memory"


def test_classify_report_performance_from_result_or_metadata():
    assert classify_report({
        "result": {"model": "normal", "app": "com.example"},
    }) == "performance"
    assert classify_report({
        "metadata": {"app": "com.example", "platform": "Android"},
    }) == "performance"


def test_classify_report_incomplete_when_no_readable_data():
    assert classify_report({}) == "incomplete"
    assert classify_report(None) == "incomplete"
    assert classify_report({"captures": []}) == "incomplete"
    assert classify_report({
        "metadata": {"app": None, "platform": None},
        "result": {},
        "captures": [],
    }) == "incomplete"


# ------------------------------------------------------------ missing data


def test_missing_metrics_are_not_reported_as_zero():
    report = {
        "result": {"app": "com.example", "platform": "Android", "model": "normal"},
        "logs": {},
        "captures": [],
    }
    presentation = build_presentation(report)

    assert isinstance(presentation, ReportPresentation)
    assert presentation.report_type == "performance"
    values = {item["key"]: item for item in presentation.kpis}
    for key in (
        "duration",
        "sample_count",
        "coverage",
        "fps_avg",
        "fps_p1",
        "jank_count",
        "cpu_p95",
        "gpu_p95",
        "render_p95",
        "memory_peak",
        "memory_growth",
        "thermal_peak",
    ):
        assert key in values
        assert values[key]["value"] is None
        assert values[key]["status"] == "not_collected"

    for name in ("cpu", "memory", "network", "io"):
        assert presentation.compositions[name]["items"] == []
        assert presentation.compositions[name]["status"] == "not_collected"

    assert presentation.completeness["status"] == "incomplete"
    assert presentation.completeness["sample_count"] is None
    assert presentation.completeness["duration"] is None
    assert presentation.completeness["coverage"] is None
    assert presentation.health == "incomplete"


# ---------------------------------------------------------- performance KPI


def _performance_report():
    return {
        "result": {
            "app": "com.example",
            "platform": "Android",
            "model": "normal",
            "ctime": "2026-01-01-10-00-00",
            "video": 0,
        },
        "metadata": {
            "app": "com.example",
            "platform": "Android",
            "ctime": "2026-01-01-10-00-00",
        },
        "captures": [],
        "time_range": {"min": 0.0, "max": 4.0},
        "logs": {
            "cpu": {
                "status": 1,
                "cpuAppData": [
                    {"x": 0, "y": 10},
                    {"x": 1, "y": 20},
                    {"x": 2, "y": 30},
                    {"x": 3, "y": 40},
                ],
                "cpuSysData": [
                    {"x": 0, "y": 30},
                    {"x": 1, "y": 30},
                    {"x": 2, "y": 30},
                    {"x": 3, "y": 30},
                ],
            },
            "mem": {
                "status": 1,
                "memTotalData": [
                    {"x": 0, "y": 100},
                    {"x": 1, "y": 110},
                    {"x": 2, "y": 120},
                    {"x": 3, "y": 130},
                ],
                "memSwapData": [],
            },
            "mem_detail": {
                "status": 1,
                "memory_detail": {
                    "java_heap": [
                        {"x": 0, "y": 40},
                        {"x": 3, "y": 60},
                    ],
                    "native_heap": [
                        {"x": 0, "y": 20},
                        {"x": 3, "y": 25},
                    ],
                },
            },
            "fps": {
                "status": 1,
                "fps": [
                    {"x": 0, "y": 60},
                    {"x": 1, "y": 59},
                    {"x": 2, "y": 58},
                    {"x": 3, "y": 29},
                ],
                "jank": [
                    {"x": 0, "y": 0},
                    {"x": 1, "y": 0},
                    {"x": 2, "y": 0},
                    {"x": 3, "y": 1},
                ],
            },
            "gpu": {
                "status": 1,
                "gpu": [
                    {"x": 0, "y": 40},
                    {"x": 1, "y": 45},
                ],
            },
            "flow": {
                "status": 1,
                "upFlow": [{"x": 0, "y": 1024}],
                "downFlow": [{"x": 0, "y": 2048}],
            },
            "file_io": {
                "status": 1,
                "read": [{"x": 0, "y": 1024}],
                "write": [{"x": 0, "y": 2048}],
            },
            "thermal": {
                "status": 1,
                "thermal": {
                    "CPU": [
                        {"x": 0, "y": 40},
                        {"x": 3, "y": 46},
                    ],
                },
            },
            "unity_stats": {
                "status": 1,
                "charts": {
                    "cpu_frame_ms": [
                        {"x": 0, "y": 10},
                        {"x": 1, "y": 20},
                    ],
                    "gpu_frame_ms": [
                        {"x": 0, "y": 12},
                        {"x": 1, "y": 16},
                    ],
                    "render_frame_ms": [
                        {"x": 0, "y": 8},
                        {"x": 1, "y": 14},
                    ],
                },
            },
        },
    }


def test_build_presentation_performance_kpis_and_compositions():
    presentation = build_presentation(_performance_report())
    kpis = {item["key"]: item for item in presentation.kpis}

    assert presentation.report_type == "performance"
    assert kpis["duration"]["value"] == pytest.approx(4.0)
    assert kpis["sample_count"]["value"] == 4
    assert kpis["coverage"]["value"] == pytest.approx(1.0)
    assert kpis["fps_avg"]["value"] == pytest.approx(51.5, abs=0.01)
    # Worst 1% of 4 samples -> the single lowest sample.
    assert kpis["fps_p1"]["value"] == pytest.approx(29.0)
    assert kpis["jank_count"]["value"] == 1
    assert kpis["cpu_p95"]["value"] == pytest.approx(19.5, abs=0.1)
    assert kpis["gpu_p95"]["value"] == pytest.approx(15.8, abs=0.1)
    assert kpis["render_p95"]["value"] == pytest.approx(13.7, abs=0.1)
    assert kpis["memory_peak"]["value"] == pytest.approx(130.0)
    assert kpis["memory_growth"]["value"] == pytest.approx(30.0)
    assert kpis["thermal_peak"]["value"] == pytest.approx(46.0)
    assert all(item["status"] == "ok" for item in kpis.values())

    cpu_items = {item["key"]: item for item in presentation.compositions["cpu"]["items"]}
    assert presentation.compositions["cpu"]["status"] == "ok"
    assert cpu_items["app"]["value"] == pytest.approx(25.0)
    assert cpu_items["system"]["value"] == pytest.approx(30.0)

    mem_items = {
        item["key"]: item for item in presentation.compositions["memory"]["items"]
    }
    assert mem_items["java_heap"]["value"] == pytest.approx(50.0)
    assert mem_items["native_heap"]["value"] == pytest.approx(22.5)

    net_items = {
        item["key"]: item for item in presentation.compositions["network"]["items"]
    }
    assert net_items["up"]["value"] > 0
    assert net_items["down"]["value"] > 0

    io_items = {item["key"]: item for item in presentation.compositions["io"]["items"]}
    assert io_items["read"]["value"] > 0
    assert io_items["write"]["value"] > 0

    assert presentation.completeness["status"] == "complete"
    assert presentation.completeness["coverage"] == pytest.approx(1.0)
    assert presentation.health in ("good", "warning", "critical")
    assert any(item["type"] == "jank" for item in presentation.hotspots)
    assert any(item["type"] == "slow_frame" for item in presentation.hotspots)


def test_completeness_tracks_missing_core_channels():
    report = {
        "result": {"app": "com.example", "platform": "Android"},
        "logs": {
            "fps": {"status": 1, "fps": [{"x": 0, "y": 60}]},
        },
        "captures": [],
    }
    completeness = report_completeness(report)
    assert completeness["status"] == "partial"
    assert completeness["missing"] == ["cpu", "memory"]
    assert completeness["missing_count"] == 2
    assert completeness["coverage"] == pytest.approx(1 / 3, abs=0.01)


def test_health_states_follow_fps_jank_temperature_and_completeness():
    base = _performance_report()

    healthy = _performance_report()
    healthy["logs"]["thermal"]["thermal"]["CPU"] = [{"x": 0, "y": 38}]
    healthy["logs"]["fps"]["fps"] = [{"x": 0, "y": 60}, {"x": 1, "y": 60}]
    healthy["logs"]["fps"]["jank"] = [{"x": 0, "y": 0}, {"x": 1, "y": 0}]
    healthy["logs"]["unity_stats"]["charts"]["cpu_frame_ms"] = []
    healthy["logs"]["unity_stats"]["charts"]["gpu_frame_ms"] = []
    healthy["logs"]["unity_stats"]["charts"]["render_frame_ms"] = []
    assert build_presentation(healthy).health == "good"

    hot = _performance_report()
    hot["logs"]["thermal"]["thermal"]["CPU"] = [{"x": 0, "y": 52}]
    assert build_presentation(hot).health == "critical"

    slow = _performance_report()
    slow["logs"]["fps"]["fps"] = [{"x": 0, "y": 18}, {"x": 1, "y": 19}]
    slow["logs"]["fps"]["jank"] = [{"x": 0, "y": 0}, {"x": 1, "y": 0}]
    slow["logs"]["thermal"]["thermal"]["CPU"] = [{"x": 0, "y": 38}]
    assert build_presentation(slow).health == "critical"

    janky = _performance_report()
    janky["time_range"] = {"min": 0.0, "max": 120.0}
    janky["logs"]["thermal"]["thermal"]["CPU"] = [{"x": 0, "y": 38}]
    janky["logs"]["fps"]["fps"] = [{"x": 0, "y": 60}, {"x": 1, "y": 60}]
    janky["logs"]["fps"]["jank"] = [{"x": 0, "y": 1}, {"x": 1, "y": 0}]
    assert build_presentation(janky).health == "warning"

    assert health_state({"report_type": "incomplete"}) == "incomplete"
    assert health_state({}) == "incomplete"


# ------------------------------------------------------------ capture types


def test_capture_report_completeness_and_health():
    gpu_report = {
        "result": {"app": "demo", "platform": "Windows", "model": "gpu"},
        "captures": [{"kind": "gpu", "name": "cap", "complete": True}],
    }
    presentation = build_presentation(gpu_report)
    assert presentation.report_type == "gpu_frame"
    assert presentation.completeness["status"] == "complete"
    assert presentation.completeness["capture_validation"]["status"] == "ok"
    assert presentation.health == "good"
    assert presentation.kpis

    invalid = build_presentation({
        "result": {"app": "demo", "platform": "Windows", "model": "gpu"},
        "captures": [{"kind": "gpu", "name": "cap", "complete": False}],
    })
    assert invalid.report_type == "gpu_frame"
    assert invalid.completeness["capture_validation"]["status"] == "invalid"
    assert invalid.health == "critical"

    unverified = build_presentation({
        "result": {"model": "unified", "app": "com.example"},
        "captures": [{
            "kind": "unified",
            "name": "unified_frame_tok.json",
            "sync_status": "unverified",
        }],
    })
    assert unverified.report_type == "unified_frame"
    assert unverified.completeness["capture_validation"]["status"] == "unverified"
    assert unverified.health == "warning"
    assert unverified.recommendations


def test_memory_and_unity_presentations_have_evidence_and_no_fake_zero():
    memory = build_presentation({
        "captures": [{"kind": "memory", "name": "snapshot_1.snap"}],
    })
    assert memory.report_type == "memory"
    assert memory.completeness["capture_validation"]["status"] == "ok"
    assert memory.health == "good"
    assert any(item["kind"] == "memory" for item in memory.evidence)

    unity = build_presentation({
        "captures": [{"kind": "frame", "name": "frame_debugger_1.json"}],
    })
    assert unity.report_type == "unity_frame"
    assert unity.completeness["capture_validation"]["status"] == "ok"
    assert any(item["kind"] == "frame" for item in unity.evidence)


def test_result_is_serializable_and_dataclass_is_frozen():
    from dataclasses import FrozenInstanceError, asdict
    import json

    presentation = build_presentation(_performance_report())
    payload = asdict(presentation)
    json.dumps(payload)
    assert payload["report_type"] == "performance"
    with pytest.raises(FrozenInstanceError):
        presentation.health = "good"
