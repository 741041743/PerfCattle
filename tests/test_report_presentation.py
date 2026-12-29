"""Tests for the pure report presentation model and type classification."""
from __future__ import annotations

import pytest

from perfcattle.report.presentation import (
    ReportPresentation,
    build_presentation,
    card_anomaly_count,
    card_enrichment_from_report,
    card_kpi_metrics,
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
    # Sustained low FPS (1/4 below 30), high jank rate and 46°C thermal peak.
    assert presentation.health == "critical"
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
    assert invalid.completeness["status"] == "incomplete"
    assert invalid.completeness["coverage"] == 0.0
    assert invalid.completeness["missing_count"] == 1
    assert invalid.completeness["missing"] == ["cap"]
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
    assert unverified.completeness["status"] == "complete"
    assert unverified.completeness["coverage"] == 1.0
    assert unverified.completeness["missing_count"] == 0
    assert unverified.health == "warning"
    assert unverified.recommendations


def test_mixed_valid_and_invalid_captures_use_valid_coverage():
    presentation = build_presentation({
        "result": {"app": "demo", "platform": "Windows", "model": "gpu"},
        "captures": [
            {"kind": "gpu", "name": "good_cap", "complete": True},
            {"kind": "gpu", "name": "bad_cap", "complete": False},
        ],
    })
    assert presentation.report_type == "gpu_frame"
    completeness = presentation.completeness
    assert completeness["coverage"] == pytest.approx(0.5)
    assert completeness["status"] == "partial"
    assert completeness["missing_count"] == 1
    assert completeness["missing"] == ["bad_cap"]
    assert completeness["capture_validation"]["status"] == "partial"
    assert completeness["capture_validation"]["invalid"] == 1
    assert presentation.health == "warning"


def test_performance_report_with_invalid_capture_counts_it():
    report = _performance_report()
    report["captures"] = [
        {"kind": "gpu", "name": "bad_cap", "complete": False}
    ]
    presentation = build_presentation(report)
    assert presentation.report_type == "performance"
    validation = presentation.completeness["capture_validation"]
    assert validation["status"] == "invalid"
    assert validation["invalid"] == 1
    assert presentation.completeness["missing_count"] >= 1
    assert "bad_cap" in presentation.completeness["missing"]
    assert presentation.completeness["status"] == "partial"
    assert presentation.health == "critical"
    assert any(
        item.get("kind") == "gpu"
        and item.get("name") == "bad_cap"
        and item.get("status") == "incomplete"
        for item in presentation.evidence
    )


def test_string_false_capture_is_not_treated_as_valid():
    assert classify_report({
        "captures": [{"kind": "gpu", "name": "cap", "complete": "False"}],
    }) == "incomplete"
    presentation = build_presentation({
        "result": {"app": "demo", "platform": "Windows", "model": "gpu"},
        "captures": [{"kind": "gpu", "name": "cap", "complete": "False"}],
    })
    validation = presentation.completeness["capture_validation"]
    assert validation["status"] == "invalid"
    assert presentation.health == "critical"
    assert presentation.evidence[0]["complete"] is False


@pytest.mark.parametrize("bad_flag", ["maybe", "0", ""])
def test_garbage_explicit_flag_makes_capture_invalid(bad_flag):
    assert classify_report({
        "captures": [{"kind": "gpu", "name": "cap", "complete": bad_flag}],
    }) == "incomplete"
    assert classify_report({
        "captures": [{"kind": "gpu", "name": "cap", "valid": bad_flag}],
    }) == "incomplete"
    presentation = build_presentation({
        "result": {"app": "demo", "platform": "Windows", "model": "gpu"},
        "captures": [{"kind": "gpu", "name": "cap", "complete": bad_flag}],
    })
    assert presentation.completeness["capture_validation"]["status"] == "invalid"
    assert presentation.completeness["status"] == "incomplete"
    assert presentation.health == "critical"


def test_performance_only_invalid_capture_without_core_logs_is_incomplete():
    report = {
        "result": {
            "app": "com.example",
            "platform": "Android",
            "model": "normal",
        },
        "logs": {},
        "captures": [{"kind": "gpu", "name": "bad_cap", "complete": False}],
    }
    completeness = report_completeness(report)
    assert completeness["status"] == "incomplete"
    assert completeness["coverage"] == 0.0
    assert completeness["missing_count"] >= 1
    assert completeness["capture_validation"]["status"] == "invalid"
    presentation = build_presentation(report)
    assert presentation.health == "critical"


def test_single_low_fps_outlier_does_not_make_report_critical():
    def _report(fps_values):
        return {
            "result": {
                "app": "com.example",
                "platform": "Android",
                "model": "normal",
                "ctime": "2026-01-01-10-00-00",
            },
            "logs": {
                "fps": {
                    "status": 1,
                    "fps": [
                        {"x": index, "y": value}
                        for index, value in enumerate(fps_values)
                    ],
                    "jank": [{"x": 0, "y": 0}],
                },
                "cpu": {
                    "status": 1,
                    "cpuAppData": [{"x": 0, "y": 10}],
                },
                "mem": {
                    "status": 1,
                    "memTotalData": [{"x": 0, "y": 100}],
                },
            },
            "captures": [],
        }

    outlier = build_presentation(_report([60] * 1000 + [19]))
    assert outlier.health == "good"
    assert [
        item for item in outlier.hotspots if item["type"] == "slow_frame"
    ] and len([
        item for item in outlier.hotspots if item["type"] == "slow_frame"
    ]) == 1

    sustained = build_presentation(_report([60] * 70 + [19] * 30))
    assert sustained.health == "critical"


def test_health_threshold_boundaries():
    def _state(**values):
        kpis = [
            {"key": key, "value": value, "unit": "", "status": "ok"}
            for key, value in values.items()
            if key in {
                "fps_avg", "fps_p1", "jank_count", "duration",
                "thermal_peak", "coverage", "sample_count",
            }
        ]
        data = {
            "report_type": "performance",
            "kpis": kpis,
            "hotspots": [],
            "completeness": {
                "status": "complete",
                "coverage": values.get("coverage", 1.0),
                "capture_validation": {"status": "not_applicable"},
            },
        }
        for key in ("slow_ratio", "sample_count", "fps_avg", "fps_p1",
                    "jank_count", "thermal_peak", "coverage", "duration"):
            if key in values:
                data[key] = values[key]
        if "status" in values:
            data["completeness"]["status"] = values["status"]
        return health_state(data)

    assert _state(fps_avg=30) == "good"
    assert _state(fps_avg=29.99) == "warning"
    assert _state(fps_avg=20) == "warning"
    assert _state(fps_avg=19.99) == "critical"
    assert _state(fps_p1=24) == "good"
    assert _state(fps_p1=23.99) == "warning"
    assert _state(fps_p1=15) == "warning"
    assert _state(fps_p1=14.99) == "critical"
    assert _state(thermal_peak=44.99) == "good"
    assert _state(thermal_peak=45) == "warning"
    assert _state(thermal_peak=49.99) == "warning"
    assert _state(thermal_peak=50) == "critical"
    assert _state(coverage=0.5) == "good"
    assert _state(coverage=0.49) == "warning"
    assert _state(slow_ratio=0.049) == "good"
    assert _state(slow_ratio=0.05) == "warning"
    assert _state(slow_ratio=0.199) == "warning"
    assert _state(slow_ratio=0.2) == "critical"
    assert _state(status="partial") == "warning"


def test_health_uses_unrounded_threshold_values():
    def _healthy_report():
        report = _performance_report()
        report["logs"]["fps"]["fps"] = [
            {"x": 0, "y": 60},
            {"x": 1, "y": 60},
        ]
        report["logs"]["fps"]["jank"] = [{"x": 0, "y": 0}, {"x": 1, "y": 0}]
        report["logs"]["thermal"]["thermal"]["CPU"] = [{"x": 0, "y": 38}]
        report["logs"]["unity_stats"]["charts"] = {}
        return report

    # avg 29.999 displays as 30.0 but raw value is below 30 -> warning.
    avg_report = _healthy_report()
    avg_report["logs"]["fps"]["fps"] = [
        {"x": index, "y": 30} for index in range(1000)
    ] + [{"x": 1000, "y": 29}]
    avg_presentation = build_presentation(avg_report)
    avg_kpi = {
        item["key"]: item for item in avg_presentation.kpis
    }["fps_avg"]
    assert avg_kpi["value"] == 30.0
    assert avg_presentation.health == "warning"

    # P1 23.999 displays as 24.0 but raw value is below 24 -> warning.
    p1_report = _healthy_report()
    p1_report["logs"]["fps"]["fps"] = [
        {"x": index, "y": 60} for index in range(99)
    ] + [{"x": 99, "y": 23.999}]
    p1_presentation = build_presentation(p1_report)
    p1_kpi = {item["key"]: item for item in p1_presentation.kpis}["fps_p1"]
    assert p1_kpi["value"] == 24.0
    assert p1_presentation.health == "warning"

    # thermal 44.999 displays as 45.0 but raw value is below 45 -> good.
    thermal_report = _healthy_report()
    thermal_report["logs"]["thermal"]["thermal"]["CPU"] = [
        {"x": 0, "y": 44.999}
    ]
    thermal_presentation = build_presentation(thermal_report)
    thermal_kpi = {
        item["key"]: item for item in thermal_presentation.kpis
    }["thermal_peak"]
    assert thermal_kpi["value"] == 45.0
    assert thermal_presentation.health == "good"

    # slow ratio 999/20000 = 0.04995 (<5%) displays rounded as 0.05 but is good.
    ratio_report = _healthy_report()
    ratio_report["logs"]["fps"]["fps"] = [
        {"x": index, "y": 29} for index in range(999)
    ] + [{"x": 999 + index, "y": 60} for index in range(19001)]
    ratio_presentation = build_presentation(ratio_report)
    ratio_kpi = {
        item["key"]: item for item in ratio_presentation.kpis
    }["fps_avg"]
    assert ratio_kpi["detail"]["slow_ratio"] == 0.05
    assert ratio_kpi["detail"]["slow_ratio_raw"] < 0.05
    assert ratio_presentation.health == "good"


def test_huge_integer_values_are_dropped_without_overflow():
    report = _performance_report()
    report["logs"]["fps"]["fps"] = [{"x": 0, "y": 10 ** 400}]
    report["logs"]["fps"]["jank"] = []
    presentation = build_presentation(report)
    kpis = {item["key"]: item for item in presentation.kpis}
    assert kpis["fps_avg"]["value"] is None
    assert kpis["fps_avg"]["status"] == "not_collected"
    assert kpis["fps_p1"]["value"] is None
    assert kpis["fps_p1"]["status"] == "not_collected"
    assert presentation.completeness["status"] == "partial"


def test_non_finite_values_never_enter_presentation_json():
    from dataclasses import asdict
    import json

    report = _performance_report()
    report["logs"]["fps"]["fps"].extend([
        {"x": 4, "y": float("nan")},
        {"x": 5, "y": float("inf")},
    ])
    report["logs"]["flow"]["upFlow"] = [
        {"x": 0, "y": 1e308},
        {"x": 1, "y": 1e308},
    ]
    report["logs"]["flow"]["downFlow"] = [{"x": 0, "y": float("nan")}]
    report["logs"]["gpu"]["gpu"] = [{"x": 0, "y": float("inf")}]
    report["logs"]["thermal"]["thermal"]["CPU"] = [
        {"x": 0, "y": float("nan")},
    ]

    presentation = build_presentation(report)
    payload = asdict(presentation)
    json.dumps(payload, allow_nan=False)
    assert presentation.compositions["network"]["status"] == "not_collected"
    assert presentation.compositions["network"]["items"] == []
    kpis = {item["key"]: item for item in presentation.kpis}
    assert kpis["fps_avg"]["value"] == pytest.approx(51.5, abs=0.01)
    assert kpis["sample_count"]["value"] == 4


def test_lightweight_log_files_do_not_turn_every_root_file_into_evidence():
    presentation = build_presentation({
        "result": {
            "app": "com.example",
            "platform": "Android",
            "model": "normal",
        },
        "log_files": [
            "result.json",
            "cpu_app.log",
            "mem_total.log",
            "fps.log",
            "notes.txt",
            "video.mp4",
        ],
        "captures": [],
    })
    log_names = {
        item["name"]
        for item in presentation.evidence
        if item["kind"] == "log"
    }
    assert log_names == {"cpu_app.log", "mem_total.log", "fps.log"}
    assert presentation.report_type == "performance"
    assert presentation.completeness["status"] == "complete"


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


def test_card_anomaly_count_only_reports_when_analysis_ran():
    assert card_anomaly_count({
        "report_type": "incomplete",
        "completeness": {"status": "complete"},
        "hotspots": [{}, {}],
    }) is None
    assert card_anomaly_count({
        "report_type": "performance",
        "completeness": {
            "status": "incomplete",
            "sample_count": None,
            "channels": {},
        },
        "hotspots": [],
    }) is None
    assert card_anomaly_count({
        "report_type": "performance",
        "completeness": {
            "status": "complete",
            "sample_count": None,
            "channels": {"cpu": True},
        },
        "hotspots": [],
    }) is None
    assert card_anomaly_count({
        "report_type": "performance",
        "completeness": {
            "status": "complete",
            "sample_count": 10,
            "channels": {"cpu": True},
        },
        "hotspots": [],
    }) == 0
    assert card_anomaly_count({
        "report_type": "performance",
        "completeness": {
            "status": "partial",
            "sample_count": 10,
            "channels": {"cpu": True},
            "capture_validation": {"invalid": 1},
        },
        "hotspots": [{}],
    }) == 2
    assert card_anomaly_count({
        "report_type": "gpu_frame",
        "completeness": {
            "status": "incomplete",
            "capture_count": 0,
            "capture_validation": {
                "status": "not_collected",
                "total": 0,
                "invalid": 0,
            },
        },
        "hotspots": [],
    }) is None
    assert card_anomaly_count({
        "report_type": "gpu_frame",
        "completeness": {
            "status": "complete",
            "capture_count": 1,
            "capture_validation": {
                "status": "ok",
                "total": 1,
                "invalid": 0,
            },
        },
        "hotspots": [],
    }) == 0
    assert card_anomaly_count({
        "report_type": "memory",
        "completeness": {
            "status": "incomplete",
            "capture_count": 2,
            "capture_validation": {
                "status": "partial",
                "total": 2,
                "invalid": 1,
            },
        },
        "hotspots": [],
    }) == 1


def test_card_enrichment_helpers_extract_display_fields_only():
    presentation = {
        "report_type": "performance",
        "health": "warning",
        "summary": "补全摘要",
        "completeness": {
            "status": "complete",
            "sample_count": 2,
            "channels": {"cpu": True},
        },
        "kpis": [
            {"key": "fps_p1", "value": 28.5, "unit": "fps"},
            {"key": "cpu_p95", "value": 62.0, "unit": "%"},
            {"key": "memory_peak", "value": 512.0, "unit": "MB"},
        ],
        "hotspots": [],
    }
    metrics = card_kpi_metrics(presentation)
    assert metrics == {
        "fps_p1": 28.5,
        "cpu_p95": 62.0,
        "cpu_p95_unit": "%",
        "memory_peak": 512.0,
        "memory_peak_unit": "MB",
    }
    enrichment = card_enrichment_from_report(
        {"presentation": presentation}
    )
    assert set(enrichment) == {
        "fps_p1",
        "cpu_p95",
        "cpu_p95_unit",
        "memory_peak",
        "memory_peak_unit",
        "anomaly_count",
        "health",
        "summary",
        "completeness",
    }
    assert enrichment["anomaly_count"] == 0
    assert enrichment["health"] == "warning"
    assert enrichment["summary"] == "补全摘要"
    assert enrichment["completeness"] == presentation["completeness"]
    assert "report_type" not in enrichment


def test_lightweight_log_file_checks_reject_empty_or_corrupt_logs():
    base = {
        "result": {
            "app": "com.example",
            "platform": "Android",
            "model": "normal",
        },
        "captures": [],
    }
    names = ["cpu_app.log", "cpu_sys.log", "mem_total.log", "fps.log"]
    empty_fps = dict(base)
    empty_fps["log_files"] = names
    empty_fps["log_file_checks"] = {
        "cpu_app.log": {"size": 20, "has_data": True},
        "cpu_sys.log": {"size": 20, "has_data": True},
        "mem_total.log": {"size": 0, "has_data": False},
        "fps.log": {"size": 12, "has_data": False},
    }
    presentation = build_presentation(empty_fps)
    channels = presentation.completeness["channels"]
    assert channels["cpu"] is True
    assert channels["memory"] is False
    assert channels["fps"] is False
    assert presentation.completeness["status"] == "partial"
    assert presentation.health == "warning"

    all_empty = dict(base)
    all_empty["log_files"] = names
    all_empty["log_file_checks"] = {
        name: {"size": 0, "has_data": False} for name in names
    }
    empty = build_presentation(all_empty)
    assert empty.completeness["status"] == "incomplete"
    assert empty.health == "incomplete"


def test_health_raw_value_ignores_not_collected_kpi_detail():
    data = {
        "report_type": "performance",
        "completeness": {
            "status": "complete",
            "coverage": 1.0,
            "sample_count": 2,
            "channels": {"fps": True},
        },
        "kpis": [
            {
                "key": "fps_avg",
                "value": 60,
                "unit": "fps",
                "status": "not_collected",
                "detail": {"raw_value": 10.0},
            }
        ],
        "hotspots": [],
    }
    assert health_state(data) == "good"


def test_thermal_reference_labels_translate_to_english():
    from perfcattle.desktop import i18n

    presentation = build_presentation(_performance_report())
    refs = presentation.charts["thermal"]["references"]
    try:
        i18n.set_language("en")
        labels = [i18n.translate_text(item["label"]) for item in refs]
        assert labels == ["Warning", "Critical"]
        assert all(item["label"] not in ("warning", "critical") for item in refs)
    finally:
        i18n.set_language("cn")


def test_card_enrichment_from_none_marks_failure():
    assert card_enrichment_from_report(None) is None
