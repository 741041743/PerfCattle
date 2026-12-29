"""Unified report presentation model and report type classification.

This module is pure Python (no Qt, no Flask) so it can be used by the
application service, desktop widgets, exports and tests.  All missing data is
represented with ``None`` and ``status == "not_collected"`` rather than a
misleading zero.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, is_dataclass

from logzero import logger

from perfcattle.report.metric_catalog import (
    DEFAULT_COMPARE_THRESHOLD,
    KPI_COMPARE_RULES,
    KPI_LABELS,
    KPI_METRIC_ORDER,
    KPI_UNITS,
    hotspot_direction,
    kpi_direction,
    kpi_label,
    kpi_threshold,
    kpi_unit,
)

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
# Low-FPS sample ratio across the FPS samples, so a single outlier in a long
# capture does not dominate the report health.
SLOW_FPS_RATIO_WARNING = 0.05
SLOW_FPS_RATIO_CRITICAL = 0.20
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
    summary: str = ""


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


def _finite(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _as_float(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _finite(value)
    try:
        return _finite(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        return None


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _flag(value):
    """Strictly normalise a boolean-ish flag; unknown/garbage -> ``None``.

    Only real booleans (and numeric 0/1) plus explicit ``"true"``/``"false"``
    strings are recognised.  In particular a non-empty string such as
    ``"maybe"`` or ``"enabled"`` is never truthy.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 0:
            return False
        if value == 1:
            return True
        return None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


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
    try:
        result = sum(values) / float(len(values))
    except (OverflowError, ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def _safe_sum(values):
    if not values:
        return None
    try:
        total = sum(values)
    except (OverflowError, ValueError, TypeError):
        return None
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    number = float(total)
    return number if math.isfinite(number) else None


def _percentile(values, ratio):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0] if math.isfinite(ordered[0]) else None
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    result = ordered[lower] * (1.0 - weight) + ordered[upper] * weight
    return result if math.isfinite(result) else None


def _p95(values):
    return _round(_percentile(values, 0.95))


def _low1(values):
    """Raw average of the slowest/lowest 1% values (FPS 1% low)."""
    if not values:
        return None
    count = max(1, int(math.ceil(len(values) * 0.01)))
    ordered = sorted(values)
    total = _safe_sum(ordered[:count])
    if total is None:
        return None
    return _finite(total / float(count))


def _round(value, digits=2):
    number = _finite(value)
    if number is None:
        return None
    try:
        rounded = round(number, digits)
    except (OverflowError, ValueError):
        return None
    return rounded if math.isfinite(rounded) else None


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
        or _flag(capture.get("strict")) is True
    ):
        return "unified_frame"
    return ""


def _sync_status(capture):
    status = _as_text(capture.get("sync_status")).lower()
    if not status:
        sync = capture.get("sync")
        if isinstance(sync, dict):
            status = _as_text(sync.get("status")).lower()
    if not status and _flag(capture.get("strict")) is True:
        status = "strict"
    return status


def _captures(data):
    return [item for item in _sub_list(data.get("captures")) if isinstance(item, dict)]


def _explicit_flag_invalid(capture, key):
    """A present flag field that cannot be strictly normalised is invalid."""
    if key not in capture:
        return False
    return _flag(capture.get(key)) is None


def _capture_invalid(capture):
    if _explicit_flag_invalid(capture, "valid") or _explicit_flag_invalid(
        capture, "complete"
    ):
        return True
    if _flag(capture.get("valid")) is False:
        return True
    if _flag(capture.get("complete")) is False:
        return True
    if _sync_status(capture) in ("failed", "invalid", "error"):
        return True
    return False


def _capture_is_usable(capture):
    # Legacy entries without a flag field are usable; explicit invalid/garbage
    # flags are rejected by _capture_invalid().
    return not _capture_invalid(capture)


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
                if _flag(value) is False:
                    continue
                if value not in (None, "", 0):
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


def _is_known_log_filename(name):
    lowered = _as_text(name).lower()
    if lowered.endswith(".log"):
        return True
    return lowered in (
        "pre_net.json",
        "end_net.json",
        "init_thermal_temp.json",
        "current_thermal_temp.json",
    )


def _log_file_checks_channels(checks):
    """Map lightweight non-empty/content-checked log files to channels."""
    lowered = {
        _as_text(name).lower(): check
        for name, check in (checks or {}).items()
        if isinstance(check, dict)
    }

    def has_data(prefixes):
        for name, check in lowered.items():
            if name.startswith(tuple(prefixes)) and check.get("has_data") is True:
                return True
        return False

    return {
        "cpu": has_data(("cpu_app", "cpu_sys")),
        "memory": has_data(("mem_total", "mem_swap")),
        "fps": has_data(("fps",)),
        "gpu": has_data(("gpu",)),
        "network": has_data(("upflow", "downflow", "pre_net", "end_net")),
        "file_io": has_data(("file_read", "file_write")),
        "thermal": has_data(("thermal",)),
        "jank": has_data(("jank",)),
    }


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


def _duration(data, logs=None):
    time_range = _sub_dict(data.get("time_range"))
    start = _as_float(time_range.get("min"))
    end = _as_float(time_range.get("max"))
    if start is not None and end is not None and end > start:
        return _round(end - start, 3)
    xs = []
    for points in _iter_point_lists(_sub_dict(logs)):
        xs.extend(x for x, _y in points)
    if xs:
        return _round(max(max(xs) - min(xs), 0.0), 3)
    return None


def _invalid_capture_names(entries):
    names = []
    for entry in entries:
        if _capture_invalid(entry):
            names.append(_as_text(entry.get("name")) or "capture")
    return names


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
    if report_type == "performance" and total == 0:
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
        if _capture_invalid(entry):
            invalid += 1
            continue
        if report_type == "unified_frame":
            if status in ("strict", "exact", "verified"):
                continue
            unverified += 1
            continue
        if entry.get("verified") is False:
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
    log_checks = data.get("log_file_checks")
    if has_points:
        channels = {
            channel: _channel_has_points(logs, channel)
            for channel in CORE_CHANNELS + OPTIONAL_CHANNELS
        }
    elif isinstance(log_checks, dict) and log_checks:
        channels = _log_file_checks_channels(log_checks)
    elif log_names:
        channels = _log_files_channels(log_names)
    else:
        channels = {
            channel: False for channel in CORE_CHANNELS + OPTIONAL_CHANNELS
        }
    all_captures = _captures(data)
    validation = _capture_validation(all_captures, "performance")
    invalid_captures = _invalid_capture_names(all_captures)
    present_core = [channel for channel in CORE_CHANNELS if channels[channel]]
    missing_core = [channel for channel in CORE_CHANNELS if not channels[channel]]
    optional_missing = [
        channel for channel in OPTIONAL_CHANNELS if not channels[channel]
    ]
    missing = missing_core + invalid_captures
    sample_count = _sample_count(logs) if has_points else None
    duration = _duration(data, logs) if has_points else None
    any_present = any(channels.values()) or bool(all_captures)
    valid_captures = int(validation.get("complete") or 0)
    expected_count = len(CORE_CHANNELS) + len(all_captures)
    if not any_present:
        status = "incomplete"
        coverage = None
    else:
        coverage = _round(
            (len(present_core) + valid_captures) / float(expected_count), 4
        )
        if coverage == 0:
            status = "incomplete"
        elif not missing:
            status = "complete"
        else:
            status = "partial"
    return {
        "status": status,
        "report_type": "performance",
        "duration": duration,
        "sample_count": sample_count,
        "expected_count": expected_count,
        "missing_count": len(missing),
        "coverage": coverage,
        "missing": missing,
        "optional_missing": optional_missing,
        "channels": channels,
        "capture_count": len(all_captures),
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
        missing = _invalid_capture_names(entries)
        valid = total - len(missing)
        coverage = _round(valid / float(total), 4)
        if valid == 0:
            status = "incomplete"
        elif valid < total:
            status = "partial"
        else:
            status = "complete"
        sample_count = total
        missing_count = len(missing)
        expected_count = total
    duration = _duration(data)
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


# ------------------------------------------------------- card list helpers


def _presentation_dict(value):
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    if is_dataclass(value) and not isinstance(value, type):
        try:
            return asdict(value)
        except Exception:
            pass
    if hasattr(value, "__dict__"):
        try:
            return dict(vars(value))
        except Exception:
            pass
    return {}


def card_kpi_metrics(presentation) -> dict:
    """Extract display-only card KPI fields from a presentation model."""
    data = _presentation_dict(presentation)
    kpis = {
        str(item.get("key") or ""): item
        for item in (data.get("kpis") or [])
        if isinstance(item, dict)
    }

    def number(key):
        raw = (kpis.get(key) or {}).get("value")
        return _finite(raw)

    def unit(key, value):
        if value is None:
            return ""
        return str((kpis.get(key) or {}).get("unit") or "")

    fps_p1 = number("fps_p1")
    cpu_p95 = number("cpu_p95")
    memory_peak = number("memory_peak")
    return {
        "fps_p1": fps_p1,
        "cpu_p95": cpu_p95,
        "cpu_p95_unit": unit("cpu_p95", cpu_p95),
        "memory_peak": memory_peak,
        "memory_peak_unit": unit("memory_peak", memory_peak),
    }


def card_anomaly_count(presentation) -> int | None:
    """Return analyzed anomaly count, or ``None`` when analysis did not run.

    Only reports whose analysis actually parsed data (performance logs or
    capture-type validation) produce a number. Incomplete reports and
    performance reports without parsed logs/hotspots stay uncollected so the
    UI can distinguish a known zero from missing analysis.
    """
    data = _presentation_dict(presentation)
    report_type = str(data.get("report_type") or "")
    if report_type == "incomplete":
        return None
    completeness = data.get("completeness")
    completeness = completeness if isinstance(completeness, dict) else {}
    hotspots = data.get("hotspots")
    hotspots = hotspots if isinstance(hotspots, list) else []
    validation = completeness.get("capture_validation")
    validation = validation if isinstance(validation, dict) else {}
    try:
        invalid = max(0, int(validation.get("invalid") or 0))
    except (TypeError, ValueError):
        invalid = 0
    count = len(hotspots) + invalid
    if report_type == "performance":
        if str(completeness.get("status") or "") not in (
            "partial",
            "complete",
        ):
            return None
        if completeness.get("sample_count") is None:
            return None
        channels = completeness.get("channels")
        channels = channels if isinstance(channels, dict) else {}
        has_channel = any(bool(value) for value in channels.values())
        if not has_channel and not hotspots:
            return None
        return count
    if report_type in CAPTURE_TYPES:
        if not isinstance(completeness.get("capture_validation"), dict):
            return None
        if not completeness.get("capture_validation"):
            return None
        status = str(validation.get("status") or "")
        if status in ("", "not_collected", "not_applicable"):
            return None
        try:
            total = int(validation.get("total"))
        except (TypeError, ValueError):
            return None
        if total <= 0:
            return None
        capture_count = completeness.get("capture_count")
        if capture_count is not None:
            try:
                if int(capture_count) <= 0:
                    return None
            except (TypeError, ValueError):
                return None
        return count
    return None


def card_enrichment_from_report(report) -> dict | None:
    """Derive display-only card KPI/anomaly overrides from a loaded report.

    Accepts ``ReportData``-like objects (with a ``presentation`` mapping) or
    dictionaries. Falls back to ``build_presentation`` when no presentation
    was attached. Returns ``None`` if nothing usable can be derived.
    """
    if report is None:
        return None
    if isinstance(report, dict):
        candidate = report.get("presentation")
    else:
        candidate = getattr(report, "presentation", None)
    presentation = None
    if candidate:
        candidate = _presentation_dict(candidate)
        if candidate:
            presentation = candidate
    if not presentation:
        data = report if isinstance(report, dict) else _mapping(report)
        try:
            built = build_presentation(data)
            presentation = _presentation_dict(built)
        except Exception:
            presentation = None
    if not isinstance(presentation, dict) or not presentation:
        return None
    if not any(
        key in presentation
        for key in ("report_type", "kpis", "hotspots", "completeness")
    ):
        return None
    enrichment = card_kpi_metrics(presentation)
    enrichment["anomaly_count"] = card_anomaly_count(presentation)
    health = _as_text(presentation.get("health"))
    if health in ("good", "warning", "critical", "incomplete"):
        enrichment["health"] = health
    summary = presentation.get("summary")
    if isinstance(summary, str) and summary.strip():
        enrichment["summary"] = summary
    completeness = presentation.get("completeness")
    if isinstance(completeness, dict) and completeness:
        enrichment["completeness"] = dict(completeness)
    return enrichment


# --------------------------------------------------------------- perf analysis


def _sum_series(first, second):
    if first and second:
        second_map = {x: y for x, y in second}
        common = []
        for x, y in first:
            if x not in second_map:
                continue
            total = y + second_map[x]
            if math.isfinite(total):
                common.append((x, total))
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
        "avg": _mean(values),
        "min": _finite(min(values)),
        "max": _finite(max(values)),
        "p50": _finite(_percentile(values, 0.50)),
        "p95": _finite(_percentile(values, 0.95)),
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


def _performance_metrics(series):
    fps_stats = _series_stats(series["fps"])
    fps_values = _values(series["fps"])
    slow_count = (
        sum(1 for value in fps_values if value < FPS_WARNING)
        if fps_values
        else None
    )
    slow_ratio = (
        _finite(slow_count / float(len(fps_values)))
        if slow_count is not None and fps_values
        else None
    )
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
        jank_total = _safe_sum(_values(series["jank"]))
        if jank_total is not None:
            jank_count = int(round(jank_total))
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
    thermal_peak = _finite(thermal_peak)
    up_total = (
        _safe_sum(_values(series["flow_up"]))
        if series["flow_up"]
        else None
    )
    down_total = (
        _safe_sum(_values(series["flow_down"]))
        if series["flow_down"]
        else None
    )
    network_total = None
    if up_total is not None or down_total is not None:
        network_total = (up_total or 0.0) + (down_total or 0.0)
    read_total = (
        _safe_sum(_values(series["io_read"]))
        if series["io_read"]
        else None
    )
    write_total = (
        _safe_sum(_values(series["io_write"]))
        if series["io_write"]
        else None
    )
    file_io_total = None
    if read_total is not None or write_total is not None:
        file_io_total = (read_total or 0.0) + (write_total or 0.0)
    return {
        "fps": fps_stats,
        "fps_slow_count": slow_count,
        "fps_slow_ratio": slow_ratio,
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
        "network_total": _round(network_total / 1024.0)
        if network_total is not None
        else None,
        "file_io_total": _round(file_io_total / 1024.0)
        if file_io_total is not None
        else None,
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
        fps_detail["p50"] = _round(fps["p50"])
    if fps["p95"] is not None:
        fps_detail["p95"] = _round(fps["p95"])
    if fps["avg"] is not None:
        fps_detail["raw_value"] = fps["avg"]
    if metrics["fps_slow_count"] is not None:
        fps_detail["slow_samples"] = metrics["fps_slow_count"]
        fps_detail["slow_ratio"] = _round(metrics["fps_slow_ratio"], 4)
        fps_detail["slow_ratio_raw"] = metrics["fps_slow_ratio"]
    p1_detail = (
        {"raw_value": fps["p1"]} if fps["p1"] is not None else None
    )
    thermal_detail = None
    if metrics["thermal_source"]:
        thermal_detail = {"source": metrics["thermal_source"]}
    if metrics["thermal_peak"] is not None:
        thermal_detail = dict(thermal_detail or {})
        thermal_detail["raw_value"] = metrics["thermal_peak"]
    duration = completeness.get("duration")
    return [
        _kpi("duration", "采集时长", duration, "s"),
        _kpi("sample_count", "样本数", completeness.get("sample_count"), "个"),
        _kpi("coverage", "覆盖率", completeness.get("coverage"), "ratio"),
        _kpi(
            "fps_avg", "平均 FPS", _round(fps["avg"]), "fps",
            fps_detail or None,
        ),
        _kpi(
            "fps_p1", "FPS 1% Low", _round(fps["p1"]), "fps", p1_detail
        ),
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
            "thermal_peak", "温度峰值", _round(metrics["thermal_peak"]), "°C",
            thermal_detail,
        ),
        _kpi("network_total", "网络流量", metrics["network_total"], "MB"),
        _kpi("file_io_total", "文件 IO", metrics["file_io_total"], "MB"),
    ]


# --------------------------------------------------------------- compositions


def _composition(status, items):
    return {"status": status, "items": items}


def _composition_item(key, label, value, unit=""):
    rounded = _round(value)
    if rounded is None:
        return None
    return {"key": key, "label": label, "value": rounded, "unit": unit}


def _add_composition_item(items, key, label, value, unit=""):
    item = _composition_item(key, label, value, unit)
    if item is not None:
        items.append(item)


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
    _add_composition_item(cpu_items, "app", "CPU App", cpu_app_avg, "%")
    _add_composition_item(cpu_items, "system", "CPU System", cpu_sys_avg, "%")
    if cpu_items:
        compositions["cpu"] = _composition("ok", cpu_items)

    memory_items = []
    for key, points in series["mem_detail"].items():
        average = _mean(_values(points))
        _add_composition_item(
            memory_items, key, _MEMORY_LABELS.get(key, key), average, "MB"
        )
    if not memory_items:
        total_avg = _mean(_values(series["mem_total"]))
        swap_avg = _mean(_values(series["mem_swap"]))
        _add_composition_item(
            memory_items, "total", "内存总量", total_avg, "MB"
        )
        _add_composition_item(memory_items, "swap", "Swap", swap_avg, "MB")
    if memory_items:
        compositions["memory"] = _composition("ok", memory_items)

    network_items = []
    up_total = (
        _safe_sum(_values(series["flow_up"]))
        if series["flow_up"]
        else None
    )
    down_total = (
        _safe_sum(_values(series["flow_down"]))
        if series["flow_down"]
        else None
    )
    if up_total is not None:
        _add_composition_item(
            network_items, "up", "上行", up_total / 1024.0, "MB"
        )
    if down_total is not None:
        _add_composition_item(
            network_items, "down", "下行", down_total / 1024.0, "MB"
        )
    if network_items:
        compositions["network"] = _composition("ok", network_items)

    io_items = []
    read_total = (
        _safe_sum(_values(series["io_read"]))
        if series["io_read"]
        else None
    )
    write_total = (
        _safe_sum(_values(series["io_write"]))
        if series["io_write"]
        else None
    )
    if read_total is not None:
        _add_composition_item(
            io_items, "read", "读取", read_total / 1024.0, "MB"
        )
    if write_total is not None:
        _add_composition_item(
            io_items, "write", "写入", write_total / 1024.0, "MB"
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
                {"value": THERMAL_WARNING, "label": "警告", "risk": "warning"},
                {"value": THERMAL_CRITICAL, "label": "严重", "risk": "critical"},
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
        if _capture_invalid(capture):
            status = (
                "incomplete"
                if _capture_invalid(capture)
                and _sync_status(capture) not in ("failed", "invalid", "error")
                else "invalid"
            )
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
            flag = _flag(capture.get("complete"))
            item["complete"] = flag if flag is not None else False
        evidence.append(item)
    video = result.get("video")
    if _flag(video) is not False and video not in (None, "", 0):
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
            if not _is_known_log_filename(name):
                continue
            evidence.append(
                {"kind": "log", "name": _as_text(name), "status": "available"}
            )
    return evidence


# ----------------------------------------------------------- recommendations


def _recommendations(report_type, completeness, metrics=None):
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
        missing = [
            name
            for name in (completeness.get("missing") or [])
            if name in CORE_CHANNELS
        ]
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


def _kpi_entries(kpis):
    entries = {}
    if isinstance(kpis, dict):
        for key, item in kpis.items():
            if isinstance(item, dict):
                entries[str(key)] = item
            else:
                entries[str(key)] = {"value": item}
        return entries
    if isinstance(kpis, (list, tuple)):
        for item in kpis:
            if not isinstance(item, dict):
                continue
            key = item.get("key") or item.get("name") or item.get("id")
            if key:
                entries[str(key)] = item
    return entries


def _kpi_value_map(kpis):
    values = {}
    for key, item in _kpi_entries(kpis).items():
        if item.get("status") == "not_collected":
            continue
        value = _as_float(item.get("value"))
        if value is not None:
            values[key] = value
    return values


def _slow_fps_ratio(data, values, hotspots):
    entries = _kpi_entries(data.get("kpis"))
    fps_detail = _sub_dict(entries.get("fps_avg", {}).get("detail"))
    ratio = _as_float(fps_detail.get("slow_ratio_raw"))
    if ratio is None:
        ratio = _as_float(fps_detail.get("slow_ratio"))
    if ratio is None:
        ratio = _as_float(data.get("slow_ratio"))
    if ratio is None and "slow_samples" in fps_detail:
        slow_samples = _as_float(fps_detail.get("slow_samples"))
        sample_count = values.get("sample_count")
        if (
            slow_samples is not None
            and sample_count is not None
            and sample_count > 0
        ):
            ratio = slow_samples / sample_count
    if ratio is None:
        sample_count = values.get("sample_count")
        slow_hotspots = sum(
            1
            for item in hotspots
            if _as_text(item.get("type")) == "slow_frame"
        )
        if sample_count is not None and sample_count > 0 and slow_hotspots:
            ratio = slow_hotspots / sample_count
    return _as_float(ratio)


def health_state(presentation_data) -> str:
    """Derive ``good/warning/critical/incomplete`` from presentation data.

    Rules (all based on available data only):
    - no readable data / completeness incomplete -> ``incomplete``
    - invalid capture validation -> ``critical``
    - FPS: average <20 or 1% low <15 or low-FPS ratio >=20% -> critical;
      average <30 or 1% low <24 or low-FPS ratio >=5% -> warning
    - Jank: rate >=10/min or count >=10 -> critical; any jank -> warning
    - Thermal: peak >=50°C -> critical; >=45°C -> warning
    - coverage <0.5, partial completeness or unverified/partial capture -> warning
    """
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
    validation = _sub_dict(completeness.get("capture_validation"))
    validation_status = _as_text(validation.get("status"))
    if validation_status == "invalid":
        return "critical"
    if status == "incomplete":
        return "incomplete"

    critical = False
    warning = validation_status in ("unverified", "partial") or status == "partial"

    for item in hotspots:
        # Slow FPS points are evaluated by average/P1/ratio below so a single
        # outlier sample cannot flip the whole report to critical.
        if _as_text(item.get("type")) == "slow_frame":
            continue
        risk = _as_text(item.get("risk"))
        if risk == "critical":
            critical = True
        elif risk == "warning":
            warning = True

    values = _kpi_value_map(kpis)
    entries = _kpi_entries(kpis)

    def _raw_value(key):
        entry = entries.get(key) or {}
        if entry.get("status") == "not_collected":
            return None
        detail = _sub_dict(entry.get("detail"))
        if "raw_value" in detail:
            raw = _as_float(detail.get("raw_value"))
            if raw is not None:
                return raw
        return values.get(key)

    for key in (
        "fps_avg",
        "fps_p1",
        "jank_count",
        "duration",
        "coverage",
        "thermal_peak",
        "sample_count",
        "slow_ratio",
    ):
        if key not in values:
            direct = _as_float(data.get(key))
            if direct is not None:
                values[key] = direct
    fps_avg = _raw_value("fps_avg")
    if fps_avg is not None:
        if fps_avg < FPS_CRITICAL:
            critical = True
        elif fps_avg < FPS_WARNING:
            warning = True
    fps_p1 = _raw_value("fps_p1")
    if fps_p1 is not None:
        if fps_p1 < FPS_P1_CRITICAL:
            critical = True
        elif fps_p1 < FPS_P1_WARNING:
            warning = True
    slow_ratio = _slow_fps_ratio(data, values, hotspots)
    if slow_ratio is not None:
        if slow_ratio >= SLOW_FPS_RATIO_CRITICAL:
            critical = True
        elif slow_ratio >= SLOW_FPS_RATIO_WARNING:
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
        finite_rate = _as_float(rate)
        if finite_rate is None:
            warning = True
        elif finite_rate >= JANK_RATE_CRITICAL or jank_count >= 10:
            critical = True
        elif finite_rate > JANK_RATE_WARNING:
            warning = True
    thermal_peak = _raw_value("thermal_peak")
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


_REPORT_TYPE_LABELS = {
    "performance": "普通性能",
    "memory": "内存快照",
    "unity_frame": "Unity 抓帧",
    "gpu_frame": "GPU 抓帧",
    "unified_frame": "综合抓帧",
    "incomplete": "不完整",
}

_HEALTH_LABELS = {
    "good": "良好",
    "warning": "警告",
    "critical": "严重",
    "incomplete": "不完整",
}


def report_summary_text(report_type, completeness, health="") -> str:
    """Return a concise one-line conclusion for the report detail header."""
    report_type = _as_text(report_type)
    completeness = completeness if isinstance(completeness, dict) else {}
    label = _REPORT_TYPE_LABELS.get(report_type, report_type or "报告")
    if report_type == "incomplete":
        return "{} · 无可读报告数据".format(label)
    parts = [label]
    if report_type == "performance":
        if completeness.get("status") == "incomplete":
            parts.append("数据不完整")
        else:
            coverage = _as_float(completeness.get("coverage"))
            if coverage is not None:
                parts.append("覆盖率 {}%".format(int(round(coverage * 100))))
    else:
        total = completeness.get("capture_count") or 0
        if total:
            parts.append("{} 个捕获".format(int(total)))
        validation = _sub_dict(completeness.get("capture_validation"))
        status_text = {
            "ok": "已校验",
            "unverified": "未严格校验",
            "invalid": "校验失败",
            "partial": "部分不完整",
            "not_collected": "未找到捕获",
            "not_applicable": "",
        }.get(_as_text(validation.get("status")), "")
        if status_text:
            parts.append(status_text)
    health_label = _HEALTH_LABELS.get(_as_text(health))
    if health_label:
        parts.append("健康度: {}".format(health_label))
    return " · ".join(parts)


def build_presentation(report) -> ReportPresentation:
    """Build the UI-facing presentation model for any kind of report."""
    data = _mapping(report)
    report_type = classify_report(data)
    completeness = report_completeness(data)
    if report_type == "performance":
        series = _performance_series(data)
        metrics = _performance_metrics(series)
        kpis = _performance_kpis(metrics, completeness)
        charts = _performance_charts(series)
        compositions = _performance_compositions(series)
        hotspots = _performance_hotspots(series)
        evidence = _build_evidence(data, report_type)
        recommendations = _recommendations(report_type, completeness, metrics)
    else:
        kpis = _capture_kpis(report_type, completeness)
        charts = {}
        compositions = _empty_compositions()
        hotspots = []
        evidence = _build_evidence(data, report_type)
        recommendations = _recommendations(report_type, completeness)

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
        summary=report_summary_text(report_type, completeness, health),
    )


# --------------------------------------------------------------- comparison

COMPARE_STATUS_IMPROVEMENT = "improvement"
COMPARE_STATUS_REGRESSION = "regression"
COMPARE_STATUS_UNCHANGED = "unchanged"
COMPARE_STATUS_CHANGED = "changed"
COMPARE_STATUS_NOT_AVAILABLE = "not_available"


def _compare_scene(report, fallback=""):
    if isinstance(report, dict):
        for key in ("scene", "name", "id"):
            value = report.get(key)
            if value not in (None, ""):
                return str(value)
        return str(fallback)
    for key in ("scene", "name", "id"):
        value = getattr(report, key, None)
        if value not in (None, ""):
            return str(value)
    return str(fallback)


def _compare_entries(reports):
    """Normalise report inputs into deduplicated ``[(scene, report), ...]``."""
    if reports is None or isinstance(reports, (str, bytes)):
        return []
    if isinstance(reports, dict):
        report_keys = {
            "scene",
            "presentation",
            "kpis",
            "logs",
            "result",
            "metadata",
            "hotspots",
            "report_type",
        }
        if any(key in reports for key in report_keys):
            raw_entries = [(_compare_scene(reports), reports)]
        else:
            raw_entries = [
                (str(scene), report) for scene, report in reports.items()
            ]
    else:
        try:
            items = list(reports)
        except TypeError:
            return []
        raw_entries = []
        for index, item in enumerate(items):
            if (
                isinstance(item, (tuple, list))
                and len(item) == 2
                and isinstance(item[0], str)
            ):
                raw_entries.append((str(item[0]), item[1]))
            else:
                raw_entries.append(
                    (_compare_scene(item, str(index)), item)
                )
    entries = []
    seen = set()
    for scene, report in raw_entries:
        if scene in seen:
            logger.warning("compare: duplicate scene ignored: %s", scene)
            continue
        seen.add(scene)
        entries.append((scene, report))
    return entries


def _presentation_mapping(value):
    if value is None:
        return {}
    data = _presentation_dict(value)
    return data if isinstance(data, dict) else {}


def _comparison_presentation(report):
    """Return a presentation-like dict for any supported report shape."""
    candidate = None
    if isinstance(report, dict):
        candidate = report.get("presentation")
    else:
        candidate = getattr(report, "presentation", None)
    presentation = _presentation_mapping(candidate)
    if presentation and any(
        key in presentation
        for key in ("report_type", "kpis", "completeness", "hotspots")
    ):
        return presentation

    raw = report if isinstance(report, dict) else None
    if raw is None:
        raw = _mapping(report)
    if not isinstance(raw, dict):
        raw = {}

    if "presentation" in raw and isinstance(raw.get("presentation"), dict):
        presentation = _presentation_mapping(raw.get("presentation"))
        if presentation:
            return presentation

    has_direct = any(key in raw for key in ("kpis", "hotspots", "report_type"))
    direct_kpis = {}
    for key in list(KPI_COMPARE_RULES) + list(KPI_LABELS):
        if key in raw and key not in ("kpis", "hotspots", "report_type"):
            direct_kpis[key] = raw.get(key)
    if has_direct or direct_kpis:
        kpis = raw.get("kpis")
        if kpis is None and direct_kpis:
            kpis = [
                {
                    "key": key,
                    "value": value,
                    "label": kpi_label(key),
                    "unit": kpi_unit(key),
                }
                for key, value in direct_kpis.items()
            ]
        presentation = {
            "report_type": raw.get("report_type")
            or (
                "performance"
                if direct_kpis
                or raw.get("kpis") is not None
                or raw.get("hotspots") is not None
                else ""
            ),
            "kpis": kpis if kpis is not None else [],
            "hotspots": raw.get("hotspots") if raw.get("hotspots") is not None else [],
            "completeness": raw.get("completeness")
            if isinstance(raw.get("completeness"), dict)
            else {"status": "complete"},
        }
        # Objects/dicts carrying raw logs should still be analysed when no
        # explicit kpi list was supplied.
        if kpis is None and (
            raw.get("logs") or raw.get("result") or raw.get("metadata")
        ):
            try:
                built = _presentation_dict(build_presentation(raw))
                if built:
                    return built
            except Exception:
                pass
        return presentation

    if any(key in raw for key in ("logs", "result", "metadata", "captures")):
        try:
            built = _presentation_dict(build_presentation(raw))
            if built:
                return built
        except Exception:
            pass
    return {}


def _comparison_kpi_map(presentation):
    """Extract ``key -> {value, label, unit}`` with missing values as ``None``."""
    if not isinstance(presentation, dict) or not presentation:
        return {}
    raw = presentation.get("kpis")
    entries = _kpi_entries(raw)
    result = {}
    for key, item in entries.items():
        item = item if isinstance(item, dict) else {}
        status = _as_text(item.get("status")).lower()
        value = None
        if status not in ("not_collected", "not_available"):
            value = _as_float(item.get("value"))
            if value is None and status == "" and item.get("value") is None:
                value = None
        label = _as_text(item.get("label")) or kpi_label(key)
        unit = _as_text(item.get("unit")) or kpi_unit(key)
        result[str(key)] = {"value": value, "label": label, "unit": unit}
    return result


def _ordered_metric_keys(*maps):
    seen = []
    for mapping in maps:
        for key in mapping:
            if key not in seen:
                seen.append(str(key))
    order = {key: index for index, key in enumerate(KPI_METRIC_ORDER)}
    return sorted(
        seen,
        key=lambda key: (
            0 if key in order else 1,
            order.get(key, 0),
            key,
        ),
    )


def _compare_status(delta, delta_percent, direction, threshold):
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        threshold = DEFAULT_COMPARE_THRESHOLD
    if delta is None:
        return COMPARE_STATUS_NOT_AVAILABLE
    if delta == 0:
        return COMPARE_STATUS_UNCHANGED
    if delta_percent is not None and abs(delta_percent) < abs(threshold):
        return COMPARE_STATUS_UNCHANGED
    if direction == "neutral":
        return COMPARE_STATUS_CHANGED
    if direction == "higher":
        return (
            COMPARE_STATUS_IMPROVEMENT
            if delta > 0
            else COMPARE_STATUS_REGRESSION
        )
    if direction == "lower":
        return (
            COMPARE_STATUS_IMPROVEMENT
            if delta < 0
            else COMPARE_STATUS_REGRESSION
        )
    return COMPARE_STATUS_CHANGED


def _delta_percent(delta, baseline):
    if delta is None or baseline is None:
        return None
    if abs(baseline) < 1e-12:
        return None
    return _round(delta / abs(baseline) * 100.0, 2)


def compare_kpis(reports, baseline_scene) -> list[dict]:
    """Compare numeric KPIs of every report against ``baseline_scene``.

    Returns one row per ``(current scene, metric)`` with ``baseline``,
    ``current``, ``delta``, ``delta_percent``, ``status`` and ``threshold``.
    Missing data (either side is ``None``/not collected) yields
    ``status="not_available"`` and never fabricates a zero.  A missing
    baseline scene is reported explicitly as ``not_available`` rows instead of
    silently returning an empty list.  Directions come from
    :mod:`perfcattle.report.metric_catalog`: FPS/coverage prefer higher values
    while CPU/GPU/Render time, memory, temperature, network, file IO and Jank
    prefer lower values.
    """
    entries = _compare_entries(reports)
    if not entries:
        return []
    scene_text = _as_text(baseline_scene)
    if not scene_text:
        scene_text = entries[0][0]
    baseline_entry = next(
        (entry for entry in entries if entry[0] == scene_text), None
    )
    baseline_missing = baseline_entry is None
    if baseline_missing:
        logger.warning(
            "compare_kpis: baseline scene not found: %s", scene_text
        )
        base_scene = scene_text
        base_map = {}
    else:
        base_scene, base_report = baseline_entry
        base_map = _comparison_kpi_map(
            _comparison_presentation(base_report)
        )

    rows = []
    for scene, report in entries:
        if not baseline_missing and scene == base_scene:
            continue
        current_map = _comparison_kpi_map(_comparison_presentation(report))
        for metric in _ordered_metric_keys(base_map, current_map):
            base_item = base_map.get(metric) or {}
            cur_item = current_map.get(metric) or {}
            baseline_value = base_item.get("value")
            current_value = cur_item.get("value")
            label = (
                cur_item.get("label")
                if cur_item.get("label") not in (None, "")
                else base_item.get("label") or kpi_label(metric)
            )
            unit = (
                cur_item.get("unit")
                if cur_item.get("unit") not in (None, "")
                else base_item.get("unit") or kpi_unit(metric)
            )
            direction = kpi_direction(metric)
            threshold = kpi_threshold(metric)
            baseline_zero = (
                baseline_value is not None
                and current_value is not None
                and abs(baseline_value) < 1e-12
            )
            threshold_applicable = (
                baseline_value is not None
                and current_value is not None
                and not baseline_zero
            )
            row = {
                "metric": metric,
                "key": metric,
                "label": label,
                "unit": unit,
                "scene": scene,
                "current_scene": scene,
                "baseline_scene": base_scene,
                "baseline": baseline_value,
                "baseline_value": baseline_value,
                "current": current_value,
                "value": current_value,
                "delta": None,
                "delta_percent": None,
                "status": COMPARE_STATUS_NOT_AVAILABLE,
                "threshold": threshold,
                "threshold_applicable": threshold_applicable,
                "baseline_zero": baseline_zero,
                "direction": direction,
                "baseline_available": not baseline_missing,
            }
            if baseline_value is None or current_value is None:
                rows.append(row)
                continue
            delta = _round(current_value - baseline_value, 4)
            delta_percent = _delta_percent(delta, baseline_value)
            row["delta"] = delta
            row["delta_percent"] = delta_percent
            row["status"] = _compare_status(
                delta, delta_percent, direction, threshold
            )
            rows.append(row)
    return rows


_RISK_RANK = {"critical": 2, "warning": 1, "info": 0, "good": 0, "ok": 0}
_HOTSPOT_TYPE_LABELS = {
    "slow_frame": "低帧率帧",
    "jank": "Jank",
    "thermal": "温度",
    "memory_growth": "内存增长",
    "memory": "内存",
    "gpu": "GPU",
    "unity": "Unity",
    "frame": "帧",
    "event": "事件",
    "capture": "捕获",
    "anomaly": "异常",
}


def _hotspot_available(presentation):
    if not isinstance(presentation, dict) or not presentation:
        return False
    report_type = _as_text(presentation.get("report_type"))
    if not report_type or report_type == "incomplete":
        return False
    completeness = _sub_dict(presentation.get("completeness"))
    if _as_text(completeness.get("status")) == "incomplete":
        return False
    return True


_CAPTURE_REPORT_TYPES = (
    "gpu_frame",
    "unity_frame",
    "unified_frame",
    "memory",
)
_STANDARD_HOTSPOT_CHANNELS = {
    "slow_frame": "fps",
    "jank": "jank",
    "thermal": "thermal",
}


def _hotspot_key_available(presentation, kind):
    """Whether ``kind``'s source channel was actually collected.

    Performance reports need either a readable chart (``status == "ok"``) or
    the corresponding completeness channel; capture-type reports never carry
    fps/jank/thermal sample channels.  Missing channels must yield
    ``not_available`` instead of being counted as zero hotspots (which would
    look like an improvement when the baseline had hotspots).
    """
    if not _hotspot_available(presentation):
        return False
    kind = _as_text(kind)
    channel = _STANDARD_HOTSPOT_CHANNELS.get(kind)
    if channel is None:
        return True
    report_type = _as_text(presentation.get("report_type"))
    if report_type in _CAPTURE_REPORT_TYPES:
        return False
    if report_type != "performance":
        return False
    completeness = _sub_dict(presentation.get("completeness"))
    channels = completeness.get("channels")
    charts = _sub_dict(presentation.get("charts"))
    has_channel_metadata = isinstance(channels, dict) and (
        "channels" in completeness
    )
    if has_channel_metadata or charts:
        if isinstance(channels, dict) and bool(channels.get(channel)):
            return True
        chart = charts.get(channel)
        return (
            isinstance(chart, dict)
            and _as_text(chart.get("status")) == "ok"
        )
    # Synthetic presentations without chart/channel metadata treat an explicit
    # hotspot list as authoritative (empty list == known zero hotspots).
    return "hotspots" in presentation


def _hotspot_key(kind, label, source=""):
    if kind == "thermal":
        return "thermal:{}".format(label or source or "sensor")
    return kind


def _new_hotspot_group(kind, label, unit="", threshold=None):
    return {
        "type": kind,
        "label": label or kind,
        "count": 0,
        "values": [],
        "total": 0.0,
        "instances": [],
        "risk_rank": 0,
        "risk": "",
        "unit": unit or "",
        "threshold": threshold,
    }


def _hotspot_group_add(
    groups,
    key,
    kind,
    label,
    value=None,
    risk="warning",
    unit="",
    threshold=None,
    time=None,
    source="",
):
    group = groups.get(key)
    if group is None:
        group = _new_hotspot_group(kind, label, unit, threshold)
        groups[key] = group
    group["count"] += 1
    risk_text = _as_text(risk).lower() or "warning"
    rank = _RISK_RANK.get(risk_text, 1)
    if rank > group["risk_rank"] or not group["risk"]:
        group["risk_rank"] = max(group["risk_rank"], rank)
        group["risk"] = risk_text
    if value is not None:
        group["values"].append(value)
        group["total"] += value
    if group["threshold"] is None and threshold is not None:
        group["threshold"] = threshold
    if not group["unit"] and unit:
        group["unit"] = unit
    instance = {
        "type": kind,
        "label": label or kind,
        "value": value,
        "risk": risk_text,
        "unit": unit or "",
        "source": source or kind,
    }
    if time is not None:
        instance["time"] = time
    if value is not None or time is not None:
        group["instances"].append(instance)


def _hotspot_time_key(value):
    number = _as_float(value)
    if number is not None:
        return (0, number)
    if value is None:
        return (2, 0.0)
    return (1, 0.0)


def _finalize_hotspot_groups(groups):
    for group in groups.values():
        direction = hotspot_direction(group["type"])
        values = group["values"]
        group["worst"] = (
            (min(values) if direction == "higher" else max(values))
            if values
            else None
        )

        def sort_key(instance):
            value = instance.get("value")
            time_value = instance.get("time")
            if value is None:
                return (1, 0.0, _hotspot_time_key(time_value))
            ordered = value if direction == "higher" else -value
            return (0, ordered, _hotspot_time_key(time_value))

        instances = sorted(group["instances"], key=sort_key)
        group["instances"] = instances[:10]
        worst_time = instances[0].get("time") if instances else None
        group["time"] = worst_time
        group["worst_time"] = worst_time
    return groups


def _hotspot_groups_from_items(presentation):
    groups = {}
    for item in _sub_list(presentation.get("hotspots")):
        if not isinstance(item, dict):
            continue
        kind = _as_text(item.get("type")) or "hotspot"
        label = _as_text(item.get("label"))
        source = _as_text(item.get("source"))
        key = _hotspot_key(kind, label, source)
        _hotspot_group_add(
            groups,
            key,
            kind,
            label or _HOTSPOT_TYPE_LABELS.get(kind, kind),
            value=_as_float(item.get("value")),
            risk=_as_text(item.get("risk")).lower() or "warning",
            unit=_as_text(item.get("unit")),
            threshold=_as_float(item.get("threshold")),
            time=item.get("time"),
            source=source,
        )
    return _finalize_hotspot_groups(groups)


def _chart_points(chart):
    if not isinstance(chart, dict):
        return []
    series = chart.get("series")
    if not isinstance(series, list):
        return []
    result = []
    for entry in series:
        if not isinstance(entry, dict):
            continue
        name = _as_text(entry.get("name"))
        for x, y in _point_pairs(entry.get("points")):
            result.append((name, x, y))
    return result


def _hotspot_groups_from_charts(presentation):
    """Derive full, untruncated hotspot groups from chart series.

    Presentation ``hotspots`` are capped to 10 entries per type for display;
    comparing those saturated counts hides regressions such as 10 -> 30 slow
    frames.  Chart series keep every sample, so the comparison layer counts
    and locates hotspots from them.  Returns ``None`` when no chart series are
    available so callers can fall back to the supplied hotspot list.
    """
    charts = presentation.get("charts")
    if not isinstance(charts, dict) or not charts:
        return None
    groups = {}
    used_chart = False
    rebuilt_kinds = set()

    fps_chart = charts.get("fps")
    if isinstance(fps_chart, dict) and fps_chart.get("status") == "ok":
        points = _chart_points(fps_chart)
        used_chart = True
        rebuilt_kinds.add("slow_frame")
        for _name, x, y in points:
            if y < FPS_WARNING:
                risk = "critical" if y < FPS_CRITICAL else "warning"
                _hotspot_group_add(
                    groups,
                    "slow_frame",
                    "slow_frame",
                    _HOTSPOT_TYPE_LABELS["slow_frame"],
                    value=y,
                    risk=risk,
                    unit="fps",
                    threshold=FPS_WARNING,
                    time=x,
                    source="fps",
                )

    jank_chart = charts.get("jank")
    if isinstance(jank_chart, dict) and jank_chart.get("status") == "ok":
        points = _chart_points(jank_chart)
        used_chart = True
        rebuilt_kinds.add("jank")
        for _name, x, y in points:
            if y > 0:
                _hotspot_group_add(
                    groups,
                    "jank",
                    "jank",
                    _HOTSPOT_TYPE_LABELS["jank"],
                    value=y,
                    risk="warning",
                    unit="次",
                    time=x,
                    source="jank",
                )

    thermal_chart = charts.get("thermal")
    if isinstance(thermal_chart, dict) and thermal_chart.get("status") == "ok":
        points = _chart_points(thermal_chart)
        used_chart = True
        rebuilt_kinds.add("thermal")
        for name, x, y in points:
            if y >= THERMAL_WARNING:
                label = name or "sensor"
                risk = "critical" if y >= THERMAL_CRITICAL else "warning"
                _hotspot_group_add(
                    groups,
                    _hotspot_key("thermal", label),
                    "thermal",
                    label,
                    value=y,
                    risk=risk,
                    unit="°C",
                    threshold=THERMAL_WARNING,
                    time=x,
                    source="thermal",
                )

    # Preserve supplied hotspot types whose chart was not rebuilt (including
    # standard kinds when only some charts are available).
    for item in _sub_list(presentation.get("hotspots")):
        if not isinstance(item, dict):
            continue
        kind = _as_text(item.get("type")) or "hotspot"
        if kind in rebuilt_kinds:
            continue
        label = _as_text(item.get("label"))
        source = _as_text(item.get("source"))
        _hotspot_group_add(
            groups,
            _hotspot_key(kind, label, source),
            kind,
            label or _HOTSPOT_TYPE_LABELS.get(kind, kind),
            value=_as_float(item.get("value")),
            risk=_as_text(item.get("risk")).lower() or "warning",
            unit=_as_text(item.get("unit")),
            threshold=_as_float(item.get("threshold")),
            time=item.get("time"),
            source=source,
        )
    if not used_chart and not groups:
        return None
    return _finalize_hotspot_groups(groups)


def _hotspot_groups(presentation):
    chart_groups = _hotspot_groups_from_charts(presentation)
    if chart_groups is not None:
        return chart_groups
    return _hotspot_groups_from_items(presentation)


def _hotspot_instances(group):
    if not group:
        return []
    return list(group.get("instances") or [])


def _build_standard_channel_row(
    scene,
    base_scene,
    standard_kind,
    base_available,
    current_available,
):
    row = _build_hotspot_row(
        scene,
        base_scene,
        None,
        None,
        base_available,
        current_available,
    )
    row["type"] = standard_kind
    row["kind"] = standard_kind
    row["key"] = standard_kind
    row["label"] = _HOTSPOT_TYPE_LABELS.get(standard_kind, standard_kind)
    row["score"] = None
    row["risk"] = ""
    return row


def _standard_kind_in_keys(kind, keys):
    if kind == "thermal":
        return any(
            key == "thermal" or str(key).startswith("thermal:")
            for key in keys
        )
    return kind in keys


def _build_hotspot_row(
    scene,
    base_scene,
    base_group,
    cur_group,
    base_available,
    current_available,
):
    kind = (cur_group or base_group or {}).get("type") or "hotspot"
    key = _hotspot_key(
        kind,
        (cur_group or base_group or {}).get("label", ""),
    )
    if kind == "report":
        key = "report"
    label = (
        (cur_group or {}).get("label")
        or (base_group or {}).get("label")
        or _HOTSPOT_TYPE_LABELS.get(kind, kind)
    )
    unit = (
        (cur_group or {}).get("unit")
        or (base_group or {}).get("unit")
        or ""
    )
    threshold = DEFAULT_COMPARE_THRESHOLD
    risk = ((cur_group or {}).get("risk") or "") if current_available else ""
    baseline_count = (
        base_group["count"] if base_group else 0
    ) if base_available else None
    current_count = (
        cur_group["count"] if cur_group else 0
    ) if current_available else None
    baseline_value = (
        base_group["worst"] if base_group else None
    ) if base_available else None
    current_value = (
        cur_group["worst"] if cur_group else None
    ) if current_available else None
    row = {
        "scene": scene,
        "current_scene": scene,
        "baseline_scene": base_scene,
        "type": kind,
        "kind": kind,
        "key": key,
        "label": label,
        "unit": unit,
        "baseline_count": baseline_count,
        "count": current_count,
        "baseline_value": baseline_value,
        "value": current_value,
        "baseline_total": (
            base_group["total"] if base_group else 0.0
        ) if base_available else None,
        "total": (
            cur_group["total"] if cur_group else 0.0
        ) if current_available else None,
        "delta": None,
        "delta_percent": None,
        "count_delta": None,
        "status": COMPARE_STATUS_NOT_AVAILABLE,
        "threshold": threshold,
        "risk": risk,
        "score": None,
        "value_threshold": (
            (cur_group or {}).get("threshold")
            or (base_group or {}).get("threshold")
        ),
        "instances": _hotspot_instances(cur_group)
        if current_available
        else [],
        "baseline_instances": _hotspot_instances(base_group)
        if base_available
        else [],
        "time": (cur_group or {}).get("time")
        if current_available
        else None,
        "worst_time": (cur_group or {}).get("worst_time")
        if current_available
        else None,
        "baseline_time": (base_group or {}).get("time")
        if base_available
        else None,
        "baseline_available": base_available,
        "current_available": current_available,
        "unavailable_side": (
            "both"
            if not base_available and not current_available
            else (
                "baseline"
                if not base_available
                else ("current" if not current_available else "")
            )
        ),
    }
    return row


def compare_hotspots(reports, baseline_scene, top_n=None) -> list[dict]:
    """Compare full hotspot groups against ``baseline_scene``.

    Counts and worst values are derived from complete chart series when
    available (presentation ``hotspots`` are only a truncated display view);
    display-instance details keep time/label/risk so regressions stay
    locatable.  Hotspot values follow each kind's severity direction
    (slow-frame FPS is better when higher, Jank/thermal/memory are better when
    lower).  A missing or unreadable side produces explicit
    ``status="not_available"`` rows (report-level when no hotspot keys exist),
    never a silent empty result.  Rows are sorted with regressions first
    (largest score first); ``top_n`` slices the result when provided.
    """
    entries = _compare_entries(reports)
    if not entries:
        return []
    scene_text = _as_text(baseline_scene)
    if not scene_text:
        scene_text = entries[0][0]
    baseline_entry = next(
        (entry for entry in entries if entry[0] == scene_text), None
    )
    baseline_missing = baseline_entry is None
    if baseline_missing:
        logger.warning(
            "compare_hotspots: baseline scene not found: %s", scene_text
        )
        base_scene = scene_text
        base_available = False
        base_presentation = {}
        base_groups = {}
    else:
        base_scene, base_report = baseline_entry
        base_presentation = _comparison_presentation(base_report)
        base_available = _hotspot_available(base_presentation)
        base_groups = (
            _hotspot_groups(base_presentation) if base_available else {}
        )

    rows = []
    for scene, report in entries:
        if not baseline_missing and scene == base_scene:
            continue
        current_presentation = _comparison_presentation(report)
        current_available = _hotspot_available(current_presentation)
        current_groups = (
            _hotspot_groups(current_presentation)
            if current_available
            else {}
        )
        keys = list(base_groups)
        for key in current_groups:
            if key not in keys:
                keys.append(key)
        if not keys and (not base_available or not current_available):
            row = _build_hotspot_row(
                scene,
                base_scene,
                None,
                None,
                base_available,
                current_available,
            )
            row["type"] = "report"
            row["kind"] = "report"
            row["key"] = "report"
            row["label"] = "report"
            row["baseline_count"] = None
            row["count"] = None
            row["baseline_value"] = None
            row["value"] = None
            row["baseline_total"] = None
            row["total"] = None
            row["instances"] = []
            row["baseline_instances"] = []
            rows.append(row)
            continue
        channel_rows = []
        for standard_kind in ("slow_frame", "jank", "thermal"):
            base_kind_available = (
                base_available
                and _hotspot_key_available(base_presentation, standard_kind)
            )
            current_kind_available = (
                current_available
                and _hotspot_key_available(
                    current_presentation, standard_kind
                )
            )
            if base_kind_available == current_kind_available:
                continue
            if _standard_kind_in_keys(standard_kind, keys):
                continue
            channel_rows.append(
                _build_standard_channel_row(
                    scene,
                    base_scene,
                    standard_kind,
                    base_kind_available,
                    current_kind_available,
                )
            )
        if not keys:
            if channel_rows:
                rows.extend(channel_rows)
            continue
        rows.extend(channel_rows)

        for key in keys:
            base_group = base_groups.get(key)
            cur_group = current_groups.get(key)
            kind = (
                (cur_group or base_group or {}).get("type")
                or ("thermal" if str(key).startswith("thermal:") else key)
            )
            base_key_available = base_available and _hotspot_key_available(
                base_presentation, kind
            )
            current_key_available = (
                current_available
                and _hotspot_key_available(current_presentation, kind)
            )
            row = _build_hotspot_row(
                scene,
                base_scene,
                base_group,
                cur_group,
                base_key_available,
                current_key_available,
            )
            row["key"] = key
            if not base_key_available or not current_key_available:
                row["status"] = COMPARE_STATUS_NOT_AVAILABLE
                row["score"] = None
                row["risk"] = ""
                rows.append(row)
                continue
            base_count = row["baseline_count"]
            cur_count = row["count"]
            count_delta = cur_count - base_count
            row["count_delta"] = count_delta
            base_value = row["baseline_value"]
            cur_value = row["value"]
            delta = None
            delta_percent = None
            if base_value is not None and cur_value is not None:
                delta = _round(cur_value - base_value, 4)
                delta_percent = _delta_percent(delta, base_value)
                row["delta"] = delta
                row["delta_percent"] = delta_percent

            direction = hotspot_direction(row["type"])
            value_status = COMPARE_STATUS_UNCHANGED
            if delta is not None:
                value_status = _compare_status(
                    delta, delta_percent, direction, row["threshold"]
                )
            risk_delta = (
                (cur_group.get("risk_rank", 0) if cur_group else 0)
                - (base_group.get("risk_rank", 0) if base_group else 0)
            )
            has_regression = (
                count_delta > 0
                or value_status == COMPARE_STATUS_REGRESSION
                or risk_delta > 0
            )
            has_improvement = (
                count_delta < 0
                or value_status == COMPARE_STATUS_IMPROVEMENT
                or risk_delta < 0
            )
            if has_regression:
                status = COMPARE_STATUS_REGRESSION
            elif has_improvement:
                status = COMPARE_STATUS_IMPROVEMENT
            else:
                status = COMPARE_STATUS_UNCHANGED
            row["status"] = status
            if status == COMPARE_STATUS_REGRESSION:
                count_part = (
                    count_delta * 100.0 if count_delta > 0 else 0.0
                )
                value_part = (
                    abs(delta_percent)
                    if delta_percent is not None
                    else (abs(delta) if delta else 0.0)
                )
                score = count_part + value_part
                if risk_delta > 0:
                    score += 25.0 * risk_delta
                if score <= 0:
                    score = 1.0
                row["score"] = _round(score, 2)
            rows.append(row)

    status_order = {
        COMPARE_STATUS_REGRESSION: 0,
        COMPARE_STATUS_IMPROVEMENT: 1,
        COMPARE_STATUS_CHANGED: 1,
        COMPARE_STATUS_UNCHANGED: 2,
        COMPARE_STATUS_NOT_AVAILABLE: 3,
    }
    rows.sort(
        key=lambda item: (
            status_order.get(item.get("status"), 9),
            -float(item.get("score") or 0.0),
            item.get("scene", ""),
            item.get("type", ""),
            item.get("label", ""),
        )
    )
    if top_n is not None:
        try:
            limit = int(top_n)
        except (TypeError, ValueError):
            limit = None
        if limit is not None:
            if limit <= 0:
                return []
            rows = rows[:limit]
    return rows
