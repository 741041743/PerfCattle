"""Unified report presentation model and report type classification.

This module is pure Python (no Qt, no Flask) so it can be used by the
application service, desktop widgets, exports and tests.  All missing data is
represented with ``None`` and ``status == "not_collected"`` rather than a
misleading zero.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, is_dataclass

REPORT_TYPES = (
    "unified_frame",
    "gpu_frame",
    "unity_frame",
    "memory",
    "performance",
    "incomplete",
)
HEALTH_STATES = ("good", "warning", "critical", "incomplete")
CAPTURE_TYPES = ("unified_frame", "gpu_frame", "unity_frame", "memory")

CORE_CHANNELS = ("cpu", "memory", "fps")
OPTIONAL_CHANNELS = ("gpu", "network", "file_io", "thermal", "jank")
_MEMORY_LABELS = {
    "java_heap": "Java Heap",
    "native_heap": "Native Heap",
    "code_pss": "Code PSS",
    "stack_pss": "Stack PSS",
    "graphics_pss": "Graphics PSS",
    "private_pss": "Private PSS",
    "system_pss": "System PSS",
}

FPS_WARNING = 30.0
FPS_CRITICAL = 20.0
FPS_P1_WARNING = 24.0
FPS_P1_CRITICAL = 15.0
THERMAL_WARNING = 45.0
THERMAL_CRITICAL = 50.0
JANK_RATE_WARNING = 0.0  # any jank is a warning
JANK_RATE_CRITICAL = 10.0  # jank events per minute


@dataclass(frozen=True)
class ReportPresentation:
    report_type: str
    health: str
    completeness: dict
    kpis: list[dict]
    charts: dict
    compositions: dict
    hotspots: list[dict]
    evidence: list[dict]
    recommendations: list[str]


# --------------------------------------------------------------- normalising


def _mapping(value):
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    if is_dataclass(value) and not isinstance(value, type):
        try:
            return asdict(value)
        except Exception:
            pass
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            converted = to_dict()
        except Exception:
            converted = None
        if isinstance(converted, dict):
            return converted
    result = {}
    for name in (
        "metadata",
        "result",
        "logs",
        "captures",
        "time_range",
        "log_files",
        "scene",
        "path",
    ):
        try:
            item = getattr(value, name)
        except Exception:
            continue
        if item is not None:
            result[name] = item
    return result


def _sub_dict(value):
    return value if isinstance(value, dict) else {}


def _sub_list(value):
    return list(value) if isinstance(value, (list, tuple)) else []


def _as_float(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return None
    return number if math.isfinite(number) else None


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _point_pairs(value):
    """Normalise a log series to finite ``[(x, y), ...]`` float pairs."""
    if not isinstance(value, (list, tuple)):
        return []
    result = []
    for index, item in enumerate(value):
        if isinstance(item, dict):
            y = _as_float(item.get("y"))
            x = _as_float(item.get("x"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            x = _as_float(item[0])
            y = _as_float(item[1])
        else:
            y = _as_float(item)
            x = float(index)
        if y is None:
            continue
        if x is None:
            x = float(index)
        result.append((x, y))
    return result


def _values(points):
    return [y for _x, y in points]


def _mean(values):
    if not values:
        return None
    return sum(values) / float(len(values))


def _percentile(values, ratio):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _p95(values):
    value = _percentile(values, 0.95)
    return None if value is None else round(value, 2)


def _low1(values):
    """Average of the slowest/lowest 1% values (FPS 1% low)."""
    if not values:
        return None
    count = max(1, int(math.ceil(len(values) * 0.01)))
    ordered = sorted(values)
    return round(sum(ordered[:count]) / float(count), 2)


def _round(value, digits=2):
    if value is None:
        return None
    return round(float(value), digits)


def _iter_point_lists(value, depth=0):
    """Yield every non-empty ``[(x, y), ...]`` series found in ``value``."""
    if depth > 6:
        return
    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_point_lists(item, depth + 1)
        return
    if isinstance(value, (list, tuple)):
        pairs = _point_pairs(value)
        if pairs:
            yield pairs
            return
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                yield from _iter_point_lists(item, depth + 1)


def _has_series(value):
    for _ in _iter_point_lists(value):
        return True
    return False


# ------------------------------------------------------------ classification


def _capture_group(capture):
    kind = _as_text(capture.get("kind")).lower()
    name = _as_text(capture.get("name")).lower()
    if kind in ("unified", "unified_frame"):
        return "unified_frame"
    if kind in ("gpu", "gpu_frame"):
        return "gpu_frame"
    if kind in ("unity_frame", "unity", "frame"):
        return "unity_frame"
    if kind in ("memory", "memory_snapshot"):
        return "memory"
    if kind in ("", "capture"):
        if name.startswith("unified_frame_") and name.endswith(".json"):
            return "unified_frame"
        if name.endswith(".frame-debugger.json"):
            return "unity_frame"
        if name.endswith((".snap", ".snapshot")):
            return "memory"
    if (
        capture.get("sync_status")
        or isinstance(capture.get("sync"), dict)
        or capture.get("strict") is True
    ):
        return "unified_frame"
    return ""


def _sync_status(capture):
    status = _as_text(capture.get("sync_status")).lower()
    if not status:
        sync = capture.get("sync")
        if isinstance(sync, dict):
            status = _as_text(sync.get("status")).lower()
    if not status and capture.get("strict") is True:
        status = "strict"
    return status


def _captures(data):
    return [item for item in _sub_list(data.get("captures")) if isinstance(item, dict)]


def _capture_is_usable(capture):
    if capture.get("complete") is False or capture.get("valid") is False:
        return False
    if capture.get("complete") is True or capture.get("valid") is True:
        return True
    # Entries produced by ``load_report`` (kind=frame/memory) and unified
    # indexes do not carry a ``complete`` flag; their presence is enough.
    return True


def _has_performance_data(result, metadata):
    for source in (result, metadata):
        based = _sub_dict(source)
        for key in (
            "app",
            "platform",
            "devices",
            "ctime",
            "model",
            "video",
            "cores",
            "process",
            "process_start",
            "network_process",
            "gpu_exe",
            "gpu_package",
            "gpu_activity",
        ):
            value = based.get(key)
            if key == "video":
                if value not in (None, "", 0, False):
                    return True
                continue
            if value is None or isinstance(value, bool):
                continue
            if isinstance(value, str):
                if value.strip():
                    return True
            elif isinstance(value, (int, float)):
                if value != 0:
                    return True
            elif value:
                return True
    return False


def classify_report(report) -> str:
    """Classify a report using only ``metadata``, ``result`` and ``captures``.

    Priority is fixed:
    ``unified_frame > gpu_frame > unity_frame > memory > performance > incomplete``.
    """
    data = _mapping(report)
    result = _sub_dict(data.get("result"))
    metadata = _sub_dict(data.get("metadata"))
    captures = _captures(data)
    model = _as_text(result.get("model") or metadata.get("model")).lower()

    if model in ("unified", "unified_frame"):
        return "unified_frame"
    for capture in captures:
        group = _capture_group(capture)
        if group == "unified_frame":
            status = _sync_status(capture)
            if status in ("failed", "invalid", "error"):
                continue
            if _capture_is_usable(capture):
                return "unified_frame"

    if model in ("gpu", "gpu_frame"):
        return "gpu_frame"
    for capture in captures:
        if _capture_group(capture) == "gpu_frame" and _capture_is_usable(capture):
            return "gpu_frame"

    if model in ("unity", "unity_frame", "frame"):
        return "unity_frame"
    for capture in captures:
        if _capture_group(capture) == "unity_frame" and _capture_is_usable(capture):
            return "unity_frame"

    if model in ("memory", "mem", "memory_snapshot"):
        return "memory"
    for capture in captures:
        if _capture_group(capture) == "memory" and _capture_is_usable(capture):
            return "memory"

    if model in ("normal", "pk", "performance", "apm"):
        return "performance"
    if _has_performance_data(result, metadata):
        return "performance"
    return "incomplete"


def _relevant_captures(data, report_type):
    entries = []
    for capture in _captures(data):
        if _capture_group(capture) == report_type:
            entries.append(capture)
    # Fallback for reports classified by result model but storing entries with
    # a missing/unknown kind.
    if not entries and report_type in CAPTURE_TYPES:
        for capture in _captures(data):
            if not _capture_group(capture):
                entries.append(capture)
    return entries


# ---------------------------------------------------------------- completeness


def _channel_has_points(logs, channel):
    logs = _sub_dict(logs)
    if channel == "cpu":
        cpu = _sub_dict(logs.get("cpu"))
        return bool(_point_pairs(cpu.get("cpuAppData")) or _point_pairs(cpu.get("cpuSysData")))
    if channel == "memory":
        mem = _sub_dict(logs.get("mem"))
        if _point_pairs(mem.get("memTotalData")) or _point_pairs(mem.get("memSwapData")):
            return True
        detail = _sub_dict(_sub_dict(logs.get("mem_detail")).get("memory_detail"))
        return any(_point_pairs(value) for value in detail.values())
    if channel == "fps":
        fps = _sub_dict(logs.get("fps"))
        return bool(_point_pairs(fps.get("fps")) or _point_pairs(fps.get("jank")))
    if channel == "gpu":
        gpu = _sub_dict(logs.get("gpu"))
        if _point_pairs(gpu.get("gpu")):
            return True
        stats = _sub_dict(_sub_dict(logs.get("gpu_stats")).get("charts"))
        return _has_series(stats)
    if channel == "network":
        flow = _sub_dict(logs.get("flow"))
        return bool(_point_pairs(flow.get("upFlow")) or _point_pairs(flow.get("downFlow")))
    if channel == "file_io":
        io_log = _sub_dict(logs.get("file_io"))
        return bool(_point_pairs(io_log.get("read")) or _point_pairs(io_log.get("write")))
    if channel == "thermal":
        thermal = _sub_dict(_sub_dict(logs.get("thermal")).get("thermal"))
        return any(_point_pairs(value) for value in thermal.values())
    if channel == "jank":
        fps = _sub_dict(logs.get("fps"))
        return bool(_point_pairs(fps.get("jank")))
    return False


def _log_files_channels(names):
    lowered = [_as_text(name).lower() for name in names]
    channels = {channel: False for channel in CORE_CHANNELS + OPTIONAL_CHANNELS}
    for name in lowered:
        if name.startswith(("cpu_app", "cpu_sys")):
            channels["cpu"] = True
        if name.startswith(("mem_total", "mem_swap")):
            channels["memory"] = True
        if name.startswith("fps"):
            channels["fps"] = True
        if name.startswith("gpu"):
            channels["gpu"] = True
        if name.startswith(("upflow", "downflow", "pre_net", "end_net")):
            channels["network"] = True
        if name.startswith(("file_read", "file_write")):
            channels["file_io"] = True
        if name.startswith("thermal"):
            channels["thermal"] = True
        if name.startswith("jank"):
            channels["jank"] = True
    return channels


def _sample_count(logs):
    longest = 0
    for points in _iter_point_lists(logs):
        longest = max(longest, len(points))
    return longest if longest > 0 else None


def _duration(data, logs):
    time_range = _sub_dict(data.get("time_range"))
    start = _as_float(time_range.get("min"))
    end = _as_float(time_range.get("max"))
    if start is not None and end is not None and end > start:
        return _round(end - start, 3)
    xs = []
    for points in _iter_point_lists(logs):
        xs.extend(x for x, _y in points)
    if xs:
        span = max(xs) - min(xs)
        if end is not None and start is not None and end > start:
            return _round(end - start, 3)
        return _round(max(span, 0.0), 3)
    if start is not None and end is not None and end > start:
        return _round(end - start, 3)
    return None


def _capture_validation(entries, report_type):
    total = len(entries)
    validation = {
        "status": "not_collected",
        "total": total,
        "complete": 0,
        "invalid": 0,
        "unverified": 0,
        "verified": 0,
        "sync_statuses": [],
    }
    if report_type == "performance":
        validation["status"] = "not_applicable"
        return validation
    if total == 0:
        return validation

    invalid = 0
    unverified = 0
    sync_statuses = []
    for entry in entries:
        status = _sync_status(entry)
        if status:
            sync_statuses.append(status)
        if status in ("failed", "invalid", "error"):
            invalid += 1
            continue
        if entry.get("valid") is False or entry.get("complete") is False:
            invalid += 1
            continue
        if report_type == "unified_frame":
            if status in ("strict", "exact", "verified"):
                continue
            unverified += 1
    complete = total - invalid
    verified = complete - unverified
    validation["complete"] = complete
    validation["invalid"] = invalid
    validation["unverified"] = unverified
    validation["verified"] = verified
    validation["sync_statuses"] = sorted(set(sync_statuses))
    if invalid == total:
        validation["status"] = "invalid"
    elif invalid > 0:
        validation["status"] = "partial"
    elif unverified > 0:
        validation["status"] = "unverified"
    else:
        validation["status"] = "ok"
    return validation


def _performance_completeness(data):
    logs = _sub_dict(data.get("logs"))
    log_names = data.get("log_files")
    if not isinstance(log_names, (list, tuple, set)):
        log_names = []
    has_points = _has_series(logs)
    if has_points:
        channels = {
            channel: _channel_has_points(logs, channel)
            for channel in CORE_CHANNELS + OPTIONAL_CHANNELS
        }
    elif log_names:
        channels = _log_files_channels(log_names)
    else:
        channels = {
            channel: False for channel in CORE_CHANNELS + OPTIONAL_CHANNELS
        }
    present_core = [channel for channel in CORE_CHANNELS if channels[channel]]
    missing = [channel for channel in CORE_CHANNELS if not channels[channel]]
    optional_missing = [
        channel for channel in OPTIONAL_CHANNELS if not channels[channel]
    ]
    sample_count = _sample_count(logs) if has_points else None
    duration = _duration(data, logs) if has_points else None
    any_present = any(channels.values())
    if not any_present:
        status = "incomplete"
        coverage = None
    else:
        coverage = _round(len(present_core) / float(len(CORE_CHANNELS)), 4)
        status = "complete" if not missing else "partial"
    validation = _capture_validation(_captures(data), "performance")
    return {
        "status": status,
        "report_type": "performance",
        "duration": duration,
        "sample_count": sample_count,
        "expected_count": len(CORE_CHANNELS),
        "missing_count": len(missing),
        "coverage": coverage,
        "missing": missing,
        "optional_missing": optional_missing,
        "channels": channels,
        "capture_count": len(_captures(data)),
        "capture_validation": validation,
    }


def _capture_completeness(data, report_type):
    entries = _relevant_captures(data, report_type)
    validation = _capture_validation(entries, report_type)
    total = len(entries)
    missing = []
    if total == 0:
        status = "incomplete"
        coverage = None
        missing = ["capture"]
        sample_count = None
        missing_count = 1
        expected_count = 1
    else:
        for entry in entries:
            if entry.get("valid") is False or entry.get("complete") is False:
                name = _as_text(entry.get("name")) or "capture"
                missing.append(name)
                continue
            if _sync_status(entry) in ("failed", "invalid", "error"):
                missing.append(_as_text(entry.get("name")) or "capture")
        valid = total - len(missing)
        coverage = _round(valid / float(total), 4)
        status = "complete" if validation["status"] == "ok" else "partial"
        sample_count = total
        missing_count = len(missing)
        expected_count = total
    duration = _duration(data, {})
    return {
        "status": status,
        "report_type": report_type,
        "duration": duration,
        "sample_count": sample_count,
        "expected_count": expected_count,
        "missing_count": missing_count,
        "coverage": coverage,
        "missing": missing,
        "optional_missing": [],
        "channels": {},
        "capture_count": total,
        "capture_validation": validation,
    }


def _incomplete_completeness(data, report_type):
    validation = _capture_validation(_captures(data), report_type)
    return {
        "status": "incomplete",
        "report_type": report_type,
        "duration": None,
        "sample_count": None,
        "expected_count": 0,
        "missing_count": 0,
        "coverage": None,
        "missing": [],
        "optional_missing": [],
        "channels": {},
        "capture_count": len(_captures(data)),
        "capture_validation": validation,
    }


def report_completeness(report) -> dict:
    """Return completeness details for a report dictionary or object."""
    data = _mapping(report)
    report_type = classify_report(data)
    if report_type == "performance":
        return _performance_completeness(data)
    if report_type in CAPTURE_TYPES:
        return _capture_completeness(data, report_type)
    return _incomplete_completeness(data, report_type)


# --------------------------------------------------------------- perf analysis


def _sum_series(first, second):
    if first and second:
        second_map = {x: y for x, y in second}
        common = [(x, y + second_map[x]) for x, y in first if x in second_map]
        if common:
            return common
        return list(first)
    return list(first or second)


def _series_stats(points):
    values = _values(points)
    if not values:
        return {
            "count": 0,
            "avg": None,
            "min": None,
            "max": None,
            "p50": None,
            "p95": None,
            "p1": None,
        }
    return {
        "count": len(values),
        "avg": _round(_mean(values)),
        "min": _round(min(values)),
        "max": _round(max(values)),
        "p50": _round(_percentile(values, 0.50)),
        "p95": _round(_percentile(values, 0.95)),
        "p1": _low1(values),
    }


def _performance_series(data):
    logs = _sub_dict(data.get("logs"))
    cpu = _sub_dict(logs.get("cpu"))
    mem = _sub_dict(logs.get("mem"))
    mem_detail = _sub_dict(_sub_dict(logs.get("mem_detail")).get("memory_detail"))
    fps = _sub_dict(logs.get("fps"))
    gpu = _sub_dict(logs.get("gpu"))
    flow = _sub_dict(logs.get("flow"))
    io_log = _sub_dict(logs.get("file_io"))
    thermal = _sub_dict(_sub_dict(logs.get("thermal")).get("thermal"))
    unity_charts = _sub_dict(_sub_dict(logs.get("unity_stats")).get("charts"))
    return {
        "fps": _point_pairs(fps.get("fps")),
        "jank": _point_pairs(fps.get("jank")),
        "cpu_app": _point_pairs(cpu.get("cpuAppData")),
        "cpu_sys": _point_pairs(cpu.get("cpuSysData")),
        "mem_total": _point_pairs(mem.get("memTotalData")),
        "mem_swap": _point_pairs(mem.get("memSwapData")),
        "mem_detail": {
            str(key): _point_pairs(value)
            for key, value in mem_detail.items()
            if _point_pairs(value)
        },
        "gpu": _point_pairs(gpu.get("gpu")),
        "flow_up": _point_pairs(flow.get("upFlow")),
        "flow_down": _point_pairs(flow.get("downFlow")),
        "io_read": _point_pairs(io_log.get("read")),
        "io_write": _point_pairs(io_log.get("write")),
        "thermal": {
            str(key): _point_pairs(value)
            for key, value in thermal.items()
            if _point_pairs(value)
        },
        "cpu_frame_ms": _point_pairs(unity_charts.get("cpu_frame_ms")),
        "gpu_frame_ms": _point_pairs(unity_charts.get("gpu_frame_ms")),
        "render_frame_ms": _point_pairs(unity_charts.get("render_frame_ms")),
    }


def _safe_series_delta(points):
    if len(points) < 2:
        return None
    ordered = sorted(points, key=lambda item: item[0])
    return _round(ordered[-1][1] - ordered[0][1])


def _performance_metrics(series, completeness):
    fps_stats = _series_stats(series["fps"])
    cpu_usage = _sum_series(series["cpu_app"], series["cpu_sys"])
    if series["cpu_frame_ms"]:
        cpu_p95 = _p95(_values(series["cpu_frame_ms"]))
        cpu_unit = "ms"
        cpu_source = "unity_stats.cpu_frame_ms"
    elif cpu_usage:
        cpu_p95 = _p95(_values(cpu_usage))
        cpu_unit = "%"
        cpu_source = "cpu"
    else:
        cpu_p95 = None
        cpu_unit = "ms"
        cpu_source = ""
    if series["gpu_frame_ms"]:
        gpu_p95 = _p95(_values(series["gpu_frame_ms"]))
        gpu_unit = "ms"
        gpu_source = "unity_stats.gpu_frame_ms"
    elif series["gpu"]:
        gpu_p95 = _p95(_values(series["gpu"]))
        gpu_unit = "%"
        gpu_source = "gpu"
    else:
        gpu_p95 = None
        gpu_unit = "ms"
        gpu_source = ""
    render_p95 = (
        _p95(_values(series["render_frame_ms"]))
        if series["render_frame_ms"]
        else None
    )
    jank_count = None
    if series["jank"]:
        jank_count = int(round(sum(_values(series["jank"]))))
    mem_total = series["mem_total"]
    memory_peak = _round(max(_values(mem_total))) if mem_total else None
    memory_growth = _safe_series_delta(mem_total)
    thermal_peak = None
    thermal_source = ""
    for sensor, points in series["thermal"].items():
        for _x, value in points:
            if thermal_peak is None or value > thermal_peak:
                thermal_peak = value
                thermal_source = sensor
    thermal_peak = _round(thermal_peak) if thermal_peak is not None else None
    return {
        "fps": fps_stats,
        "cpu_p95": cpu_p95,
        "cpu_unit": cpu_unit,
        "cpu_source": cpu_source,
        "gpu_p95": gpu_p95,
        "gpu_unit": gpu_unit,
        "gpu_source": gpu_source,
        "render_p95": render_p95,
        "jank_count": jank_count,
        "memory_peak": memory_peak,
        "memory_growth": memory_growth,
        "thermal_peak": thermal_peak,
        "thermal_source": thermal_source,
    }


def _kpi(key, label, value, unit="", detail=None):
    entry = {
        "key": key,
        "label": label,
        "value": value,
        "unit": unit,
        "status": "ok" if value is not None else "not_collected",
    }
    if detail:
        entry["detail"] = detail
    return entry


def _performance_kpis(metrics, completeness):
    fps = metrics["fps"]
    fps_detail = {}
    if fps["p50"] is not None:
        fps_detail["p50"] = fps["p50"]
    if fps["p95"] is not None:
        fps_detail["p95"] = fps["p95"]
    duration = completeness.get("duration")
    return [
        _kpi("duration", "采集时长", duration, "s"),
        _kpi("sample_count", "样本数", completeness.get("sample_count"), "个"),
        _kpi("coverage", "覆盖率", completeness.get("coverage"), "ratio"),
        _kpi("fps_avg", "平均 FPS", fps["avg"], "fps", fps_detail or None),
        _kpi("fps_p1", "FPS 1% Low", fps["p1"], "fps"),
        _kpi("jank_count", "Jank 次数", metrics["jank_count"], "次"),
        _kpi(
            "cpu_p95", "CPU P95", metrics["cpu_p95"], metrics["cpu_unit"],
            {"source": metrics["cpu_source"]} if metrics["cpu_source"] else None,
        ),
        _kpi(
            "gpu_p95", "GPU P95", metrics["gpu_p95"], metrics["gpu_unit"],
            {"source": metrics["gpu_source"]} if metrics["gpu_source"] else None,
        ),
        _kpi("render_p95", "Render P95", metrics["render_p95"], "ms"),
        _kpi("memory_peak", "内存峰值", metrics["memory_peak"], "MB"),
        _kpi("memory_growth", "内存增长", metrics["memory_growth"], "MB"),
        _kpi(
            "thermal_peak", "温度峰值", metrics["thermal_peak"], "°C",
            {"source": metrics["thermal_source"]}
            if metrics["thermal_source"] else None,
        ),
    ]


# --------------------------------------------------------------- compositions


def _composition(status, items):
    return {"status": status, "items": items}


def _composition_item(key, label, value, unit=""):
    return {"key": key, "label": label, "value": _round(value), "unit": unit}


def _empty_compositions():
    return {
        "cpu": _composition("not_collected", []),
        "memory": _composition("not_collected", []),
        "network": _composition("not_collected", []),
        "io": _composition("not_collected", []),
    }


def _performance_compositions(series):
    compositions = _empty_compositions()
    cpu_items = []
    cpu_app_avg = _mean(_values(series["cpu_app"]))
    cpu_sys_avg = _mean(_values(series["cpu_sys"]))
    if cpu_app_avg is not None:
        cpu_items.append(_composition_item("app", "CPU App", cpu_app_avg, "%"))
    if cpu_sys_avg is not None:
        cpu_items.append(
            _composition_item("system", "CPU System", cpu_sys_avg, "%")
        )
    if cpu_items:
        compositions["cpu"] = _composition("ok", cpu_items)

    memory_items = []
    for key, points in series["mem_detail"].items():
        average = _mean(_values(points))
        if average is not None:
            memory_items.append(
                _composition_item(
                    key, _MEMORY_LABELS.get(key, key), average, "MB"
                )
            )
    if not memory_items:
        total_avg = _mean(_values(series["mem_total"]))
        swap_avg = _mean(_values(series["mem_swap"]))
        if total_avg is not None:
            memory_items.append(
                _composition_item("total", "内存总量", total_avg, "MB")
            )
        if swap_avg is not None:
            memory_items.append(
                _composition_item("swap", "Swap", swap_avg, "MB")
            )
    if memory_items:
        compositions["memory"] = _composition("ok", memory_items)

    network_items = []
    up_total = sum(_values(series["flow_up"])) if series["flow_up"] else None
    down_total = sum(_values(series["flow_down"])) if series["flow_down"] else None
    if up_total is not None:
        network_items.append(
            _composition_item("up", "上行", up_total / 1024.0, "MB")
        )
    if down_total is not None:
        network_items.append(
            _composition_item("down", "下行", down_total / 1024.0, "MB")
        )
    if network_items:
        compositions["network"] = _composition("ok", network_items)

    io_items = []
    read_total = sum(_values(series["io_read"])) if series["io_read"] else None
    write_total = sum(_values(series["io_write"])) if series["io_write"] else None
    if read_total is not None:
        io_items.append(
            _composition_item("read", "读取", read_total / 1024.0, "MB")
        )
    if write_total is not None:
        io_items.append(
            _composition_item("write", "写入", write_total / 1024.0, "MB")
        )
    if io_items:
        compositions["io"] = _composition("ok", io_items)
    return compositions


# -------------------------------------------------------------------- charts


def _series_points(points):
    return [{"x": x, "y": y} for x, y in points]


def _chart(unit, series, references=None):
    clean = [
        {"name": name, "points": _series_points(points)}
        for name, points in series
        if points
    ]
    payload = {
        "status": "ok" if clean else "not_collected",
        "unit": unit,
        "series": clean,
    }
    if references:
        payload["references"] = references
    return payload


def _performance_charts(series):
    frame_series = [
        ("CPU 帧耗时", series["cpu_frame_ms"]),
        ("GPU 帧耗时", series["gpu_frame_ms"]),
        ("Render 帧耗时", series["render_frame_ms"]),
    ]
    thermal_series = list(series["thermal"].items())
    return {
        "fps": _chart(
            "fps",
            [("FPS", series["fps"])],
            [
                {"value": 60.0, "label": "60 FPS"},
                {"value": 30.0, "label": "30 FPS"},
            ],
        ),
        "jank": _chart("次", [("Jank", series["jank"])]),
        "frame_time": _chart("ms", frame_series),
        "memory": _chart("MB", [("内存", series["mem_total"])]),
        "thermal": _chart(
            "°C",
            thermal_series,
            [
                {"value": THERMAL_WARNING, "label": "warning"},
                {"value": THERMAL_CRITICAL, "label": "critical"},
            ],
        ),
        "cpu": _chart(
            "%",
            [("CPU App", series["cpu_app"]), ("CPU System", series["cpu_sys"])],
        ),
        "gpu": _chart("%", [("GPU", series["gpu"])]),
        "network": _chart(
            "KB",
            [("上行", series["flow_up"]), ("下行", series["flow_down"])],
        ),
        "io": _chart(
            "KB",
            [("读取", series["io_read"]), ("写入", series["io_write"])],
        ),
    }


# ------------------------------------------------------------------ hotspots


def _performance_hotspots(series):
    slow_points = [
        {
            "type": "slow_frame",
            "label": "低帧率帧",
            "time": x,
            "value": _round(value),
            "unit": "fps",
            "threshold": FPS_WARNING,
            "risk": "critical" if value < FPS_CRITICAL else "warning",
            "source": "fps",
        }
        for x, value in series["fps"]
        if value < FPS_WARNING
    ]
    slow_points.sort(key=lambda item: item["value"])
    slow = slow_points[:10]

    jank_points = [
        {
            "type": "jank",
            "label": "Jank",
            "time": x,
            "value": _round(value),
            "unit": "次",
            "risk": "warning",
            "source": "jank",
        }
        for x, value in series["jank"]
        if value > 0
    ]
    jank_points.sort(key=lambda item: (-item["value"], item["time"]))

    thermal_points = []
    for sensor, points in series["thermal"].items():
        for x, value in points:
            if value >= THERMAL_WARNING:
                thermal_points.append(
                    {
                        "type": "thermal",
                        "label": sensor,
                        "time": x,
                        "value": _round(value),
                        "unit": "°C",
                        "threshold": THERMAL_WARNING,
                        "risk": (
                            "critical"
                            if value >= THERMAL_CRITICAL
                            else "warning"
                        ),
                        "source": "thermal",
                    }
                )
    thermal_points.sort(key=lambda item: -item["value"])
    return slow + jank_points[:10] + thermal_points[:10]


# ------------------------------------------------------------------ evidence


def _build_evidence(data, report_type):
    result = _sub_dict(data.get("result"))
    evidence = []
    for capture in _captures(data):
        kind = _as_text(capture.get("kind")) or _capture_group(capture) or "capture"
        status = "available"
        if capture.get("valid") is False or capture.get("complete") is False:
            status = "incomplete"
        elif _sync_status(capture) in ("failed", "invalid", "error"):
            status = "invalid"
        elif report_type == "unified_frame" and _sync_status(capture) not in (
            "strict",
            "exact",
            "verified",
        ):
            status = "unverified"
        item = {
            "kind": kind,
            "name": _as_text(capture.get("name")),
            "status": status,
        }
        for key in ("path", "api", "capture_token", "sync_status"):
            value = capture.get(key)
            if value not in (None, ""):
                item[key] = value
        if "complete" in capture:
            item["complete"] = bool(capture.get("complete"))
        evidence.append(item)
    video = result.get("video")
    if video not in (None, "", 0, False):
        evidence.append(
            {"kind": "video", "name": str(video), "status": "available"}
        )
    logs = _sub_dict(data.get("logs"))
    for key, payload in logs.items():
        if _has_series(payload):
            evidence.append(
                {"kind": "log", "name": str(key), "status": "available"}
            )
    log_names = data.get("log_files")
    if not any(_has_series(payload) for payload in logs.values()) and isinstance(
        log_names, (list, tuple, set)
    ):
        for name in list(log_names):
            evidence.append(
                {"kind": "log", "name": _as_text(name), "status": "available"}
            )
    return evidence


# ----------------------------------------------------------- recommendations


def _recommendations(report_type, completeness, metrics=None, hotspots=None):
    recommendations = []
    status = completeness.get("status")
    validation = _sub_dict(completeness.get("capture_validation"))
    validation_status = validation.get("status")
    if status == "incomplete":
        if report_type == "incomplete":
            recommendations.append("报告缺少可读数据，请确认采集是否完整完成")
        elif report_type == "performance":
            recommendations.append("核心性能日志缺失，暂无法给出性能结论")
        else:
            recommendations.append("未找到可用的捕获文件，请重新抓取")
    elif status == "partial":
        missing = completeness.get("missing") or []
        if report_type == "performance" and missing:
            recommendations.append("缺少核心指标: {}".format(", ".join(missing)))
    if validation_status == "invalid":
        recommendations.append("捕获文件不完整或校验失败，请重新抓取")
    elif validation_status == "partial":
        recommendations.append("部分捕获文件校验失败或缺失，请检查证据文件")
    elif validation_status == "unverified":
        recommendations.append("综合帧未通过严格同帧校验，结论仅作参考")
    if report_type == "performance" and metrics:
        fps_avg = metrics["fps"]["avg"]
        if fps_avg is not None and fps_avg < FPS_WARNING:
            recommendations.append("平均帧率偏低，建议排查渲染与主线程瓶颈")
        if metrics["jank_count"]:
            recommendations.append("检测到 Jank，建议结合慢帧热点定位卡顿来源")
        if metrics["thermal_peak"] is not None and metrics["thermal_peak"] >= THERMAL_WARNING:
            recommendations.append(
                "温度峰值达到 {:.1f}°C，建议检查散热或降低负载".format(
                    metrics["thermal_peak"]
                )
            )
    return recommendations


# --------------------------------------------------------------------- health


def _kpi_value_map(kpis):
    values = {}
    if isinstance(kpis, dict):
        for key, item in kpis.items():
            if isinstance(item, dict):
                if item.get("status") == "not_collected":
                    continue
                value = _as_float(item.get("value"))
            else:
                value = _as_float(item)
            if value is not None:
                values[str(key)] = value
        return values
    if isinstance(kpis, (list, tuple)):
        for item in kpis:
            if not isinstance(item, dict):
                continue
            key = item.get("key") or item.get("name") or item.get("id")
            if not key or item.get("status") == "not_collected":
                continue
            value = _as_float(item.get("value"))
            if value is not None:
                values[str(key)] = value
    return values


def health_state(presentation_data) -> str:
    """Derive ``good/warning/critical/incomplete`` from presentation data."""
    data = _mapping(presentation_data)
    if not data:
        return "incomplete"
    report_type = _as_text(data.get("report_type"))
    if report_type == "incomplete":
        return "incomplete"
    completeness = _sub_dict(data.get("completeness"))
    kpis = data.get("kpis")
    hotspots = [
        item for item in _sub_list(data.get("hotspots")) if isinstance(item, dict)
    ]
    if not completeness and not kpis and not hotspots:
        return "incomplete"
    status = _as_text(completeness.get("status"))
    if status == "incomplete":
        return "incomplete"

    validation = _sub_dict(completeness.get("capture_validation"))
    validation_status = _as_text(validation.get("status"))
    if validation_status == "invalid":
        return "critical"

    critical = False
    warning = validation_status in ("unverified", "partial") or status == "partial"

    if any(_as_text(item.get("risk")) == "critical" for item in hotspots):
        critical = True
    if any(_as_text(item.get("risk")) == "warning" for item in hotspots):
        warning = True

    values = _kpi_value_map(kpis)
    for key in (
        "fps_avg",
        "fps_p1",
        "jank_count",
        "duration",
        "coverage",
        "thermal_peak",
    ):
        if key not in values:
            direct = _as_float(data.get(key))
            if direct is not None:
                values[key] = direct
    fps_avg = values.get("fps_avg")
    if fps_avg is not None:
        if fps_avg < FPS_CRITICAL:
            critical = True
        elif fps_avg < FPS_WARNING:
            warning = True
    fps_p1 = values.get("fps_p1")
    if fps_p1 is not None:
        if fps_p1 < FPS_P1_CRITICAL:
            critical = True
        elif fps_p1 < FPS_P1_WARNING:
            warning = True
    jank_count = values.get("jank_count")
    if jank_count is not None and jank_count > 0:
        duration = values.get("duration")
        if duration is None:
            duration = _as_float(completeness.get("duration"))
        rate = (
            jank_count * 60.0 / duration
            if duration is not None and duration > 0
            else jank_count
        )
        if rate >= JANK_RATE_CRITICAL or jank_count >= 10:
            critical = True
        elif rate > JANK_RATE_WARNING:
            warning = True
    thermal_peak = values.get("thermal_peak")
    if thermal_peak is not None:
        if thermal_peak >= THERMAL_CRITICAL:
            critical = True
        elif thermal_peak >= THERMAL_WARNING:
            warning = True
    coverage = values.get("coverage")
    if coverage is None:
        coverage = _as_float(completeness.get("coverage"))
    if coverage is not None and coverage < 0.5:
        warning = True

    if critical:
        return "critical"
    if warning:
        return "warning"
    return "good"


# ------------------------------------------------------------------- builder


def _capture_kpis(report_type, completeness):
    validation = _sub_dict(completeness.get("capture_validation"))
    total = completeness.get("capture_count") or 0
    complete = validation.get("complete")
    kpis = [
        _kpi("capture_count", "捕获数量", total if total else None, "个"),
        _kpi(
            "capture_complete",
            "完整捕获",
            complete if total else None,
            "个",
        ),
    ]
    if report_type == "unified_frame":
        kpis.append(
            _kpi(
                "sync_verified",
                "严格校验",
                validation.get("verified") if total else None,
                "个",
            )
        )
    return kpis


def build_presentation(report) -> ReportPresentation:
    """Build the UI-facing presentation model for any kind of report."""
    data = _mapping(report)
    report_type = classify_report(data)
    completeness = report_completeness(data)
    if report_type == "performance":
        series = _performance_series(data)
        metrics = _performance_metrics(series, completeness)
        kpis = _performance_kpis(metrics, completeness)
        charts = _performance_charts(series)
        compositions = _performance_compositions(series)
        hotspots = _performance_hotspots(series)
        evidence = _build_evidence(data, report_type)
        recommendations = _recommendations(
            report_type, completeness, metrics, hotspots
        )
    else:
        metrics = None
        series = {}
        kpis = _capture_kpis(report_type, completeness)
        charts = {}
        compositions = _empty_compositions()
        hotspots = []
        evidence = _build_evidence(data, report_type)
        recommendations = _recommendations(
            report_type, completeness, metrics, hotspots
        )

    provisional = ReportPresentation(
        report_type=report_type,
        health="incomplete",
        completeness=completeness,
        kpis=kpis,
        charts=charts,
        compositions=compositions,
        hotspots=hotspots,
        evidence=evidence,
        recommendations=recommendations,
    )
    health = health_state(provisional)
    return ReportPresentation(
        report_type=report_type,
        health=health,
        completeness=completeness,
        kpis=kpis,
        charts=charts,
        compositions=compositions,
        hotspots=hotspots,
        evidence=evidence,
        recommendations=recommendations,
    )
