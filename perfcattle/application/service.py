"""In-process facade over the APM monitoring, Unity capture and report logic.

This module intentionally has no Flask (or ``perfcattle.view``) imports so the
desktop UI can drive the same application flows without starting a web server.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict

from logzero import logger

from perfcattle.application.events import EventBus
from perfcattle.application.models import (
    DEFAULT_METRICS,
    CaptureOptions,
    DeviceInfo,
    ReportData,
    ReportInfo,
    SessionInfo,
    TargetInfo,
)
from perfcattle.application.samplers import (
    android_process,
    parse_process,
    sample_battery,
    sample_cpu,
    sample_cpu_core,
    sample_disk,
    sample_energy,
    sample_file_io,
    sample_fps,
    sample_gpu,
    sample_gpu_stats,
    sample_memory,
    sample_memory_detail,
    sample_network,
    sample_thermal,
    target_collector_kwargs,
)
from perfcattle.collector.base import Target
from perfcattle.collector.battery import Battery
from perfcattle.collector.cpu import CPU
from perfcattle.collector.disk import Disk
from perfcattle.collector.energy import Energy
from perfcattle.collector.file_io import FileIO
from perfcattle.collector.fps import FPS
from perfcattle.collector.gpu import GPU
from perfcattle.collector.gpu_stats import clear_gpu_stats, create_gpu_stats
from perfcattle.collector.ios_perf import IOSPerformance
from perfcattle.collector.memory import Memory
from perfcattle.collector.network import Network
from perfcattle.collector.thermal import ThermalSensor
from perfcattle.core.platform import Platform
from perfcattle.core.selection_cache import ApmSelectionCache
from perfcattle.gpu.schema import (
    capture_thumbnail_info,
    load_capture_json,
    summarize_capture,
    validate_capture_files,
)
from perfcattle.gpu.store import (
    MANIFEST_FILENAME,
    archive_gpu_capture,
    list_gpu_report_captures,
    merge_gpu_captures,
    resolve_thumbnail_path,
)
from perfcattle.device.manager import Devices
from perfcattle.report.captures import (
    SUFFIXES,
    capture_data,
    capture_folder,
    capture_path,
    list_captures,
)
from perfcattle.report.manager import ReportStore
from perfcattle.report.presentation import (
    build_presentation,
    card_kpi_metrics,
    classify_report,
    report_completeness,
)
from perfcattle.report.unified_frames import (
    archive_unified_frame,
    list_unified_captures as list_unified_capture_rows,
    list_unified_report_captures,
    load_unified_frame,
    write_failure_diagnostics,
)
from perfcattle.service.unity_capture import unity_capture
from perfcattle.tools.recording import Scrcpy
from perfcattle.unity.unified_capture import (
    NORMAL_SYNC_REASON,
    NormalUnifiedCapture,
    StrictUnifiedCapture,
    UnifiedCaptureError,
    UNIFIED_FRAME_FORMAT,
)
from perfcattle.unity.profiles import (
    default_areas as unity_default_areas,
)
from perfcattle.unity.profiles import (
    supported_areas as unity_supported_areas,
)
from perfcattle.unity.profiles import (
    supported_versions as unity_supported_versions,
)

_ANDROID_ONLY_METRICS = {
    "memory_detail",
    "cpu_core",
    "gpu_stats",
    "file_io",
    "thermal",
}
_IOS_ONLY_METRICS = {"energy"}

#: Per-metric sampling cadence relative to ``CaptureOptions.interval``.
#: Mirrors the original web UI timers so slow/expensive collectors are not
#: polled every second.
_METRIC_INTERVAL_MULTIPLIERS = {
    "memory_detail": 3.0,
    "gpu_stats": 2.0,
    "disk": 3.0,
    "energy": 2.0,
}
_GPU_UNAVAILABLE_MULTIPLIER = 5.0
_SAMPLE_ERROR_REPEAT_SECONDS = 300.0

_STOP_JOIN_MIN_SECONDS = 2.0
_STATE_IDLE = "IDLE"
_STATE_RUNNING = "RUNNING"
_STATE_STOPPING = "STOPPING"


def _stop_join_timeout(options):
    # Allow an in-flight adb sampler call (thermal/storaged/netstats) to finish
    # before finalizing the report; stopping still wakes the scheduler at once
    # because no new samples are dispatched after stop_event is set.
    return max(6.0, float(options.interval) * 3.0 + 4.0)


def _normalize_enabled_metrics(metrics):
    if metrics is None:
        return set(DEFAULT_METRICS)
    if isinstance(metrics, dict):
        return {name for name, enabled in metrics.items() if enabled}
    return set(metrics)


def _metric_enabled(enabled, name):
    return name in enabled


def _mark_gpu_capture_unverified(capture, reason):
    """Downgrade a capture whose replay/validation failed to incomplete."""
    try:
        capture.complete = False
        if not getattr(capture, "error", ""):
            capture.error = reason
        warnings = list(getattr(capture, "warnings", None) or [])
        warnings.append(reason)
        capture.warnings = warnings
        summary = getattr(capture, "summary", None)
        if isinstance(summary, dict) and summary:
            updated = dict(summary)
            updated["complete"] = False
            updated["warning_count"] = len(warnings)
            capture.summary = updated
    except Exception:
        pass


def _mark_gpu_capture_replay_failed(capture, reason):
    """Record a replay-only export failure without invalidating the capture.

    The capture binary and sidecar are structurally complete; only the
    optional ``gpu_replay`` export failed. Keep ``complete=True`` so the
    captured data remains openable, and persist an explicit verification
    marker/warning instead of masking it as an invalid binary/sidecar pair.
    """
    try:
        warnings = list(getattr(capture, "warnings", None) or [])
        if reason not in warnings:
            warnings.append(reason)
        capture.warnings = warnings
        capture.replay_error = reason
        capture.verification = "replay_failed"
        summary = getattr(capture, "summary", None)
        if isinstance(summary, dict) and summary:
            updated = dict(summary)
            updated["warning_count"] = len(warnings)
            updated["verification"] = "replay_failed"
            updated["replay_error"] = reason
            capture.summary = updated
    except Exception:
        pass


class _StopOperation:
    """Outcome slot for one stop owner; waiters observe only this object.

    Waiters never inspect or mutate the current session state, so a stale
    waiter cannot take ownership of a session started after this stop ends.
    """

    def __init__(self, stop_id, session_seq):
        self.stop_id = stop_id
        self.session_seq = session_seq
        self.done = False
        self.report = None
        self.error = None


# ----------------------------------------------------------- shared helpers.


def clear_collector_sessions():
    """Drop cached collector sessions before starting/stopping a capture."""
    for collector in (
        CPU, Memory, Network, FPS, Battery, GPU, Disk, FileIO, ThermalSensor
    ):
        clear = getattr(collector, "clear", None)
        if callable(clear):
            clear()
    clear_gpu_stats()


def report_metadata_from_result(result):
    result = result if isinstance(result, dict) else {}
    metadata = {
        "app": result.get("app"),
        "platform": result.get("platform"),
        "devices": result.get("devices"),
        "ctime": result.get("ctime"),
    }
    if result.get("platform") == Platform.iOS:
        metadata.update(
            process=result.get("process", ""),
            process_start=result.get("process_start", ""),
            network_process=result.get("network_process", ""),
            network_process_start=result.get("network_process_start", ""),
        )
    return metadata


def report_metadata(store, scene):
    return report_metadata_from_result(store.read_result(scene))


def build_log_data_handlers(store, platform, scene):
    return {
        "cpu": lambda: store.getCpuLog(platform, scene),
        "mem": lambda: store.getMemLog(platform, scene),
        "mem_detail": lambda: store.getMemDetailLog(platform, scene),
        "thermal": lambda: store.getThermalLog(platform, scene),
        "battery": lambda: store.getBatteryLog(platform, scene),
        "flow": lambda: store.getFlowLog(platform, scene),
        "file_io": lambda: store.getFileIOLog(platform, scene),
        "fps": lambda: store.getFpsLog(platform, scene),
        "gpu": lambda: store.getGpuLog(platform, scene),
        "gpu_stats": lambda: store.getGpuStatsLog(platform, scene),
        "unity_stats": lambda: store.getUnityStatsLog(platform, scene),
        "unity_correlation": lambda: store.getUnityCorrelationLog(platform, scene),
        "disk": lambda: store.getDiskLog(platform, scene),
        "cpu_core": lambda: store.getCpuCoreLog(platform, scene),
    }


def build_log_compare_handlers(store, platform, scene1, scene2):
    return {
        Target.CPU: lambda: store.getCpuLogCompare(platform, scene1, scene2),
        Target.Memory: lambda: store.getMemLogCompare(platform, scene1, scene2),
        "mem_detail": lambda: store.getMemDetailLogCompare(platform, scene1, scene2),
        "thermal": lambda: store.getThermalLogCompare(platform, scene1, scene2),
        Target.Battery: lambda: store.getBatteryLogCompare(platform, scene1, scene2),
        Target.FPS: lambda: store.getFpsLogCompare(platform, scene1, scene2),
        Target.GPU: lambda: store.getGpuLogCompare(platform, scene1, scene2),
        "cpu_core": lambda: store.getCpuCoreLogCompare(platform, scene1, scene2),
        "net_send": lambda: store.getFlowSendLogCompare(platform, scene1, scene2),
        "net_recv": lambda: store.getFlowRecvLogCompare(platform, scene1, scene2),
        "unity_stats": lambda: store.getUnityStatsLogCompare(platform, scene1, scene2),
        Target.FileIO: lambda: store.getFileIOLogCompare(platform, scene1, scene2),
    }


def _store_call(store, method_name, platform, scene, default):
    """Call a store chart getter, surfacing failures like the legacy routes.

    The Flask export routes let store errors abort the export and report
    ``status: 0``; swallowing them here would silently emit reports with blank
    cards. Only a missing method or an unexpected return shape falls back to
    ``default``.
    """
    getter = getattr(store, method_name, None)
    if not callable(getter):
        return default
    value = getter(platform, scene)
    return value if isinstance(value, type(default)) else default


def _series_xy(points):
    """Normalise a chart series to finite ``[(x, y), ...]`` float pairs."""
    result = []
    if not isinstance(points, (list, tuple)):
        return result
    for index, point in enumerate(points):
        if isinstance(point, dict):
            x, y = point.get("x"), point.get("y")
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            x, y = point[0], point[1]
        else:
            x, y = index, point
        if isinstance(y, bool) or not isinstance(y, (int, float)):
            continue
        if not math.isfinite(float(y)):
            continue
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            x = float(index)
        result.append((float(x), y))
    return result


def _series_values(points):
    return [y for _x, y in _series_xy(points)]


def _format_summary_rate(value):
    value = round(float(value), 2)
    if value == int(value):
        return str(int(value))
    return "{:.2f}".format(value).rstrip("0").rstrip(".")


def _summary_average_text(values, suffix):
    if not values:
        return 0
    average = sum(values) / float(len(values))
    return "{}{}".format(round(average, 2), suffix)


def _summary_peak_text(values, suffix):
    if not values:
        return 0
    return "{}{}".format(round(float(max(values)), 2), suffix)


def _summary_last_text(values, suffix):
    if not values:
        return 0
    return "{}{}".format(_format_summary_rate(values[-1]), suffix)


def _summary_fps_text(values):
    if not values:
        return 0
    return "{}FPS".format(int(sum(values) / float(len(values))))


def _summary_frame_stability(values):
    if not values:
        return 0
    average = sum(values) / float(len(values))
    if average <= 0:
        return 0
    variance = sum(
        (value - average) ** 2 for value in values
    ) / float(len(values))
    score = max(0.0, 100.0 - (math.sqrt(variance) / average * 100.0))
    return _format_summary_rate(score)


def _summary_jank_text(points):
    xy = _series_xy(points)
    if not xy:
        return 0
    values = [y for _x, y in xy]
    duration = xy[-1][0] - xy[0][0]
    if duration <= 0:
        duration = float(len(xy))
    if duration <= 0:
        return "0/min"
    rate = sum(values) * 60.0 / duration
    return "{}/min".format(_format_summary_rate(rate))


def _summary_total_mb_text(values):
    if not values:
        return 0
    return "{}MB".format(round(float(sum(values)) / 1024.0, 2))


def _summary_gpu_value(points):
    values = _series_values(points)
    if not values:
        return 0
    return round(sum(values) / float(len(values)), 2)


def _summary_int_average(values):
    if not values:
        return 0
    return int(sum(values) / float(len(values)))


def _summary_int_last(values):
    if not values:
        return 0
    return int(values[-1])


def _summary_thermal_average(thermal_charts, group):
    if not isinstance(thermal_charts, dict):
        return 0
    thermal = thermal_charts.get("thermal", thermal_charts)
    if not isinstance(thermal, dict):
        return 0
    values = _series_values(thermal.get(group))
    if not values:
        return 0
    return "{}°C".format(
        _format_summary_rate(sum(values) / float(len(values)))
    )


def _apply_summary_overrides(summary, overrides):
    """Apply explicit overrides while keeping computed values for blanks."""
    if not isinstance(overrides, dict):
        return summary
    for key, value in overrides.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            computed = summary.get(key)
            if computed not in (None, ""):
                continue
        summary[key] = value
    return summary


def build_html_summary(store, platform, scene, overrides=None, metadata=None):
    """Build the HTML report summary dict without Flask or request state.

    Shared by the legacy Flask export routes and the desktop report page so
    both produce identical chart/summary payloads. ``overrides`` supplies the
    display values that the web page used to post from the browser (CPU/memory
    averages, etc.) while chart series are always read from the report store.
    When an override is missing or blank the scalar value is derived from the
    already-fetched chart series so desktop exports never render empty cards.
    """
    if not platform:
        try:
            result = store.read_result(scene)
        except Exception:
            result = {}
        if isinstance(result, dict):
            platform = result.get("platform")
    platform = platform or Platform.Android
    if metadata is None:
        try:
            metadata = report_metadata(store, scene)
        except Exception:
            metadata = {}
    metadata = dict(metadata or {})
    try:
        time_range = store.scene_time_range(scene)
    except Exception:
        time_range = {"min": 0.0, "max": 0.0}
    if not isinstance(time_range, dict):
        time_range = {"min": 0.0, "max": 0.0}

    if platform == Platform.iOS:
        fps_log = _store_call(
            store, "getFpsLog", platform, scene, {"fps": [], "jank": []}
        )
        cpu_charts = _store_call(
            store, "getCpuLog", platform, scene,
            {"cpuAppData": [], "cpuSysData": []},
        )
        mem_charts = _store_call(
            store, "getMemLog", platform, scene,
            {"memTotalData": []},
        )
        net_charts = _store_call(
            store, "getFlowLog", platform, scene,
            {"upFlow": [], "downFlow": []},
        )
        battery_charts = _store_call(
            store, "getBatteryLog", platform, scene,
            {
                "batteryTem": [], "batteryCurrent": [],
                "batteryVoltage": [], "batteryPower": [],
            },
        )
        gpu_charts = _store_call(
            store, "getGpuLog", platform, scene, {"gpu": []}
        )
        fps_points = fps_log.get("fps") if isinstance(fps_log, dict) else []
        fps_values = _series_values(fps_points)
        mem_values = _series_values(mem_charts.get("memTotalData"))
        battery_tem = _series_values(battery_charts.get("batteryTem"))
        summary = {
            **metadata,
            "cpu_app": _summary_average_text(
                _series_values(cpu_charts.get("cpuAppData")), "%"
            ),
            "cpu_sys": _summary_average_text(
                _series_values(cpu_charts.get("cpuSysData")), "%"
            ),
            "mem_total": _summary_average_text(mem_values, "MB"),
            "mem_peak": _summary_peak_text(mem_values, "MB"),
            "gpu": _summary_gpu_value(gpu_charts.get("gpu")),
            "fps": _summary_fps_text(fps_values),
            "frame_stability": _summary_frame_stability(fps_values),
            "tem": _summary_int_last(battery_tem),
            "current": _summary_int_average(
                _series_values(battery_charts.get("batteryCurrent"))
            ),
            "voltage": _summary_int_average(
                _series_values(battery_charts.get("batteryVoltage"))
            ),
            "power": _summary_int_average(
                _series_values(battery_charts.get("batteryPower"))
            ),
            "net_send": _summary_total_mb_text(
                _series_values(net_charts.get("upFlow"))
            ),
            "net_recv": _summary_total_mb_text(
                _series_values(net_charts.get("downFlow"))
            ),
            "cpu_charts": cpu_charts,
            "mem_charts": mem_charts,
            "net_charts": net_charts,
            "battery_charts": battery_charts,
            "fps_charts": fps_log,
            "gpu_charts": gpu_charts,
            "time_range": time_range,
        }
        return _apply_summary_overrides(summary, overrides)

    fps_log = _store_call(
        store, "getFpsLog", platform, scene, {"fps": [], "jank": []}
    )
    fps = fps_log.get("fps") if isinstance(fps_log.get("fps"), list) else []
    jank = fps_log.get("jank") if isinstance(fps_log.get("jank"), list) else []
    gpu_stats = _store_call(
        store, "getGpuStatsLog", platform, scene, {"avg": {}, "charts": {}}
    )
    unity_stats = _store_call(
        store, "getUnityStatsLog", platform, scene, {"avg": {}, "charts": {}}
    )
    unity_correlation = _store_call(
        store, "getUnityCorrelationLog", platform, scene, {"charts": {}}
    )
    cpu_charts = _store_call(
        store, "getCpuLog", platform, scene,
        {"cpuAppData": [], "cpuSysData": []},
    )
    mem_charts = _store_call(
        store, "getMemLog", platform, scene,
        {"memTotalData": [], "memSwapData": []},
    )
    mem_detail_charts = _store_call(
        store, "getMemDetailLog", platform, scene, {"memory_detail": {}}
    )
    thermal_charts = _store_call(
        store, "getThermalLog", platform, scene, {"thermal": {}}
    )
    net_charts = _store_call(
        store, "getFlowLog", platform, scene,
        {"upFlow": [], "downFlow": []},
    )
    file_io_charts = _store_call(
        store, "getFileIOLog", platform, scene, {"read": [], "write": []}
    )
    battery_charts = _store_call(
        store, "getBatteryLog", platform, scene,
        {"batteryLevel": [], "batteryTem": []},
    )
    gpu_charts = _store_call(
        store, "getGpuLog", platform, scene, {"gpu": []}
    )
    fps_values = _series_values(fps)
    mem_values = _series_values(mem_charts.get("memTotalData"))
    summary = {
        **metadata,
        "cpu_app": _summary_average_text(
            _series_values(cpu_charts.get("cpuAppData")), "%"
        ),
        "cpu_sys": _summary_average_text(
            _series_values(cpu_charts.get("cpuSysData")), "%"
        ),
        "mem_total": _summary_average_text(mem_values, "MB"),
        "mem_peak": _summary_peak_text(mem_values, "MB"),
        "mem_swap": _summary_average_text(
            _series_values(mem_charts.get("memSwapData")), "MB"
        ),
        "fps": _summary_fps_text(fps_values),
        "frame_stability": _summary_frame_stability(fps_values),
        "jank": _summary_jank_text(jank),
        "level": _summary_last_text(
            _series_values(battery_charts.get("batteryLevel")), "%"
        ),
        "tem": _summary_last_text(
            _series_values(battery_charts.get("batteryTem")), "°C"
        ),
        "net_send": _summary_total_mb_text(
            _series_values(net_charts.get("upFlow"))
        ),
        "net_recv": _summary_total_mb_text(
            _series_values(net_charts.get("downFlow"))
        ),
        "file_read": _summary_total_mb_text(
            _series_values(file_io_charts.get("read"))
        ),
        "file_write": _summary_total_mb_text(
            _series_values(file_io_charts.get("write"))
        ),
        "thermal_cpu_avg": _summary_thermal_average(thermal_charts, "CPU"),
        "thermal_gpu_avg": _summary_thermal_average(thermal_charts, "GPU"),
        "gpu": _summary_gpu_value(gpu_charts.get("gpu")),
        "cpu_charts": cpu_charts,
        "mem_charts": mem_charts,
        "mem_detail_charts": mem_detail_charts,
        "thermal_charts": thermal_charts,
        "net_charts": net_charts,
        "file_io_charts": file_io_charts,
        "battery_charts": battery_charts,
        "fps_charts": fps,
        "jank_charts": jank,
        "gpu_charts": gpu_charts,
        "gpu_stats": gpu_stats.get("avg", {}) if isinstance(gpu_stats, dict) else {},
        "gpu_stats_charts": gpu_stats.get("charts", {}) if isinstance(gpu_stats, dict) else {},
        "unity_stats": unity_stats.get("avg", {}) if isinstance(unity_stats, dict) else {},
        "unity_stats_charts": unity_stats.get("charts", {}) if isinstance(unity_stats, dict) else {},
        "unity_correlation_charts": unity_correlation.get("charts", {}) if isinstance(unity_correlation, dict) else {},
        "time_range": time_range,
    }
    if isinstance(unity_stats, dict):
        for source, target_key in (
            ("peaks", "unity_stats_peaks"),
            ("frame_count", "unity_frame_count"),
            ("unity_complete", "unity_complete"),
        ):
            if source in unity_stats:
                summary[target_key] = unity_stats[source]
    return _apply_summary_overrides(summary, overrides)


def _is_junction(path):
    checker = getattr(os.path, "isjunction", None)
    if checker is None:
        return False
    try:
        return bool(checker(path))
    except OSError:
        return False


def _is_within_direct_child(target, root):
    """True when ``target`` (following links) is a direct child of ``root``."""
    root_real = os.path.realpath(root)
    target_real = os.path.realpath(target)
    return os.path.normcase(os.path.dirname(target_real)) == os.path.normcase(
        root_real
    )


def resolve_scene_dir(report_dir, scene):
    """Validate ``scene`` as a direct child directory of ``report_dir``."""
    if (
        not isinstance(scene, str)
        or not scene
        or scene in (".", "..")
        or any(char in scene for char in "/\\:\0")
    ):
        raise ValueError("invalid scene")
    root = os.path.abspath(report_dir)
    target = os.path.abspath(os.path.join(root, scene))
    if os.path.dirname(target) != root:
        raise ValueError("invalid scene")
    # Check the resolved path unconditionally: on Windows directory junctions
    # are not reported by ``os.path.islink`` but still escape the report root.
    if not _is_within_direct_child(target, root):
        raise ValueError("invalid scene")
    if not os.path.isdir(target):
        raise ValueError("scene not found: {}".format(scene))
    return target


def remove_report_scenes(store, scenes):
    report_dir = os.path.abspath(store.report_dir)
    removed = []
    failed = []

    for scene in scenes:
        target = os.path.abspath(os.path.join(report_dir, scene))
        try:
            if (
                target == report_dir
                or os.path.dirname(target) != report_dir
                or os.path.commonpath([report_dir, target]) != report_dir
            ):
                raise ValueError("invalid report scene")
            if not _is_within_direct_child(target, report_dir):
                raise ValueError("invalid report scene")
            if os.path.islink(target) or _is_junction(target):
                raise ValueError("invalid report scene")
            if os.path.isdir(target):
                shutil.rmtree(target)
            elif os.path.exists(target):
                raise ValueError("report path is not a directory")
            removed.append(scene)
        except Exception as exc:
            logger.warning("remove report failed: %s: %s", scene, exc)
            failed.append({"scene": scene, "msg": str(exc)})

    return removed, failed


def _validate_platform(platform):
    normalized = str(platform or "").strip()
    if normalized not in (Platform.Android, Platform.iOS):
        raise ValueError("platform must be Android or iOS")
    return normalized


def _validate_package(package, platform):
    value = str(package).strip() if package is not None else ""
    if not value:
        raise ValueError("package is required")
    if any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("invalid package name")
    if platform == Platform.iOS and len(value) > 255:
        raise ValueError("invalid package name")
    return value


def _validate_device(device):
    value = str(device).strip() if device is not None else ""
    if not value:
        raise ValueError("device is required")
    return value


def _as_int(value, default=0):
    try:
        if value in (None, ""):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str(value):
    return "" if value is None else str(value)


def _report_fingerprint(path):
    """Build a bounded directory fingerprint used for report card caches.

    Runs in the service worker (never on the GUI thread).  It stats top-level
    files plus the first level of capture subdirectories (for example
    ``gpu/<capture>``) without descending into per-capture contents or reading
    any file bytes, so list refreshes stay cheap for large binary captures.
    """
    if not path or not os.path.isdir(path):
        return ""
    try:
        root_stat = os.stat(path)
    except OSError:
        return ""
    total_files = 0
    total_size = 0
    latest_ns = int(root_stat.st_mtime_ns)

    def visit(directory, depth):
        nonlocal total_files, total_size, latest_ns
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                stat = entry.stat(follow_symlinks=False)
                if entry.is_dir(follow_symlinks=False):
                    if stat.st_mtime_ns > latest_ns:
                        latest_ns = stat.st_mtime_ns
                    # Visit direct children of top-level dirs (capture dirs and
                    # gpu manifest), but never recurse inside capture folders.
                    if depth < 1:
                        visit(entry.path, depth + 1)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            total_files += 1
            total_size += int(stat.st_size)
            if stat.st_mtime_ns > latest_ns:
                latest_ns = stat.st_mtime_ns

    visit(path, 0)
    return "{}:{}:{}".format(total_files, total_size, latest_ns)


def _is_light_log_file(name):
    lowered = str(name or "").casefold()
    if lowered.endswith(".log"):
        return True
    return lowered in (
        "pre_net.json",
        "end_net.json",
        "init_thermal_temp.json",
        "current_thermal_temp.json",
    )


def _light_log_file_has_data(path, size):
    """Check that a log file is non-empty and has at least one valid sample."""
    if size <= 0:
        return False
    try:
        with open(path, "rb") as fp:
            chunk = fp.read(4096)
    except OSError:
        return False
    if not chunk:
        return False
    try:
        text = chunk.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = chunk.decode("utf-8", "replace")
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        _, value = line.split("=", 1)
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            return True
    if str(path).lower().endswith(".json") and size <= len(chunk):
        try:
            data = json.loads(text)
        except ValueError:
            return False
        return isinstance(data, dict) and bool(data)
    return False


class _UnifiedUnityAdapter:
    """Adapter from the unified coordinator to :class:`UnityCapture`."""

    def __init__(
        self,
        unity,
        session,
        capture_token,
        cancel_event=None,
        *,
        manage_pause=False,
    ):
        self._unity = unity
        self._session = session
        self._capture_token = capture_token
        self._cancel_event = cancel_event
        self._manage_pause = manage_pause

    def _check_cancel(self, stage):
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise UnifiedCaptureError(
                "Android unified capture cancelled",
                code="capture_cancelled",
                stage=stage,
            )

    def helper_available(self):
        return self._unity.strict_helper_status()

    def pause(self, timeout=8):
        self._check_cancel("unity_paused")
        return self._unity.strict_pause(timeout=timeout)

    def step(self, frames=1, timeout=8):
        self._check_cancel("frame_step_started")
        return self._unity.strict_step(frames, timeout=timeout)

    def resume(self, timeout=8):
        return self._unity.strict_resume(timeout=timeout)

    def capture_frame_debugger(self, timeout=10):
        self._check_cancel("frame_debugger_captured")
        result = self._unity.frame_debugger_capture(
            timeout=timeout,
            frames=1,
            manage_pause=self._manage_pause,
            prefix="unified_frame_{}".format(self._capture_token),
        )
        self._session["unity_result"] = result
        return result


class _UnifiedGpuAdapter:
    """Adapter from the strict coordinator to the armed GPU capture worker."""

    def __init__(
        self, controller, session, device_id, trigger_event, cancel_event=None
    ):
        self._controller = controller
        self._session = session
        self._device_id = device_id
        self._trigger_event = trigger_event
        self._cancel_event = cancel_event

    def _check_cancel(self, stage):
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise UnifiedCaptureError(
                "Android unified capture cancelled",
                code="capture_cancelled",
                stage=stage,
            )

    def trigger(self, timeout=8):
        self._check_cancel("gpu_captured")
        result = self._controller.trigger(self._device_id)
        self._session["gpu_triggered"] = True
        self._trigger_event.set()
        return result

    def wait(self, timeout=30):
        try:
            deadline = time.monotonic() + max(0.1, float(timeout))
        except (TypeError, ValueError):
            deadline = time.monotonic() + 30.0
        while not self._session["worker_done"].wait(0.1):
            self._check_cancel("gpu_captured")
            if time.monotonic() >= deadline:
                raise UnifiedCaptureError(
                    "timed out waiting for the GPU capture to finish",
                    code="gpu_capture_timeout",
                    stage="gpu_captured",
                )
        error = self._session.get("worker_error")
        if error is not None:
            raise UnifiedCaptureError(
                "GPU capture failed: {}".format(error),
                code="gpu_capture_failed",
                stage="gpu_captured",
                details={
                    "exception": type(error).__name__,
                    "gpu_stage": getattr(error, "stage", ""),
                },
            )
        result = self._session.get("worker_result")
        if result is None:
            raise UnifiedCaptureError(
                "GPU capture returned no result",
                code="gpu_capture_failed",
                stage="gpu_captured",
            )
        self._session["gpu_result"] = result
        return {
            "json_path": getattr(result, "json_path", ""),
            "capture_dir": getattr(result, "capture_dir", ""),
        }


class PerfCattleService:
    """Typed, Flask-free facade for PerfCattle's core application flows.

    Behavior contracts
    ------------------
    * ``list_devices`` returns ``[]`` when nothing is connected and propagates
      backend errors (for example an adb failure) unchanged. Invalid platform
      raises ``ValueError``.
    * ``select_target`` validates all inputs, resolves the device id via
      ``Devices.getIdbyDevice`` and persists the selection through
      ``ApmSelectionCache``. Invalid input or an unresolvable device raises
      ``ValueError``.
    * ``start_apm`` raises ``RuntimeError`` if a capture is already running.
      It runs the same initialize flow as ``/apm/initialize`` (clear collector
      sessions, ``store.clear_file()``, ``store.begin_session()``), then starts
      one daemon sampling thread. Collector failures are published as ``error``
      events and never terminate the sampling thread.
    * ``stop_apm`` stops and joins the sampler, finalizes/archives the report
      like ``/apm/create/report`` and publishes ``report_complete``. When no
      session is active it returns the last completed ``ReportInfo`` or an
      empty ``ReportInfo()`` without raising or publishing an event.
    * ``load_report``/``export_report`` reject path traversal and missing
      scenes with ``ValueError``.
    """

    def __init__(
        self,
        devices=None,
        store=None,
        unity=None,
        selection_cache=None,
        event_bus=None,
        gpu_controller=None,
        android_gpu_controller_factory=None,
    ):
        self.devices = devices if devices is not None else Devices()
        self.store = store if store is not None else ReportStore()
        self.unity = unity if unity is not None else unity_capture
        self.selection_cache = (
            selection_cache if selection_cache is not None else ApmSelectionCache
        )
        self.events = event_bus if event_bus is not None else EventBus()
        self._lock = threading.RLock()
        self._closed = False
        self._gpu_controller = gpu_controller
        self._gpu_callback_bound = False
        self._gpu_shutdown_done = False
        self._android_gpu_controller_factory = android_gpu_controller_factory
        self._android_gpu_session = None
        self._android_unified_session = None
        self._android_gpu_last_api = {}
        self._pending_gpu_scenes = []
        if gpu_controller is not None:
            self._bind_gpu_controller(gpu_controller)
        self._condition = threading.Condition(self._lock)
        self._state = _STATE_IDLE
        self._session_seq = 0
        self._stop_seq = 0
        self._active_stop = None
        self._thread = None
        self._stop_event = None
        self._options = None
        self._session_info = None
        self._last_report = None
        self._target = None

    @property
    def is_closed(self):
        return bool(self._closed)

    def mark_closed(self):
        """Mark the facade closed so bounded scan retries stop early."""
        self._closed = True

    def close(self):
        self.mark_closed()

    # ------------------------------------------------------------ events

    def subscribe(self, callback):
        """Register an ``AppEvent`` callback and return an unsubscribe callable."""
        return self.events.subscribe(callback)

    def _publish(self, kind, payload):
        return self.events.publish(kind, payload)

    # ---------------------------------------------------------- session

    @property
    def is_running(self):
        with self._lock:
            return self._is_running_locked()

    @property
    def is_stopping(self):
        with self._lock:
            return self._state == _STATE_STOPPING

    @property
    def stopped(self):
        """True only when fully idle (not running and not still stopping)."""
        with self._lock:
            return self._state == _STATE_IDLE

    @property
    def session(self):
        with self._lock:
            return self._session_info

    def _is_running_locked(self):
        return self._state == _STATE_RUNNING

    def _clear_session_locked(self):
        self._thread = None
        self._stop_event = None
        self._options = None
        self._session_info = None
        self._target = None

    # ---------------------------------------------------------- devices

    @staticmethod
    def _android_name_from_display(device_id, display):
        text = str(display or "")
        if text.endswith(")") and "(" in text:
            prefix, _, rest = text.partition("(")
            if prefix == str(device_id):
                return rest[:-1]
        if text and text != str(device_id):
            return text
        return ""

    def _resolve_device_id(self, device, platform):
        try:
            device_id = self.devices.getIdbyDevice(device, platform)
        except Exception as exc:
            raise ValueError("unable to resolve device: {}".format(exc)) from exc
        if not device_id:
            raise ValueError("unable to resolve device: {}".format(device))
        return str(device_id)

    def _packages_for(self, platform, device_id):
        if platform == Platform.Android:
            packages = self.devices.getPkgname(device_id)
        else:
            packages = self.devices.getPkgnameByiOS(device_id)
        return list(packages or [])

    def _detail_for(self, platform, device_id):
        return dict(
            self.devices.getDeviceDetail(deviceId=device_id, platform=platform)
            or {}
        )

    def list_devices(self, platform):
        platform = _validate_platform(platform)
        if platform == Platform.Android:
            device_ids = list(self.devices.getDeviceIds() or [])
            if not device_ids:
                return []
            displays = list(self.devices.getDevices() or [])
            result = []
            for index, device_id in enumerate(device_ids):
                display = (
                    displays[index]
                    if index < len(displays)
                    else str(device_id)
                )
                result.append(
                    DeviceInfo(
                        device_id=str(device_id),
                        platform=platform,
                        name=self._android_name_from_display(device_id, display),
                        display_name=str(display),
                    )
                )
            first_id = device_ids[0]
            result[0].packages = self._packages_for(platform, first_id)
            result[0].detail = self._detail_for(platform, first_id)
            return result

        device_ids = list(self.devices.getDeviceInfoByiOS() or [])
        if not device_ids:
            return []
        result = [
            DeviceInfo(
                device_id=str(device_id),
                platform=platform,
                name=str(device_id),
                display_name=str(device_id),
            )
            for device_id in device_ids
        ]
        first_id = device_ids[0]
        result[0].packages = self._packages_for(platform, first_id)
        result[0].detail = self._detail_for(platform, first_id)
        return result

    def list_packages(self, platform, device):
        """Return installed packages for any connected device (not just first)."""
        platform = _validate_platform(platform)
        device = _validate_device(device)
        device_id = self._resolve_device_id(device, platform)
        return self._packages_for(platform, device_id)

    def list_processes(self, platform, device, package, *, fast=True):
        """Return candidate ``pid:name`` processes for the selected package.

        Android uses the same ``pidof``/``ps`` lookup as the live PID poll
        (``fast=True`` avoids the full fallback scan); iOS normalizes the
        modern worker's process rows to ``pid:name`` strings.
        """
        platform = _validate_platform(platform)
        device = _validate_device(device)
        package = _validate_package(package, platform)
        device_id = self._resolve_device_id(device, platform)
        if platform == Platform.Android:
            return list(
                self.devices.getPid(device_id, package, fast=bool(fast)) or []
            )
        rows = self.devices.getProcessesByiOS(device_id, package) or []
        result = []
        for row in rows:
            if isinstance(row, str):
                value = row.strip()
            elif isinstance(row, dict):
                pid = row.get("pid")
                name = row.get("name")
                value = "{}:{}".format(pid, name) if pid and name else ""
            else:
                value = ""
            if value and value not in result:
                result.append(value)
        return result

    def list_ios_processes(self, device, package):
        """Return normalized iOS process rows including their start time."""
        device = _validate_device(device)
        package = _validate_package(package, Platform.iOS)
        device_id = self._resolve_device_id(device, Platform.iOS)
        rows = self.devices.getProcessesByiOS(device_id, package) or []
        result = []
        seen = set()
        for row in rows:
            if isinstance(row, str):
                value = row.strip()
                if not value or value in seen:
                    continue
                pid, separator, name = value.partition(":")
                if not separator:
                    pid, name = "", value
                entry = {
                    "pid": pid,
                    "name": name,
                    "process": value,
                    "start": "",
                    "kind": "app" if name == package else "system",
                }
            elif isinstance(row, dict):
                pid = row.get("pid")
                name = row.get("name") or row.get("bundleIdentifier")
                if not pid or not name:
                    continue
                value = "{}:{}".format(pid, name)
                if value in seen:
                    continue
                entry = {
                    "pid": pid,
                    "name": str(name),
                    "process": value,
                    "start": str(row.get("start") or ""),
                    "kind": str(
                        row.get("kind")
                        or ("app" if name == package else "system")
                    ),
                }
            else:
                continue
            seen.add(entry["process"])
            result.append(entry)
        return result

    def launch_app(self, platform, device, package):
        """Launch (or foreground) the selected app on the target device."""
        platform = _validate_platform(platform)
        device = _validate_device(device)
        package = _validate_package(package, platform)
        device_id = self._resolve_device_id(device, platform)
        try:
            self.devices.launchApp(device_id, package, platform)
        except Exception as exc:
            raise RuntimeError("unable to launch app: {}".format(exc)) from exc
        return True

    def describe_device(self, platform, device):
        """Return one device with its packages and hardware detail populated."""
        platform = _validate_platform(platform)
        device = _validate_device(device)
        device_id = self._resolve_device_id(device, platform)
        display_name = device
        name = device
        if platform == Platform.Android:
            try:
                ids = list(self.devices.getDeviceIds() or [])
                displays = list(self.devices.getDevices() or [])
            except Exception:
                ids, displays = [], []
            matched = False
            for index, item in enumerate(ids):
                item_display = (
                    displays[index]
                    if index < len(displays)
                    else str(item)
                )
                if str(item) == device_id or str(item_display) == device:
                    display_name = str(item_display)
                    name = self._android_name_from_display(item, item_display)
                    matched = True
                    break
            if not matched:
                name = self._android_name_from_display(device_id, display_name)
        else:
            display_name = str(device_id)
            name = str(device_id)
        return DeviceInfo(
            device_id=device_id,
            platform=platform,
            name=name,
            display_name=display_name,
            packages=self._packages_for(platform, device_id),
            detail=self._detail_for(platform, device_id),
        )

    # ---------------------------------------------------------- selection

    def save_selection(
        self, platform, device, package_name=None, process_name=None,
        ios_targets=None,
    ):
        """Persist a partial selection exactly like ``/apm/selection``."""
        if not platform or not device:
            raise ValueError("platform and device are required")
        return self.selection_cache.save_selection(
            platform=platform,
            device=device,
            package_name=package_name,
            process_name=process_name,
            ios_targets=ios_targets,
        )

    def load_selection(self):
        """Return all persisted APM selections."""
        return self.selection_cache.load_all()

    def select_target(self, platform, device, package, process=None, *,
                      ios_targets=None):
        platform = _validate_platform(platform)
        device = _validate_device(device)
        package = _validate_package(package, platform)
        process_value = None
        if process is not None and str(process).strip():
            process_value = str(process).strip()
        device_id = self._resolve_device_id(device, platform)

        cache = self.save_selection(
            platform=platform,
            device=device,
            package_name=package,
            process_name=process_value,
            ios_targets=ios_targets,
        )
        selection = {}
        try:
            selection = (
                cache.get(platform, {})
                .get("devices", {})
                .get(device, {})
            )
        except AttributeError:
            selection = {}
        pid, process_name = android_process(platform, process_value)
        return TargetInfo(
            platform=platform,
            device=device,
            device_id=str(device_id),
            package=package,
            process=process_value,
            pid=pid,
            process_name=process_name,
            selection=dict(selection) if isinstance(selection, dict) else {},
        )

    # -------------------------------------------------------- initialize

    def initialize(self):
        """Clear sessions/logs and start a shared report timeline."""
        IOSPerformance.stop_requests()
        clear_collector_sessions()
        self.store.clear_file()
        self.store.begin_session()
        IOSPerformance.resume_requests()

    # ------------------------------------------------------------- APM

    def _resolve_capture_target(self, options):
        if not isinstance(options, CaptureOptions):
            raise TypeError("options must be a CaptureOptions instance")
        platform = _validate_platform(options.platform)
        device = _validate_device(options.device)
        package = _validate_package(options.package, platform)
        try:
            interval = float(options.interval)
        except (TypeError, ValueError):
            raise ValueError("interval must be a positive number") from None
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("interval must be a positive number")
        process = (
            str(options.process).strip()
            if options.process is not None and str(options.process).strip()
            else None
        )
        device_id = self._resolve_device_id(device, platform)
        pid, process_name = android_process(platform, process)
        cores = _as_int(options.cores, 0)
        if cores <= 0:
            try:
                cores = _as_int(self.devices.getCpuCores(device_id), 0)
            except Exception:
                cores = 0
        return {
            "platform": platform,
            "device": device,
            "device_id": str(device_id),
            "package": package,
            "process": process,
            "pid": pid,
            "process_name": process_name,
            "process_start": str(getattr(options, "process_start", "") or "").strip(),
            "network_process": str(getattr(options, "network_process", "") or "").strip(),
            "network_process_start": str(
                getattr(options, "network_process_start", "") or ""
            ).strip(),
            "interval": interval,
            "cores": cores,
        }

    def _refresh_android_process_target(self, target):
        """Re-resolve a stale Android PID before starting samplers.

        GPU capture/Unity restarts can replace the target process while the UI
        and selection cache still hold the old ``pid:name``. Samplers would then
        read ``/proc/<old-pid>/stat`` and fail every second. Keep the selected
        process name when possible and only replace its PID with the live one.
        """
        if target.get("platform") != Platform.Android:
            return target
        process = target.get("process")
        if not process:
            return target
        device_id = target.get("device_id")
        package = target.get("package")
        pid = str(target.get("pid") or "").strip()
        name = str(target.get("process_name") or "").strip() or package
        try:
            rows = list(
                self.devices.getPid(device_id, package, fast=True) or []
            )
        except Exception as exc:
            logger.debug("refresh android process failed: %s", exc)
            return target
        entries = []
        for row in rows:
            text = str(row or "").strip()
            if not text:
                continue
            if ":" in text:
                candidate_pid, candidate_name = text.split(":", 1)
            else:
                candidate_pid, candidate_name = text, package
            if candidate_pid.isdigit():
                entries.append(
                    (candidate_pid, candidate_name.strip() or package)
                )
        if not entries:
            return target
        chosen = None
        for candidate_pid, candidate_name in entries:
            if candidate_name == name:
                chosen = (candidate_pid, candidate_name)
                break
        if chosen is None:
            for candidate_pid, candidate_name in entries:
                if candidate_pid == pid:
                    chosen = (candidate_pid, candidate_name)
                    break
        if chosen is None:
            for candidate_pid, candidate_name in entries:
                if candidate_name == package:
                    chosen = (candidate_pid, candidate_name)
                    break
        if chosen is None:
            chosen = entries[0]
        new_pid, new_name = chosen
        target["pid"] = new_pid
        target["process"] = "{}:{}".format(new_pid, new_name)
        target["process_name"] = new_name
        return target

    @staticmethod
    def _metric_supported(name, platform):
        if platform != Platform.Android and name in _ANDROID_ONLY_METRICS:
            return False
        if platform != Platform.iOS and name in _IOS_ONLY_METRICS:
            return False
        return True

    def _create_sampler_thread(self, options, target, metrics, stop_event, session):
        return threading.Thread(
            target=self._sample_loop,
            args=(options, target, metrics, stop_event, session),
            name="perfcattle-apm-sampler",
            daemon=True,
        )

    def start_apm(self, options):
        target = self._resolve_capture_target(options)
        target = self._refresh_android_process_target(target)
        metrics = options.enabled_metrics()
        platform = target["platform"]
        active_metrics = (
            name for name, enabled in metrics.items()
            if enabled and self._metric_supported(name, platform)
        )
        active_metrics = list(active_metrics)

        with self._condition:
            if self._state == _STATE_RUNNING:
                raise RuntimeError(
                    "APM capture is already running; call stop_apm() first"
                )
            if self._state == _STATE_STOPPING:
                raise RuntimeError(
                    "APM capture is stopping; wait for stop_apm() to finish"
                )
            self.initialize()
            session = SessionInfo(
                platform=platform,
                device=target["device"],
                device_id=target["device_id"],
                package=target["package"],
                process=target["process"],
                pid=target["pid"],
                process_name=target["process_name"],
                interval=target["interval"],
                running=True,
                metrics=list(active_metrics),
            )
            stop_event = threading.Event()
            thread = self._create_sampler_thread(
                options, target, active_metrics, stop_event, session
            )
            self._thread = thread
            self._stop_event = stop_event
            self._options = options
            self._session_info = session
            self._target = target
            self._session_seq += 1
            self._state = _STATE_RUNNING
            recording_started = False
            try:
                if options.record and target["platform"] == Platform.Android:
                    try:
                        result = Scrcpy.start_record(
                            target["device_id"], options.record_options or {}
                        )
                        recording_started = result == 0
                        if not recording_started:
                            self._publish(
                                "error",
                                {
                                    "scope": "record",
                                    "message": "record screen failed",
                                    "error": "record screen failed",
                                    "timestamp": time.time(),
                                },
                            )
                    except Exception as exc:
                        logger.warning("start screen recording failed: %s", exc)
                        self._publish(
                            "error",
                            {
                                "scope": "record",
                                "message": str(exc),
                                "error": str(exc),
                                "exception": type(exc).__name__,
                                "timestamp": time.time(),
                            },
                        )
                # Baselines mirror the UI's set/network, set/file_io, set/disk
                # and set/thermal calls before polling starts. Failures are
                # logged but must not prevent collection.
                if options.baselines:
                    self._run_baselines(options, target, metrics)
                thread.start()
            except BaseException:
                if recording_started:
                    try:
                        Scrcpy.stop_record()
                    except Exception:
                        pass
                # Never leave a phantom session for stop_apm to finalize.
                session.running = False
                self._clear_session_locked()
                self._state = _STATE_IDLE
                self._condition.notify_all()
                raise
        return session

    def _run_baselines(self, options, target, metrics):
        if target["platform"] != Platform.Android:
            return

        def attempt(name, action):
            try:
                action()
            except Exception as exc:
                logger.warning("baseline %s failed: %s", name, exc)

        kwargs = target_collector_kwargs(
            target["package"], target["device_id"], target["platform"],
            target["process"],
        )

        if metrics.get("disk"):
            attempt(
                "disk",
                lambda: Disk.getObject(
                    deviceId=target["device_id"], platform=target["platform"]
                ).setInitialDisk(),
            )
        if metrics.get("thermal") and options.thermal:
            attempt(
                "thermal",
                lambda: ThermalSensor.getObject(
                    deviceId=target["device_id"], platform=target["platform"]
                ).setInitalThermalTemp(),
            )
        if metrics.get("network"):
            def set_network():
                network = Network.getObject(**kwargs)
                data = network.setAndroidNet(wifi=options.wifi)
                if (
                    isinstance(data, (tuple, list))
                    and len(data) >= 2
                    and data[0] is not None
                    and data[1] is not None
                ):
                    self.store.record_net("pre", data[0], data[1])
            attempt("network", set_network)
        if metrics.get("file_io"):
            attempt(
                "file_io",
                lambda: FileIO.getObject(**kwargs).setAndroidFileIO(),
            )

    @staticmethod
    def _fallback_metric_values(name, target, exc):
        """Shape a failed sample like the web route fallback payload.

        The web endpoints always answer with a metric-shaped object (``null``
        values / empty lists and an error text) so charts keep their timeline
        with gaps instead of losing the metric entirely. Mirror that contract
        for the desktop sampler so cards and curves remain visible and can
        recover on the next successful sample.
        """
        message = str(exc) or type(exc).__name__
        base = {"status": "unavailable", "error": message}
        if name == "cpu":
            return {"appCpuRate": None, "systemCpuRate": None, **base}
        if name == "cpu_core":
            return {"coreCpuRate": [], **base}
        if name == "memory":
            return {"totalPass": None, "swapPass": None, **base}
        if name == "memory_detail":
            return {"available": False, "memory_detail": {}, **base}
        if name == "fps":
            return {"fps": None, "jank": None, **base}
        if name == "gpu":
            return {"gpu": None, **base}
        if name == "gpu_stats":
            return {"data": {}, **base}
        if name == "network":
            return {
                "upflow": None,
                "downflow": None,
                "fallback_reason": message,
                **base,
            }
        if name == "battery":
            if target.get("platform") == Platform.iOS:
                return {
                    "temperature": None,
                    "current": None,
                    "voltage": None,
                    "power": None,
                    **base,
                }
            return {"level": None, "temperature": None, **base}
        if name == "disk":
            return {"available": False, "used": None, "free": None, **base}
        if name == "file_io":
            return {
                "read": None,
                "write": None,
                "fallback_reason": message,
                **base,
            }
        if name == "thermal":
            return {"available": False, "sensors": [], **base}
        if name == "energy":
            return {"value": {}, **base}
        return {"value": None, **base}

    @staticmethod
    def _metric_delay(options, target, name, values=None):
        base = float(target["interval"])
        multiplier = _METRIC_INTERVAL_MULTIPLIERS.get(name, 1.0)
        if name == "gpu" and isinstance(values, dict):
            status = str(values.get("status") or "").strip().lower()
            unavailable = (
                values.get("gpu") is None
                or bool(values.get("error"))
                or status not in ("", "ok")
            )
            if unavailable:
                multiplier = _GPU_UNAVAILABLE_MULTIPLIER
        return base * multiplier

    def _sample_metric_once(self, options, target, name, ios):
        """Run one metric sampler (used from the concurrent worker pool)."""
        sampler = getattr(self, "_sample_" + name, None)
        if sampler is None:
            return None
        if ios:
            IOSPerformance.begin_request(
                target.get("process") or "",
                target.get("process_start") or "",
                target.get("network_process") or "",
                target.get("network_process_start") or "",
            )
        try:
            return sampler(options, target)
        finally:
            if ios:
                IOSPerformance.end_request()

    def _sample_loop(self, options, target, metrics, stop_event, session):
        """Sample all enabled metrics concurrently, like the web AJAX timers.

        The original web page fired one request per metric on independent
        timers, so CPU / memory / FPS / GPU / GPU stats / thermal all updated
        in parallel. Running them sequentially in one loop made the first
        sample of the full metric set take several seconds (each background
        sampler waited behind the shared ADB semaphore) and a slow metric
        delayed every other curve. Keep per-metric due times and dispatch due
        samplers to a worker pool so one slow command never blocks the rest.
        """
        base_interval = float(target["interval"])
        ios = target["platform"] == Platform.iOS
        due = {name: time.monotonic() for name in metrics}
        error_state = {}
        pending = {}
        pending_names = set()
        workers = max(1, len(metrics))
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="perfcattle-metric",
        )

        def record_failure(name, exc):
            message = str(exc)
            stamp = time.time()
            previous = error_state.get(name)
            if (
                previous is None
                or previous[0] != message
                or stamp - previous[1] >= _SAMPLE_ERROR_REPEAT_SECONDS
            ):
                error_state[name] = (message, stamp)
                logger.warning("sampling %s failed: %s", name, message)
                self._publish(
                    "error",
                    {
                        "scope": "metric",
                        "metric": name,
                        "message": message,
                        "error": message,
                        "exception": type(exc).__name__,
                        "timestamp": stamp,
                        "platform": options.platform,
                        "device": options.device,
                        "package": options.package,
                    },
                )
            fallback = self._fallback_metric_values(name, target, exc)
            self._publish_metric(name, fallback, options)
            due[name] = time.monotonic() + self._metric_delay(
                options, target, name, fallback
            )

        try:
            while not stop_event.is_set():
                now = time.monotonic()
                for name in metrics:
                    if name in pending_names:
                        continue
                    if now < due.get(name, 0.0):
                        continue
                    if getattr(self, "_sample_" + name, None) is None:
                        due[name] = now + base_interval
                        continue
                    future = executor.submit(
                        self._sample_metric_once,
                        options,
                        target,
                        name,
                        ios,
                    )
                    pending[future] = name
                    pending_names.add(name)
                if stop_event.is_set():
                    break
                if pending:
                    done, _unfinished = concurrent.futures.wait(
                        list(pending),
                        timeout=0.1,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for future in done:
                        name = pending.pop(future)
                        pending_names.discard(name)
                        try:
                            values = future.result()
                        except Exception as exc:
                            record_failure(name, exc)
                            continue
                        if values is None or stop_event.is_set():
                            due[name] = time.monotonic() + self._metric_delay(
                                options, target, name, values
                            )
                            continue
                        self._publish_metric(name, values, options)
                        error_state.pop(name, None)
                        due[name] = time.monotonic() + self._metric_delay(
                            options, target, name, values
                        )
                else:
                    upcoming = [due[name] for name in metrics if name in due]
                    wait = (
                        min(upcoming) - time.monotonic()
                        if upcoming
                        else base_interval
                    )
                    stop_event.wait(max(0.0, wait))
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

    def _publish_metric(self, name, values, options):
        self._publish(
            "metric",
            {
                "metric": name,
                "values": values,
                "timestamp": time.time(),
                "platform": options.platform,
                "device": options.device,
                "package": options.package,
            },
        )

    # -------------------------------------------------- sampling helpers

    def _sample_cpu(self, options, target):
        return sample_cpu(
            target["package"], target["device_id"], target["platform"],
            target["process"], cpu_cls=CPU,
        )

    def _sample_cpu_core(self, options, target):
        return sample_cpu_core(
            target["package"], target["device_id"], target["platform"],
            target["process"], cores=target.get("cores", 0), cpu_cls=CPU,
        )

    def _sample_memory(self, options, target):
        return sample_memory(
            target["package"], target["device_id"], target["platform"],
            target["process"], memory_cls=Memory,
        )

    def _sample_memory_detail(self, options, target):
        return sample_memory_detail(
            target["package"], target["device_id"], target["platform"],
            target["process"], memory_cls=Memory,
        )

    def _sample_fps(self, options, target):
        return sample_fps(
            target["package"], target["device_id"], target["platform"],
            surfaceview=options.surfaceview, fps_cls=FPS,
        )

    def _sample_gpu(self, options, target):
        return sample_gpu(
            target["package"], target["device_id"], target["platform"],
            gpu_cls=GPU,
        )

    def _sample_gpu_stats(self, options, target):
        return sample_gpu_stats(
            target["package"], target["device_id"], target["platform"],
            pid=target.get("pid"), gpu_stats_factory=create_gpu_stats,
            store=self.store,
        )

    def _sample_network(self, options, target):
        return sample_network(
            target["package"], target["device_id"], target["platform"],
            target["process"], wifi=options.wifi, network_cls=Network,
            no_log=False,
        )

    def _sample_battery(self, options, target):
        return sample_battery(
            target["device_id"], target["platform"], battery_cls=Battery,
        )

    def _sample_disk(self, options, target):
        return sample_disk(
            target["device_id"], target["platform"], disk_cls=Disk,
        )

    def _sample_file_io(self, options, target):
        return sample_file_io(
            target["package"], target["device_id"], target["platform"],
            target["process"], file_io_cls=FileIO, no_log=False,
        )

    def _sample_thermal(self, options, target):
        return sample_thermal(
            target["device_id"], target["platform"], no_log=False,
            thermal_cls=ThermalSensor,
        )

    def _sample_energy(self, options, target):
        return sample_energy(
            target["device_id"], target["package"], energy_cls=Energy,
        )

    # ------------------------------------------------------------ stop

    def stop_apm(self):
        with self._condition:
            while True:
                if self._state == _STATE_IDLE:
                    return self._last_report or ReportInfo()
                if self._state == _STATE_STOPPING:
                    active = self._active_stop
                    if active is not None:
                        # Wait only for the exact operation joined here: once
                        # it completes, return/raise its recorded result and
                        # never inspect or modify a session that may have been
                        # started since the owner transitioned back to IDLE.
                        while not active.done:
                            self._condition.wait()
                        if active.error is not None:
                            raise active.error
                        return active.report or ReportInfo()
                    # A previous stop owner timed out while the sampler thread
                    # was alive: take over and retry the join/finalization.
                # RUNNING, or STOPPING without an active owner: become owner.
                self._stop_seq += 1
                operation = _StopOperation(self._stop_seq, self._session_seq)
                self._active_stop = operation
                self._state = _STATE_STOPPING
                thread = self._thread
                stop_event = self._stop_event
                options = self._options
                session = self._session_info
                target = self._target
                if stop_event is not None:
                    stop_event.set()
                break

        # Join outside the service lock so callbacks triggered by the sampler
        # can safely call back into the service.
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            timeout = _stop_join_timeout(options)
            thread.join(timeout)
            if thread.is_alive():
                error = RuntimeError(
                    "APM sampler thread did not exit within {:.1f}s".format(
                        timeout
                    )
                )
                with self._condition:
                    # Keep STOPPING and the session fields so a retry can
                    # join the still-running thread before finalizing.
                    operation.error = error
                    operation.done = True
                    if self._active_stop is operation:
                        self._active_stop = None
                    self._condition.notify_all()
                logger.warning("%s", error)
                raise error

        try:
            info = self.finalize_report(
                platform=target["platform"],
                device=target["device"],
                package=target["package"],
                process=target["process"] or "",
                process_start=target.get("process_start", ""),
                network_process=target.get("network_process", ""),
                network_process_start=target.get("network_process_start", ""),
                model=options.model,
                cores=target.get("cores", 0),
                wifi=options.wifi,
                record=options.record,
                thermal=options.thermal,
                device_id=target["device_id"],
                metrics=options.enabled_metrics(),
            )
        except Exception as exc:
            with self._condition:
                session.running = False
                self._clear_session_locked()
                self._state = _STATE_IDLE
                operation.error = exc
                operation.done = True
                if self._active_stop is operation:
                    self._active_stop = None
                self._condition.notify_all()
            self._publish(
                "error",
                {
                    "scope": "report",
                    "message": str(exc),
                    "error": str(exc),
                    "exception": type(exc).__name__,
                    "timestamp": time.time(),
                },
            )
            raise

        with self._condition:
            session.running = False
            session.scene = info.scene
            self._last_report = info
            self._clear_session_locked()
            self._state = _STATE_IDLE
            operation.report = info
            operation.done = True
            if self._active_stop is operation:
                self._active_stop = None
            self._condition.notify_all()
        self._publish(
            "report_complete",
            {
                "scene": info.scene,
                "report": info,
                "timestamp": time.time(),
            },
        )
        return info

    def finalize_report(
        self,
        *,
        platform,
        device,
        package,
        process="",
        model="normal",
        cores=0,
        wifi=True,
        record=False,
        thermal=False,
        process_start="",
        network_process="",
        network_process_start="",
        device_id=None,
        recover_battery=True,
        metrics=None,
    ):
        """Archive the current collection exactly like ``/apm/create/report``.

        ``metrics`` restricts the Android end-of-capture steps to the enabled
        metrics (``None`` keeps the full flow used by the legacy route). Each
        step is isolated so one failing collector cannot abort finalization.
        """
        platform = _validate_platform(platform)
        enabled = _normalize_enabled_metrics(metrics)
        video = 0
        if platform == Platform.iOS:
            IOSPerformance.stop_requests()
        if platform == Platform.Android and model == "normal":
            resolved_id = device_id or self.devices.getIdbyDevice(device, platform)

            def step(name, action):
                try:
                    action()
                except Exception as exc:
                    logger.warning("finalize step %s failed: %s", name, exc)

            if recover_battery and _metric_enabled(enabled, "battery"):
                def recover():
                    battery = Battery.getObject(deviceId=resolved_id)
                    battery.recoverBattery()

                step("battery", recover)

            pid, process_name = android_process(platform, process)
            if _metric_enabled(enabled, "network"):
                def end_network():
                    network = Network.getObject(
                        pkgName=package,
                        deviceId=resolved_id,
                        platform=platform,
                        pid=pid,
                        processName=process_name,
                    )
                    data = network.setAndroidNet(wifi=wifi)
                    if data[0] is not None and data[1] is not None:
                        self.store.record_net("end", data[0], data[1])

                step("network", end_network)
            if _metric_enabled(enabled, "disk"):
                step(
                    "disk",
                    lambda: Disk.getObject(
                        deviceId=resolved_id
                    ).setCurrentDisk(),
                )
            if _metric_enabled(enabled, "file_io"):
                def stop_file_io():
                    file_io = FileIO.getObject(
                        pkgName=package,
                        deviceId=resolved_id,
                        platform=platform,
                        pid=pid,
                        processName=process_name,
                    )
                    file_io.stop()

                step("file_io", stop_file_io)
            if thermal and _metric_enabled(enabled, "thermal"):
                step(
                    "thermal",
                    lambda: ThermalSensor.getObject(
                        deviceId=resolved_id
                    ).setCurrentThermalTemp(),
                )
            if record:
                def stop_record():
                    nonlocal video
                    video = 1 if Scrcpy.stop_record() else 0

                step("record", stop_record)
            step("clear_sessions", clear_collector_sessions)
        try:
            self.unity.stop()
            self.unity.finalize()
        except Exception as exc:
            logger.warning("unity capture finalize failed: %s", exc)
        ios_kwargs = {}
        if platform == Platform.iOS:
            ios_kwargs = {
                "process": process or "",
                "process_start": process_start or "",
                "network_process": network_process or "",
                "network_process_start": network_process_start or "",
            }
        scene = self.store.make_report(
            app=package,
            devices=device,
            video=video,
            platform=platform,
            model=model,
            cores=cores,
            **ios_kwargs,
        )
        try:
            self._merge_pending_gpu_scenes(scene)
        except Exception as exc:
            logger.warning("merge pending GPU captures failed: %s", exc)
        return self._report_info_from_scene(
            scene,
            {
                "app": package,
                "platform": platform,
                "devices": device,
                "model": model,
                "video": video,
                "cores": cores,
                "process": process if platform == Platform.iOS else "",
                "process_start": process_start if platform == Platform.iOS else "",
                "network_process": network_process if platform == Platform.iOS else "",
                "network_process_start": (
                    network_process_start if platform == Platform.iOS else ""
                ),
            },
        )

    # --------------------------------------------------------- reports

    def _report_dir(self):
        return str(self.store.report_dir)

    # Keep in sync with ReportTable._TYPE_LABELS; Task 5 owns the shared
    # report-list labels/filtering layer.
    _REPORT_TYPE_LABELS = {
        "performance": "普通性能",
        "memory": "内存快照",
        "unity_frame": "Unity 抓帧",
        "gpu_frame": "GPU 抓帧",
        "unified_frame": "综合抓帧",
        "incomplete": "不完整",
    }

    def _light_captures_for_summary(self, report_dir, scene, scene_path):
        """List capture entries without loading report logs or snapshots."""
        captures = []
        try:
            folder = capture_folder(report_dir, scene)
        except Exception:
            folder = None
        if folder is not None:
            try:
                children = sorted(folder.iterdir())
            except OSError:
                children = []
            for path in children:
                try:
                    if not path.is_file() or path.is_symlink():
                        continue
                    stat = path.stat()
                except OSError:
                    continue
                lowered = path.name.lower()
                if lowered.endswith(SUFFIXES["frame"]):
                    if path.name.startswith("unified_frame_"):
                        continue
                    kind = "frame"
                elif lowered.endswith(SUFFIXES["memory"]):
                    kind = "memory"
                else:
                    continue
                entry = {
                    "name": path.name,
                    "size": stat.st_size,
                    "kind": kind,
                }
                if stat.st_size <= 0:
                    entry.update(
                        {
                            "valid": False,
                            "complete": False,
                            "validation_errors": [
                                "capture file is empty: {}".format(path.name)
                            ],
                        }
                    )
                captures.append(entry)
        if os.path.isdir(os.path.join(scene_path, "gpu")):
            try:
                captures.extend(
                    list_gpu_report_captures(scene_path, lightweight=True)
                )
            except Exception as exc:
                logger.debug("list GPU captures for summary failed: %s", exc)
        if os.path.isdir(os.path.join(scene_path, "unified")):
            try:
                captures.extend(list_unified_report_captures(scene_path))
            except Exception as exc:
                logger.debug("list unified captures for summary failed: %s", exc)
        return captures

    def _report_summary_text(self, report_type, completeness):
        label = self._REPORT_TYPE_LABELS.get(report_type, report_type or "报告")
        if report_type == "incomplete":
            return "无可读报告数据"
        if report_type == "performance":
            if completeness.get("status") == "incomplete":
                return "{} · 数据不完整".format(label)
            coverage = completeness.get("coverage")
            if isinstance(coverage, (int, float)):
                return "{} · 覆盖率 {}%".format(
                    label, int(round(float(coverage) * 100))
                )
            return label
        total = completeness.get("capture_count") or 0
        validation = completeness.get("capture_validation") or {}
        status_text = {
            "ok": "已校验",
            "unverified": "未严格校验",
            "invalid": "校验失败",
            "partial": "部分不完整",
            "not_collected": "未找到捕获",
            "not_applicable": "",
        }.get(validation.get("status"), "")
        parts = [label]
        if total:
            parts.append("{} 个捕获".format(total))
        if status_text:
            parts.append(status_text)
        return " · ".join(parts)

    def _light_report_summary(self, scene, scene_path, result):
        metadata = report_metadata_from_result(result)
        fingerprint = _report_fingerprint(scene_path)
        captures = self._light_captures_for_summary(
            self._report_dir(), scene, scene_path
        )
        log_files = []
        log_file_checks = {}
        try:
            with os.scandir(scene_path) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    log_files.append(entry.name)
                    if _is_light_log_file(entry.name):
                        size = int(stat.st_size)
                        log_file_checks[entry.name] = {
                            "size": size,
                            "has_data": _light_log_file_has_data(
                                entry.path, size
                            ),
                        }
        except OSError:
            log_files = []
            log_file_checks = {}
        light = {
            "metadata": metadata,
            "result": result if isinstance(result, dict) else {},
            "captures": captures,
            "log_files": log_files,
            "log_file_checks": log_file_checks,
        }
        card_metrics = card_kpi_metrics({})
        # List summaries do not read report logs, so hotspot/anomaly analysis
        # has not run yet. Keep ``None`` instead of claiming a false zero.
        anomaly_count = None
        try:
            presentation = build_presentation(light)
            report_type = presentation.report_type
            health = presentation.health
            completeness = dict(presentation.completeness)
            card_metrics = card_kpi_metrics(presentation)
        except Exception as exc:
            logger.debug("light report summary failed for %s: %s", scene, exc)
            report_type = classify_report(light)
            health = "incomplete"
            completeness = report_completeness(light)
            anomaly_count = None
        return {
            "report_type": report_type,
            "health": health,
            "anomaly_count": anomaly_count,
            "completeness": completeness,
            "summary": self._report_summary_text(
                report_type, completeness
            ),
            "fps_p1": card_metrics["fps_p1"],
            "cpu_p95": card_metrics["cpu_p95"],
            "cpu_p95_unit": card_metrics["cpu_p95_unit"],
            "memory_peak": card_metrics["memory_peak"],
            "memory_peak_unit": card_metrics["memory_peak_unit"],
            "fingerprint": fingerprint,
        }

    def _report_info_from_scene(self, scene, fallback=None):
        fallback = fallback or {}
        scene = _as_str(scene)
        result = {}
        if scene:
            try:
                loaded = self.store.read_result(scene)
                if isinstance(loaded, dict):
                    result = loaded
            except Exception:
                result = {}

        def pick(key, default):
            value = result.get(key, fallback.get(key, default))
            return default if value is None else value

        report_dir = self._report_dir()
        path = os.path.abspath(os.path.join(report_dir, scene)) if scene else ""
        summary = {}
        if scene and path and os.path.isdir(path):
            try:
                summary = self._light_report_summary(scene, path, result)
            except Exception as exc:
                logger.debug("report summary failed for %s: %s", scene, exc)
        return ReportInfo(
            scene=scene,
            app=_as_str(pick("app", "")),
            platform=_as_str(pick("platform", "")),
            model=_as_str(pick("model", "normal")),
            devices=_as_str(pick("devices", "")),
            ctime=_as_str(pick("ctime", "")),
            video=_as_int(pick("video", 0), 0),
            cores=_as_int(pick("cores", 0), 0),
            process=_as_str(pick("process", "")),
            process_start=_as_str(pick("process_start", "")),
            network_process=_as_str(pick("network_process", "")),
            network_process_start=_as_str(pick("network_process_start", "")),
            path=path,
            **summary,
        )

    def _read_result_with_retry(self, scene):
        """Read result.json with a few short retries for transient failures."""
        attempts = 3
        delay = 0.02
        last_error = None
        for attempt in range(attempts):
            try:
                return self.store.read_result(scene)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                last_error = exc
                if attempt >= attempts - 1:
                    raise
                if self.is_closed:
                    raise
                time.sleep(delay)
        if last_error is not None:
            raise last_error
        return None

    def list_reports(self):
        report_dir = self._report_dir()
        if not os.path.isdir(report_dir):
            return []
        try:
            names = os.listdir(report_dir)
        except OSError:
            return []
        entries = []
        for name in names:
            path = os.path.join(report_dir, name)
            if not os.path.isdir(path) or os.path.islink(path) or _is_junction(path):
                continue
            result_path = os.path.join(path, "result.json")
            if not os.path.isfile(result_path):
                continue
            try:
                data = self._read_result_with_retry(name)
            except Exception as exc:
                # Corrupt or partially written result.json: skip, do not
                # crash, and record the reason for diagnostics.
                logger.warning(
                    "skip unreadable report result.json for %s: %s: %s",
                    name,
                    type(exc).__name__,
                    exc,
                )
                continue
            if not isinstance(data, dict):
                logger.warning(
                    "skip non-object report result.json for %s", name
                )
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = 0.0
            try:
                summary = self._light_report_summary(name, path, data)
            except Exception as exc:
                logger.debug("report summary failed for %s: %s", name, exc)
                summary = {}
            info = ReportInfo(
                scene=name,
                app=_as_str(data.get("app")),
                platform=_as_str(data.get("platform")),
                model=_as_str(data.get("model") or "normal"),
                devices=_as_str(data.get("devices")),
                ctime=_as_str(data.get("ctime")),
                video=_as_int(data.get("video"), 0),
                cores=_as_int(data.get("cores"), 0),
                process=_as_str(data.get("process")),
                process_start=_as_str(data.get("process_start")),
                network_process=_as_str(data.get("network_process")),
                network_process_start=_as_str(data.get("network_process_start")),
                path=os.path.abspath(path),
                **summary,
            )
            entries.append(((info.ctime, mtime, name), info))
        entries.sort(key=lambda item: item[0], reverse=True)
        return [info for _, info in entries]

    def load_report(self, scene):
        report_dir = self._report_dir()
        scene_dir = resolve_scene_dir(report_dir, scene)
        result = {}
        try:
            loaded = self.store.read_result(scene)
            if isinstance(loaded, dict):
                result = loaded
        except Exception as exc:
            logger.warning("read report metadata failed for %s: %s", scene, exc)
        metadata = report_metadata_from_result(result)
        platform = result.get("platform") or Platform.Android

        logs = {}
        for target, handler in build_log_data_handlers(
            self.store, platform, scene
        ).items():
            try:
                logs[target] = handler()
            except Exception as exc:
                logger.debug("load report log %s failed: %s", target, exc)

        captures = []
        try:
            folder = capture_folder(report_dir, scene)
        except Exception:
            folder = None
        if folder is not None:
            try:
                children = sorted(folder.iterdir())
            except OSError:
                children = []
            for path in children:
                try:
                    if not path.is_file() or path.is_symlink():
                        continue
                    stat = path.stat()
                except OSError:
                    continue
                lowered = path.name.lower()
                if lowered.endswith(SUFFIXES["frame"]):
                    if path.name.startswith("unified_frame_"):
                        # Strict unified frames are listed as one "unified"
                        # capture with their embedded FrameDebugger artifact.
                        continue
                    kind = "frame"
                elif lowered.endswith(SUFFIXES["memory"]):
                    kind = "memory"
                else:
                    continue
                captures.append(
                    {
                        "name": path.name,
                        "size": stat.st_size,
                        "kind": kind,
                    }
                )

        try:
            captures.extend(
                list_gpu_report_captures(os.path.join(report_dir, scene))
            )
        except Exception as exc:
            logger.debug("load GPU captures failed for %s: %s", scene, exc)

        try:
            captures.extend(
                list_unified_report_captures(os.path.join(report_dir, scene))
            )
        except Exception as exc:
            logger.debug("load unified captures failed for %s: %s", scene, exc)

        try:
            time_range = self.store.scene_time_range(scene)
        except Exception:
            time_range = {"min": 0.0, "max": 0.0}

        return_data = ReportData(
            scene=scene,
            path=scene_dir,
            metadata=metadata,
            result=result,
            logs=logs,
            captures=captures,
            time_range=time_range,
        )
        try:
            return_data.presentation = asdict(
                build_presentation(return_data.to_dict())
            )
        except Exception as exc:
            logger.warning(
                "build report presentation failed for %s: %s", scene, exc
            )
            return_data.presentation = {}
        return return_data

    def package_report(self, platform, scene, max_frames=None, top_markers=None,
                       slow_frames=None):
        """Delegate to the existing report package exporter (route contract)."""
        return self.store.export_report(
            platform=platform,
            scene=scene,
            max_frames=max_frames,
            top_markers=top_markers,
            slow_frames=slow_frames,
        )

    def export_report(self, scene, destination):
        report_dir = self._report_dir()
        resolve_scene_dir(report_dir, scene)
        if destination is None or not str(destination).strip():
            raise ValueError("destination is required")
        destination_text = str(destination)
        dest = os.path.abspath(os.path.expanduser(destination_text))
        dest_is_dir = os.path.isdir(dest)
        if not dest_is_dir and (
            destination_text.endswith(os.sep)
            or (os.altsep and destination_text.endswith(os.altsep))
        ):
            raise ValueError("destination directory does not exist")

        result = {}
        try:
            loaded = self.store.read_result(scene)
            if isinstance(loaded, dict):
                result = loaded
        except Exception:
            result = {}
        platform = result.get("platform") or Platform.Android
        exported = self.package_report(platform, scene)
        if not isinstance(exported, dict) or exported.get("status") != 1:
            message = (
                exported.get("msg") if isinstance(exported, dict) else ""
            ) or "export failed"
            raise RuntimeError(message)
        artifact = exported.get("path")
        if not artifact or not os.path.isfile(artifact):
            raise RuntimeError("export did not produce an artifact")

        final_path = os.path.join(dest, os.path.basename(artifact)) if dest_is_dir else dest
        if os.path.abspath(artifact) != os.path.abspath(final_path):
            parent = os.path.dirname(final_path) or "."
            os.makedirs(parent, exist_ok=True)
            temp_path = final_path + ".tmp"
            try:
                shutil.copyfile(artifact, temp_path)
                os.replace(temp_path, final_path)
            except Exception:
                try:
                    if os.path.exists(temp_path):
                        os.remove(temp_path)
                except OSError:
                    pass
                raise
        return final_path

    def export_html(self, scene, destination=None, summary=None):
        """Export a self-contained HTML report without any Flask route.

        ``destination=None`` writes the default ``report/<scene>/report.html``
        like the legacy export routes. A destination file path (or existing
        directory) writes there and returns the final path.
        """
        report_dir = self._report_dir()
        resolve_scene_dir(report_dir, scene)
        result = {}
        try:
            loaded = self.store.read_result(scene)
            if isinstance(loaded, dict):
                result = loaded
        except Exception:
            result = {}
        platform = result.get("platform") or Platform.Android
        metadata = report_metadata_from_result(result)
        summary_dict = build_html_summary(
            self.store, platform, scene, overrides=summary, metadata=metadata
        )
        make_html = (
            getattr(self.store, "make_ios_html", None)
            if platform == Platform.iOS
            else getattr(self.store, "make_android_html", None)
        )
        if not callable(make_html):
            raise RuntimeError("HTML exporter is unavailable")

        target_path = None
        if destination is not None and str(destination).strip():
            text = str(destination)
            target = os.path.abspath(os.path.expanduser(text))
            if os.path.isdir(target) or text.endswith(os.sep) or (
                os.altsep and text.endswith(os.altsep)
            ):
                os.makedirs(target, exist_ok=True)
                target_path = os.path.join(target, "{}.html".format(scene))
            else:
                parent = os.path.dirname(target) or "."
                os.makedirs(parent, exist_ok=True)
                target_path = target
            path = make_html(scene, summary_dict, report_path=target_path)
        else:
            path = make_html(scene, summary_dict)
        return path

    # ------------------------------------------------------------ unity

    def unity_status(self):
        try:
            result = self.unity.status()
        except Exception as exc:
            self._publish(
                "error",
                {
                    "scope": "unity",
                    "message": str(exc),
                    "error": str(exc),
                    "exception": type(exc).__name__,
                    "timestamp": time.time(),
                },
            )
            raise
        self._publish("unity_status", result if isinstance(result, dict) else {"value": result})
        return result

    def capture_unity_frame(self, frames=1, timeout=10):
        frames_value = None
        if frames is not None:
            try:
                frames_value = int(frames)
            except (TypeError, ValueError):
                raise ValueError("frames must be an integer") from None
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be a number") from None
        reported_frames = 1 if frames_value is None else frames_value
        started_payload = {
            "phase": "started",
            "action": "frame_debugger_capture",
            "frames": reported_frames,
            "timeout": timeout_value,
        }
        self._publish("capture_progress", started_payload)
        try:
            if frames_value is None:
                result = self.unity.frame_debugger_capture(timeout=timeout_value)
            else:
                result = self.unity.frame_debugger_capture(
                    frames=frames_value, timeout=timeout_value
                )
        except Exception as exc:
            self._publish(
                "capture_progress",
                {
                    "phase": "failed",
                    "action": "frame_debugger_capture",
                    "frames": reported_frames,
                    "timeout": timeout_value,
                    "error": str(exc),
                },
            )
            self._publish(
                "error",
                {
                    "scope": "unity",
                    "action": "frame_debugger_capture",
                    "message": str(exc),
                    "error": str(exc),
                    "exception": type(exc).__name__,
                    "timestamp": time.time(),
                },
            )
            raise
        success = (
            result.get("status") == 1
            if isinstance(result, dict)
            else result is not None
        )
        self._publish(
            "capture_progress",
            {
                "phase": "completed",
                "action": "frame_debugger_capture",
                "frames": reported_frames,
                "timeout": timeout_value,
                "result": result,
                "success": bool(success),
            },
        )
        return result

    # ------------------------------------------------ unity profiler

    def unity_versions(self):
        """Return supported Unity versions, profiler areas and defaults."""
        return {
            "status": 1,
            "versions": unity_supported_versions(),
            "areas": unity_supported_areas(),
            "default_areas": unity_default_areas(),
            "default_deep_profiling": False,
        }

    @staticmethod
    def _raw_device_identifier(device):
        return re.sub(
            r"\(.*?\)|\{.*?\}|\[.*?\]", "", str(device or "")
        ).strip()

    def _unity_target(
        self, platform, device, package, process=None, *, fallback_device=False
    ):
        if platform != Platform.Android:
            return None, {
                "status": 1,
                "available": False,
                "arming": False,
                "msg": "unity capture supports android only",
            }
        device_text = str(device or "").strip()
        package_text = str(package or "").strip()
        if not device_text or not package_text:
            return None, {
                "status": 0,
                "available": False,
                "arming": False,
                "msg": "select a device and app first",
            }
        try:
            package_text = _validate_package(package_text, platform)
        except ValueError as exc:
            return None, {
                "status": 0,
                "available": False,
                "arming": False,
                "msg": str(exc),
            }
        try:
            device_id = self._resolve_device_id(device_text, platform)
        except Exception as exc:
            raw = self._raw_device_identifier(device_text)
            if not fallback_device or not raw:
                logger.debug("Unity device lookup failed: %s", exc)
                return None, {
                    "status": 0,
                    "available": False,
                    "arming": False,
                    "msg": str(exc) or "device lookup failed",
                }
            device_id = raw
        process_text = (
            str(process).strip()
            if process is not None and str(process).strip()
            else ""
        )
        pid = None
        if process_text:
            pid = (
                process_text.split(":", 1)[0]
                if ":" in process_text
                else process_text
            )
        return {
            "deviceId": str(device_id),
            "pkgName": package_text,
            "pid": pid,
        }, None

    def unity_arm(
        self,
        platform,
        device,
        package,
        process=None,
        deep_profiling=False,
        areas=None,
        record=False,
        fresh=False,
    ):
        params, error = self._unity_target(
            platform, device, package, process, fallback_device=True
        )
        if error:
            return error
        try:
            return self.unity.arm(
                params["deviceId"],
                params["pkgName"],
                pid=params["pid"],
                deep_profiling=bool(deep_profiling),
                areas=areas,
                record=bool(record),
                fresh=bool(fresh),
            )
        except Exception as exc:
            logger.exception("Unity arm failed")
            return {"status": 0, "available": False, "arming": False, "msg": str(exc)}

    def unity_wait(
        self,
        platform,
        device,
        package,
        process=None,
        deep_profiling=False,
        areas=None,
        record=False,
        fresh=False,
        timeout=15.0,
    ):
        params, error = self._unity_target(
            platform, device, package, process, fallback_device=True
        )
        if error:
            return error
        try:
            self.unity.arm(
                params["deviceId"],
                params["pkgName"],
                pid=params["pid"],
                deep_profiling=bool(deep_profiling),
                areas=areas,
                record=bool(record),
                fresh=bool(fresh),
            )
            try:
                timeout_value = float(timeout)
            except (TypeError, ValueError):
                timeout_value = 15.0
            return self.unity.wait_connected(timeout_value)
        except Exception as exc:
            logger.exception("Unity wait failed")
            return {"status": 0, "available": False, "msg": str(exc)}

    def unity_start(
        self,
        platform,
        device,
        package,
        process=None,
        deep_profiling=False,
        areas=None,
        record=True,
    ):
        params, error = self._unity_target(
            platform, device, package, process, fallback_device=False
        )
        if error:
            return error
        try:
            return self.unity.start(
                params["deviceId"],
                params["pkgName"],
                pid=params["pid"],
                deep_profiling=bool(deep_profiling),
                areas=areas,
                record=bool(record),
            )
        except Exception as exc:
            logger.exception("Unity start failed")
            return {"status": 0, "available": False, "msg": str(exc)}

    def unity_stop(self):
        try:
            return self.unity.stop()
        except Exception as exc:
            logger.exception("Unity stop failed")
            return {"status": 0, "msg": str(exc)}

    def unity_disarm(self, stop=False, discard=False, idle_only=False):
        try:
            return self.unity.disarm(
                stop=bool(stop),
                discard=bool(discard),
                idle_only=bool(idle_only),
            )
        except Exception as exc:
            logger.exception("Unity disarm failed")
            return {"status": 0, "available": False, "msg": str(exc)}

    def unity_options(self, deep_profiling=None, areas=None):
        try:
            return self.unity.apply_options(
                deep_profiling=deep_profiling, areas=areas
            )
        except Exception as exc:
            logger.exception("Unity apply options failed")
            return {"status": 0, "msg": str(exc)}

    def unity_stats(self):
        try:
            return self.unity.stats()
        except Exception as exc:
            logger.exception("Unity stats failed")
            return {
                "status": 0,
                "available": False,
                "reason": "stats_failed",
                "msg": str(exc),
            }

    def unity_snapshot(self, flags=None):
        kwargs = {}
        if flags is not None:
            kwargs["flags"] = flags
        try:
            return self.unity.snapshot(**kwargs)
        except Exception as exc:
            logger.exception("Unity snapshot failed")
            return {"status": 0, "msg": str(exc)}

    def list_unity_captures(self, kind):
        if kind not in SUFFIXES:
            raise ValueError("invalid capture kind")
        return list_captures(self._report_dir(), kind)

    def load_unity_capture(self, scene, name):
        path = capture_path(self._report_dir(), scene, name)
        if path is None:
            raise ValueError("capture not found")
        kind, data = capture_data(path)
        return {
            "scene": str(scene),
            "name": path.name,
            "path": str(path),
            "kind": kind,
            "data": data,
            "report_dir": self._report_dir(),
        }

    def export_unity_helper(self, destination):
        """Write the optional Unity helper scripts ZIP to ``destination``."""
        destination = str(destination or "").strip()
        if not destination:
            raise ValueError("destination is required")
        import zipfile

        package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        repo_root = os.path.dirname(package_root)
        assets_dir = os.path.join(package_root, "assets", "unity")
        files = [
            (os.path.join(assets_dir, name), name)
            for name in (
                "PerfCattleCapture.cs",
                "PerfCattleCaptureRunner.cs",
                "README.md",
            )
        ]
        doc = os.path.join(repo_root, "docs", "UNITY_CAPTURE.md")
        if os.path.isfile(doc):
            files.append((doc, "UNITY_CAPTURE.md"))
        target = os.path.abspath(os.path.expanduser(destination))
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path, arcname in files:
                if os.path.isfile(path):
                    bundle.write(path, arcname)
        return {
            "status": 1,
            "path": target,
            "bytes": os.path.getsize(target),
        }

    # ---------------------------------------------------- iOS dependencies

    def ios_dependencies_check(self, device):
        device = str(device or "").strip()
        if not device:
            return {"status": 0, "msg": "device is required"}
        if getattr(sys, "frozen", False):
            return {
                "status": 0,
                "msg": "打包版无法创建 iOS 依赖运行环境；请使用源码环境或预先准备 .runtime",
            }
        try:
            from perfcattle.service.ios_dependencies import (
                IOSDependencies,
                ios_dependencies,
            )

            version = IOSDependencies.device_version(device, timeout=12)
            major = int(str(version).split(".")[0])
            profile = "modern" if major >= 17 else "legacy"
            manager = ios_dependencies.get(profile)
            if manager is None:
                return {"status": 0, "msg": "Unknown dependency profile."}
            result = manager.check()
            payload = {"status": 1, "ios_version": version, "profile": profile}
            payload.update(result if isinstance(result, dict) else {})
            return payload
        except Exception as exc:
            logger.debug("iOS dependency check failed: %s", exc)
            return {"status": 0, "msg": str(exc)}

    def ios_dependencies_status(self, profile):
        try:
            from perfcattle.service.ios_dependencies import ios_dependencies

            manager = ios_dependencies.get(str(profile or ""))
            if manager is None:
                return {"status": 0, "msg": "Unknown dependency profile."}
            payload = {"status": 1}
            snapshot = manager.snapshot()
            if isinstance(snapshot, dict):
                payload.update(snapshot)
            payload["log"] = manager.log_tail()
            return payload
        except Exception as exc:
            logger.debug("iOS dependency status failed: %s", exc)
            return {"status": 0, "msg": str(exc)}

    def ios_dependencies_install(self, profile):
        try:
            from perfcattle.service.ios_dependencies import ios_dependencies

            manager = ios_dependencies.get(str(profile or ""))
            if manager is None:
                return {"status": 0, "msg": "Unknown dependency profile."}
            payload = {"status": 1}
            snapshot = manager.start()
            if isinstance(snapshot, dict):
                payload.update(snapshot)
            return payload
        except Exception as exc:
            logger.debug("iOS dependency install failed: %s", exc)
            return {"status": 0, "msg": str(exc)}

    # ------------------------------------------------------------ logcat

    def logcat_command(
        self,
        platform,
        device,
        process=None,
        app_only=True,
        *,
        adb_path=None,
        extra_args=(),
    ):
        """Build the ``adb logcat`` command for the selected Android target."""
        platform = _validate_platform(platform)
        if platform != Platform.Android:
            raise ValueError("Logcat only supports Android")
        device = _validate_device(device)
        device_id = self._resolve_device_id(device, platform)
        executable = str(adb_path or "").strip()
        if not executable:
            from perfcattle.core.adb_client import adb as adb_client

            executable = str(getattr(adb_client, "adb_path", "") or "adb")
        command = [
            executable,
            "-s",
            str(device_id),
            "logcat",
            "-v",
            "threadtime",
        ]
        pid = None
        if app_only and process is not None and str(process).strip():
            pid, _name = android_process(platform, str(process).strip())
        if pid and str(pid).isdigit():
            command.extend(["--pid", str(pid)])
        command.extend(str(item) for item in (extra_args or ()))
        return command

    # -------------------------------------------------------------- gpu

    def _bind_gpu_controller(self, controller):
        setter = getattr(controller, "set_event_callback", None)
        if callable(setter):
            try:
                setter(self._on_gpu_event)
            except Exception:
                logger.exception("failed to bind GPU controller event callback")
        self._gpu_callback_bound = True

    def _get_gpu_controller(self):
        with self._lock:
            controller = self._gpu_controller
            if controller is None:
                from perfcattle.gpu.controller import GpuCaptureController

                controller = GpuCaptureController(
                    event_callback=self._on_gpu_event
                )
                self._gpu_controller = controller
                self._gpu_callback_bound = True
            elif not self._gpu_callback_bound:
                self._bind_gpu_controller(controller)
            self._gpu_shutdown_done = False
            return controller

    @staticmethod
    def _normalize_android_activity(component):
        text = "" if component is None else str(component).strip()
        if "/" in text:
            text = text.split("/", 1)[1].strip()
        return text

    def resolve_activity(self, platform, device, package):
        """Resolve the launchable Android activity for the selected app.

        Returns the activity suffix expected by ``am start -n
        <package>/<activity>`` (for example ``.MainActivity`` or
        ``com.example.MainActivity``).
        """
        platform = _validate_platform(platform)
        if platform != Platform.Android:
            raise ValueError("Android GPU capture only supports Android")
        device = _validate_device(device)
        package = _validate_package(package, platform)
        device_id = self._resolve_device_id(device, platform)
        resolver = getattr(self.devices, "resolveLauncherActivity", None)
        if not callable(resolver):
            raise RuntimeError(
                "device backend does not support Android activity resolution"
            )
        try:
            component = resolver(device_id, package)
        except Exception as exc:
            raise RuntimeError(
                "unable to resolve Android activity for {}: {}".format(
                    package, exc
                )
            ) from exc
        activity = self._normalize_android_activity(component)
        if not activity:
            raise RuntimeError(
                "no launchable activity found for {}".format(package)
            )
        return activity

    def _android_adb_path(self, explicit=None):
        if explicit is not None and str(explicit).strip():
            return str(explicit)
        device_adb = getattr(self.devices, "adb", None)
        if device_adb and str(device_adb).strip():
            return str(device_adb)
        try:
            from perfcattle.core.adb_client import adb as adb_client

            if getattr(adb_client, "adb_path", ""):
                return str(adb_client.adb_path)
        except Exception:
            pass
        return "adb"

    def _get_android_gpu_controller(self, api="vulkan", *, adb=None):
        factory = self._android_gpu_controller_factory
        if factory is None:
            from perfcattle.gpu.android_controller import AndroidGpuController

            factory = AndroidGpuController
        return factory(adb=self._android_adb_path(adb), api=api)

    def _resolve_android_gpu_api(
        self, device_id, package, api_requested, adb_option=None
    ):
        """Resolve Vulkan/GLES for the selected Android target.

        Returns ``(api_value, api_source, api_correction_from)``.
        """
        detector = self._get_android_gpu_controller(
            "vulkan", adb=adb_option
        )
        detect = getattr(detector, "detect_api", None)
        detected = detect(device_id, package) if callable(detect) else ""
        api_key = (str(device_id), str(package))
        with self._lock:
            remembered = self._android_gpu_last_api.get(api_key, "")
        runtime_api = (
            detected
            if detected in ("vulkan", "gles")
            else (remembered if remembered in ("vulkan", "gles") else "")
        )
        if detected in ("vulkan", "gles"):
            with self._lock:
                self._android_gpu_last_api[api_key] = detected
        api_source = "manual"
        api_correction_from = ""
        if api_requested == "auto":
            if runtime_api:
                api_value = runtime_api
                api_source = (
                    "detected"
                    if detected in ("vulkan", "gles")
                    else "remembered"
                )
            else:
                raise RuntimeError(
                    "unable to auto-detect graphics API for {}; launch the "
                    "app first or select Vulkan/GLES manually".format(package)
                )
        elif runtime_api and runtime_api != api_requested:
            # The running app already tells us which API it is using; never
            # arm the wrong layer just because the manual selection is stale.
            api_value = runtime_api
            api_source = "corrected"
            api_correction_from = api_requested
        else:
            api_value = api_requested
        return api_value, api_source, api_correction_from

    def _relaunch_android_target_after_gpu_capture(
        self, device_id, package, *, force=False
    ):
        """Resume the app that Android GPU cleanup force-stopped.

        ``AndroidGpuController.cleanup`` force-stops the target to restore device
        state. Relaunch it best-effort so the game does not look like it crashed
        after capture; when APM is running this also keeps live sampling going.
        """
        active_match = False
        with self._lock:
            if self._state == _STATE_RUNNING and isinstance(self._target, dict):
                active = self._target
                active_match = (
                    str(active.get("device_id") or "") == str(device_id or "")
                    and str(active.get("package") or "") == str(package or "")
                )
        if not active_match and not force:
            return False
        try:
            self.devices.launchApp(device_id, package, Platform.Android)
        except Exception as exc:
            logger.warning(
                "failed to relaunch %s after Android GPU capture: %s",
                package,
                exc,
            )
            return False
        logger.info("relaunched %s after Android GPU capture", package)
        return True

    def _gpu_capture_from_android_result(
        self,
        result,
        output_dir,
        *,
        package,
        device,
        activity,
        api,
        started_at,
    ):
        from perfcattle.gpu.controller import GpuCapture

        capture_dir = str(getattr(result, "capture_dir", "") or output_dir)
        json_path = str(
            getattr(result, "json_path", "")
            or os.path.join(capture_dir, "capture.json")
        )
        document = {}
        try:
            document = load_capture_json(json_path)
        except Exception:
            document = {}
        summary = getattr(result, "summary", None)
        if not isinstance(summary, dict) or not summary:
            summary = summarize_capture(document) if document else {}
        events = getattr(result, "events", None)
        resources = getattr(result, "resources", None)
        warnings = getattr(result, "warnings", None)
        if events is None:
            events = document.get("events") if isinstance(document, dict) else []
        if resources is None:
            resources = (
                document.get("resources") if isinstance(document, dict) else []
            )
        if warnings is None:
            warnings = (
                document.get("warnings") if isinstance(document, dict) else []
            )
        thumbnail = capture_thumbnail_info(document)
        thumbnail_path = ""
        if thumbnail is not None:
            resolved = resolve_thumbnail_path(capture_dir, thumbnail)
            if resolved is not None:
                thumbnail_path = str(resolved)
            else:
                thumbnail = None
        complete = bool(getattr(result, "complete", False))
        return GpuCapture(
            capture_dir=capture_dir,
            json_path=json_path,
            complete=complete,
            api=str(getattr(result, "api", "") or api or ""),
            summary=dict(summary) if isinstance(summary, dict) else {},
            events=list(events) if isinstance(events, (list, tuple)) else [],
            resources=(
                list(resources) if isinstance(resources, (list, tuple)) else []
            ),
            warnings=(
                list(warnings) if isinstance(warnings, (list, tuple)) else []
            ),
            exe=str(package or ""),
            args=str(activity or ""),
            started_at=started_at,
            completed_at=time.time(),
            temporary=True,
            error="" if complete else "GPU capture is incomplete",
            thumbnail=thumbnail,
            thumbnail_path=thumbnail_path,
        )

    def _on_gpu_event(self, kind, payload):
        self._publish(kind, payload)

    def _publish_gpu_error_unless_emitted(self, action, exc, **fields):
        if getattr(exc, "_perfcattle_gpu_event_emitted", False):
            return
        message = str(exc)
        self._publish(
            "error",
            {
                **fields,
                "scope": "gpu",
                "action": action,
                "message": message,
                "error": message,
                "exception": type(exc).__name__,
                "timestamp": time.time(),
            },
        )

    def gpu_probe(self, api="d3d11"):
        """Probe native GPU availability (currently D3D11 on Windows)."""
        controller = self._get_gpu_controller()
        try:
            return controller.probe(api)
        except Exception as exc:
            self._publish_gpu_error_unless_emitted("gpu_probe", exc, api=api)
            raise

    def gpu_start_capture(self, exe, args="", options=None):
        """Start a native GPU capture session (manual lifecycle)."""
        controller = self._get_gpu_controller()
        try:
            return controller.start_desktop_capture(exe, args, options)
        except Exception as exc:
            self._publish_gpu_error_unless_emitted(
                "gpu_capture", exc, exe=str(exe or "")
            )
            raise

    def gpu_trigger_capture(self, session, frames=1):
        """Trigger the active native GPU session to capture ``frames``."""
        controller = self._get_gpu_controller()
        try:
            return controller.trigger(session, frames)
        except Exception as exc:
            self._publish_gpu_error_unless_emitted(
                "gpu_capture",
                exc,
                session_id=getattr(session, "session_id", 0),
                frames=frames,
            )
            raise

    def gpu_stop_capture(self, session):
        """Stop an active native GPU session and load its capture snapshot."""
        controller = self._get_gpu_controller()
        try:
            return controller.stop(session)
        except Exception as exc:
            self._publish_gpu_error_unless_emitted(
                "gpu_capture",
                exc,
                session_id=getattr(session, "session_id", 0),
            )
            raise

    def gpu_capture_desktop_frame(
        self,
        exe,
        args="",
        frames=1,
        timeout=10.0,
        options=None,
        cancel_event=None,
    ):
        """Run the full desktop GPU capture flow and archive the capture.

        The capture is stored under ``<report>/<scene>/gpu/<name>/``. If the
        caller supplies ``options["scene"]`` it must be an existing report
        scene; otherwise an active/just-finished APM scene is reused, or a
        standalone ``gpu_<YYYYmmdd_HHMMSS>`` scene is created.

        Emits ``capture_progress`` with ``scope: "gpu"`` for controller phases
        plus ``phase: "archived"`` once the capture is stored, and ``error``
        events (``scope: "gpu"``) on failures.
        """
        action = "gpu_capture"
        opts = dict(options or {})
        requested_scene = None
        if opts.get("scene") is not None:
            requested_scene = str(opts["scene"])
            try:
                resolve_scene_dir(self._report_dir(), requested_scene)
            except Exception as exc:
                self._publish(
                    "capture_progress",
                    {
                        "scope": "gpu",
                        "phase": "failed",
                        "action": action,
                        "error": str(exc),
                        "exe": str(exe or ""),
                        "scene": requested_scene,
                        "timestamp": time.time(),
                    },
                )
                self._publish(
                    "error",
                    {
                        "scope": "gpu",
                        "action": action,
                        "message": str(exc),
                        "error": str(exc),
                        "exception": type(exc).__name__,
                        "timestamp": time.time(),
                    },
                )
                raise
        controller = self._get_gpu_controller()
        try:
            capture = controller.capture_desktop_frame(
                exe,
                args=args,
                frames=frames,
                timeout=timeout,
                options=opts,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            self._publish_gpu_error_unless_emitted(
                action, exc, exe=str(exe or "")
            )
            raise
        if capture is not None and getattr(capture, "complete", False):
            validation_errors = []
            try:
                validation_errors = validate_capture_files(
                    getattr(capture, "capture_dir", "")
                )
            except Exception as exc:
                validation_errors = [str(exc)]
            if validation_errors:
                _mark_gpu_capture_unverified(
                    capture,
                    "capture validation failed: {}".format(
                        "; ".join(validation_errors)
                    ),
                )
        if (
            capture is not None
            and getattr(capture, "complete", False)
            and getattr(capture, "replay", None) is None
        ):
            try:
                replay_document = controller.replay_json(capture.capture_dir)
            except Exception as exc:
                self._publish_gpu_error_unless_emitted(
                    "gpu_replay",
                    exc,
                    capture_dir=str(getattr(capture, "capture_dir", "")),
                )
                _mark_gpu_capture_replay_failed(
                    capture, "replay export failed: {}".format(exc)
                )
            else:
                capture.replay = replay_document
        try:
            entry = self._archive_gpu_capture(
                capture,
                exe=exe,
                args=args,
                options=opts,
                scene_name=requested_scene,
            )
        except Exception as exc:
            cleanup_capture_dir = getattr(
                controller, "cleanup_capture_dir", None
            )
            if callable(cleanup_capture_dir) and capture is not None:
                try:
                    cleanup_capture_dir(capture)
                except Exception:
                    logger.debug(
                        "failed to clean up GPU capture temp dir", exc_info=True
                    )
            self._publish(
                "capture_progress",
                {
                    "scope": "gpu",
                    "phase": "failed",
                    "action": action,
                    "error": str(exc),
                    "exe": str(exe or ""),
                    "scene": requested_scene or "",
                    "timestamp": time.time(),
                },
            )
            self._publish(
                "error",
                {
                    "scope": "gpu",
                    "action": "gpu_archive",
                    "message": str(exc),
                    "error": str(exc),
                    "exception": type(exc).__name__,
                    "timestamp": time.time(),
                },
            )
            raise
        if (
            capture is not None
            and isinstance(entry, dict)
            and entry.get("complete") is False
            and getattr(capture, "complete", False)
        ):
            _mark_gpu_capture_unverified(
                capture, "archived GPU capture did not verify as complete"
            )
        cleanup_capture_dir = getattr(controller, "cleanup_capture_dir", None)
        if callable(cleanup_capture_dir) and capture is not None:
            try:
                cleanup_capture_dir(capture)
            except Exception:
                logger.debug(
                    "failed to clean up GPU capture temp dir", exc_info=True
                )
        self._publish(
            "capture_progress",
            {
                "scope": "gpu",
                "phase": "archived",
                "action": action,
                "scene": capture.scene,
                "name": capture.name,
                "archive_dir": capture.archive_dir,
                "manifest_path": os.path.join(
                    self._report_dir(),
                    capture.scene,
                    "gpu",
                    MANIFEST_FILENAME,
                ),
                "complete": bool(getattr(capture, "complete", False)),
                "api": getattr(capture, "api", ""),
                "summary": getattr(capture, "summary", {}),
                "capture": capture,
                "timestamp": time.time(),
            },
        )
        return capture

    def gpu_capture_android_frame(
        self,
        platform,
        device,
        package,
        api="vulkan",
        frames=1,
        timeout=15.0,
        activity=None,
        wait_trigger=False,
        trigger_delay_ms=0,
        options=None,
        cancel_event=None,
        manual_trigger=False,
    ):
        """Capture one Android Vulkan/GLES frame using the selected target app.

        The device serial is resolved from ``device`` and the launchable
        activity is resolved from ``package`` unless explicitly supplied. With
        ``manual_trigger=True`` the app is restarted under the capture layer
        and the method waits until :meth:`gpu_trigger_android_capture` is called,
        so the user can enter the desired scene before capturing that frame.
        """
        action = "gpu_capture"
        opts = dict(options or {})
        started_at = time.time()
        output_root = None
        platform_value = ""
        device_text = "" if device is None else str(device)
        package_text = "" if package is None else str(package)
        capture_device_id = None
        capture_attempted = False
        relaunch_needed = False
        manual_session = None
        try:
            platform = _validate_platform(platform)
            platform_value = platform
            if platform != Platform.Android:
                raise ValueError(
                    "Android GPU capture only supports Android targets"
                )
            device = _validate_device(device)
            package = _validate_package(package, platform)
            api_requested = str(api or "vulkan").strip().lower()
            if api_requested not in ("auto", "vulkan", "gles"):
                raise ValueError(
                    "unsupported Android GPU API {!r} "
                    "(supported: auto, vulkan, gles)".format(api)
                )
            if isinstance(frames, bool):
                raise ValueError(
                    "frames must be an integer between 1 and 1000"
                )
            try:
                frames_value = int(frames)
            except (TypeError, ValueError):
                raise ValueError(
                    "frames must be an integer between 1 and 1000"
                ) from None
            if frames_value < 1 or frames_value > 1000:
                raise ValueError(
                    "frames must be an integer between 1 and 1000"
                )
            try:
                timeout_value = float(timeout)
            except (TypeError, ValueError):
                raise ValueError("timeout must be a number") from None
            if not (timeout_value > 0):
                raise ValueError("timeout must be a positive number")
            if isinstance(trigger_delay_ms, bool):
                raise ValueError("trigger_delay_ms must be an integer")
            try:
                delay_value = int(trigger_delay_ms)
            except (TypeError, ValueError):
                raise ValueError("trigger_delay_ms must be an integer") from None
            if delay_value < -1:
                raise ValueError("trigger_delay_ms must be >= -1")
            if not isinstance(wait_trigger, bool):
                raise ValueError("wait_trigger must be a boolean")
            if not isinstance(manual_trigger, bool):
                raise ValueError("manual_trigger must be a boolean")
            if manual_trigger:
                wait_trigger = True
                delay_value = -1

            requested_scene = None
            if opts.get("scene") is not None:
                requested_scene = str(opts["scene"])
                resolve_scene_dir(self._report_dir(), requested_scene)

            device_id = self._resolve_device_id(device, platform)
            capture_device_id = device_id
            if activity is not None and str(activity).strip():
                activity_value = self._normalize_android_activity(activity)
            else:
                activity_value = self.resolve_activity(
                    platform, device, package
                )
            if not activity_value:
                raise RuntimeError(
                    "no launchable activity found for {}".format(package)
                )

            adb_option = opts.get("adb")
            api_value, api_source, api_correction_from = (
                self._resolve_android_gpu_api(
                    device_id, package, api_requested, adb_option
                )
            )

            from perfcattle.gpu.android_controller import (
                android_layer_apk_path,
            )

            try:
                layer_apk = android_layer_apk_path(
                    api_value, explicit=opts.get("layer_apk")
                )
            except FileNotFoundError as exc:
                raise RuntimeError(str(exc)) from exc

            output_root = tempfile.mkdtemp(prefix="perfcattle-gpu-android-")
            controller = self._get_android_gpu_controller(
                api_value, adb=adb_option
            )
            self._publish(
                "capture_progress",
                {
                    "scope": "gpu",
                    "phase": "started",
                    "action": action,
                    "platform": Platform.Android,
                    "device": device,
                    "device_id": device_id,
                    "package": package,
                    "activity": activity_value,
                    "api": api_value,
                    "api_requested": api_requested,
                    "api_source": api_source,
                    "api_correction_from": api_correction_from,
                    "frames": frames_value,
                    "wait_trigger": bool(wait_trigger),
                    "trigger_delay_ms": delay_value,
                    "manual_trigger": bool(manual_trigger),
                    "output_dir": output_root,
                    "timestamp": time.time(),
                },
            )
            capture_kwargs = {
                "activity": activity_value,
                "api": api_value,
                "wait_trigger": bool(wait_trigger),
                "trigger_delay_ms": delay_value,
                "gpu_timing": bool(opts.get("gpu_timing", False)),
            }
            if manual_trigger:
                manual_session = {
                    "controller": controller,
                    "device_id": device_id,
                    "package": package,
                    "api": api_value,
                    "armed": False,
                    "triggered": False,
                    "cancel_event": cancel_event,
                    "frames": frames_value,
                    "frame_counters": None,
                    "counters_handle": None,
                }
                with self._lock:
                    self._android_gpu_session = manual_session

                def on_stage(stage, _session=manual_session):
                    if stage != "launched":
                        return
                    with self._lock:
                        if self._android_gpu_session is not _session:
                            return
                        _session["armed"] = True
                    self._publish(
                        "capture_progress",
                        {
                            "scope": "gpu",
                            "phase": "armed",
                            "action": action,
                            "platform": Platform.Android,
                            "device": device,
                            "device_id": device_id,
                            "package": package,
                            "activity": activity_value,
                            "api": api_value,
                            "api_requested": api_requested,
                            "api_source": api_source,
                            "api_correction_from": api_correction_from,
                            "frames": frames_value,
                            "timestamp": time.time(),
                        },
                    )

                trigger_event = threading.Event()
                manual_session["trigger_event"] = trigger_event
                capture_kwargs["on_stage"] = on_stage
                capture_kwargs["trigger_event"] = trigger_event
                capture_kwargs["post_trigger_timeout"] = 20.0
            app_apk = opts.get("app_apk")
            if app_apk is not None:
                capture_kwargs["app_apk"] = app_apk
            if cancel_event is not None:
                capture_kwargs["cancel_event"] = cancel_event
            # Sample Adreno hardware counters around the capture window so the
            # archived capture carries per-frame GPU data (SP/RB/TP/L2) next to
            # the API event trace. Best-effort: unsupported devices skip it.
            frame_counters = None
            counters_handle = None
            try:
                from perfcattle.gpu.frame_counters import (
                    create_frame_gpu_counters,
                )

                frame_counters = create_frame_gpu_counters(
                    device_id, platform=Platform.Android
                )
                if manual_trigger:
                    # The capture window spans the trigger moment, not the
                    # whole armed wait: stash the sampler in the session so
                    # gpu_trigger_android_capture samples right before firing.
                    if not frame_counters.prepare():
                        logger.debug(
                            "frame GPU counters unavailable: %s",
                            frame_counters.unavailable_reason(),
                        )
                        frame_counters = None
                    elif manual_session is not None:
                        manual_session["frame_counters"] = frame_counters
                else:
                    counters_handle = frame_counters.sample_window(
                        frames_value
                    )
                    if counters_handle is None:
                        logger.debug(
                            "frame GPU counters unavailable: %s",
                            frame_counters.unavailable_reason(),
                        )
                        frame_counters = None
            except Exception as exc:
                logger.debug("frame GPU counters unavailable: %s", exc)
                frame_counters = None
            capture_attempted = True
            result = controller.capture(
                device_id,
                package,
                layer_apk,
                output_root,
                frames=frames_value,
                timeout=timeout_value,
                **capture_kwargs,
            )
            frame_counter_values = None
            finish_counters = None
            finish_handle = None
            if manual_session is not None:
                finish_counters = manual_session.get("frame_counters")
                finish_handle = manual_session.get("counters_handle")
            elif frame_counters is not None:
                finish_counters = frame_counters
                finish_handle = counters_handle
            if finish_counters is not None and finish_handle is not None:
                try:
                    frame_counter_values = finish_counters.finish_window(
                        finish_handle
                    )
                except Exception as exc:
                    logger.debug("frame GPU counters read failed: %s", exc)
                    frame_counter_values = None
            cleanup_info = getattr(result, "cleanup", None)
            if isinstance(cleanup_info, dict):
                relaunch_needed = (
                    cleanup_info.get("force_stopped", True) is not False
                )
            else:
                relaunch_needed = True
            if getattr(result, "triggered", False):
                self._publish(
                    "capture_progress",
                    {
                        "scope": "gpu",
                        "phase": "triggered",
                        "action": action,
                        "platform": Platform.Android,
                        "package": package,
                        "api": api_value,
                        "frames": frames_value,
                        "timestamp": time.time(),
                    },
                )
            capture = self._gpu_capture_from_android_result(
                result,
                output_root,
                package=package,
                device=device,
                activity=activity_value,
                api=api_value,
                started_at=started_at,
            )
            if capture.complete:
                validation_errors = []
                try:
                    validation_errors = validate_capture_files(
                        capture.capture_dir
                    )
                except Exception as exc:
                    validation_errors = [str(exc)]
                if validation_errors:
                    _mark_gpu_capture_unverified(
                        capture,
                        "capture validation failed: {}".format(
                            "; ".join(validation_errors)
                        ),
                    )
            if capture.complete and getattr(capture, "replay", None) is None:
                try:
                    replay_document = self._get_gpu_controller().replay_json(
                        capture.capture_dir
                    )
                except Exception as exc:
                    self._publish_gpu_error_unless_emitted(
                        "gpu_replay",
                        exc,
                        capture_dir=str(getattr(capture, "capture_dir", "")),
                    )
                    _mark_gpu_capture_replay_failed(
                        capture, "replay export failed: {}".format(exc)
                    )
                else:
                    capture.replay = replay_document
            archive_opts = dict(opts)
            archive_opts.update(
                {
                    "platform": Platform.Android,
                    "app": opts.get("app") or package,
                    "devices": opts.get("devices") or device,
                    "device": device,
                    "gpu_package": package,
                    "gpu_activity": activity_value,
                    "attach_last_report": opts.get("attach_last_report", True),
                }
            )
            if isinstance(frame_counter_values, dict) and frame_counter_values:
                archive_opts["frame_gpu_counters"] = frame_counter_values
            try:
                entry = self._archive_gpu_capture(
                    capture,
                    exe=package,
                    args=activity_value,
                    options=archive_opts,
                    scene_name=requested_scene,
                )
            except Exception as exc:
                self._publish(
                    "capture_progress",
                    {
                        "scope": "gpu",
                        "phase": "failed",
                        "action": action,
                        "error": str(exc),
                        "package": package,
                        "scene": requested_scene or "",
                        "timestamp": time.time(),
                    },
                )
                self._publish(
                    "error",
                    {
                        "scope": "gpu",
                        "action": "gpu_archive",
                        "message": str(exc),
                        "error": str(exc),
                        "exception": type(exc).__name__,
                        "timestamp": time.time(),
                    },
                )
                try:
                    setattr(exc, "_perfcattle_gpu_event_emitted", True)
                except Exception:
                    pass
                raise
            if (
                isinstance(entry, dict)
                and entry.get("complete") is False
                and getattr(capture, "complete", False)
            ):
                _mark_gpu_capture_unverified(
                    capture, "archived GPU capture did not verify as complete"
                )
            self._publish(
                "capture_progress",
                {
                    "scope": "gpu",
                    "phase": "archived",
                    "action": action,
                    "platform": Platform.Android,
                    "scene": capture.scene,
                    "name": capture.name,
                    "archive_dir": capture.archive_dir,
                    "manifest_path": os.path.join(
                        self._report_dir(),
                        capture.scene,
                        "gpu",
                        MANIFEST_FILENAME,
                    ),
                    "complete": bool(getattr(capture, "complete", False)),
                    "api": getattr(capture, "api", ""),
                    "summary": getattr(capture, "summary", {}),
                    "capture": capture,
                    "timestamp": time.time(),
                },
            )
            return capture
        except BaseException as exc:
            if capture_attempted and not relaunch_needed:
                cleanup_info = getattr(exc, "cleanup", None)
                if isinstance(cleanup_info, dict):
                    relaunch_needed = cleanup_info.get("force_stopped") is True
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if getattr(exc, "_perfcattle_gpu_event_emitted", False):
                raise
            self._publish(
                "capture_progress",
                {
                    "scope": "gpu",
                    "phase": "failed",
                    "action": action,
                    "platform": platform_value,
                    "device": device_text,
                    "package": package_text,
                    "error": str(exc),
                    "timestamp": time.time(),
                },
            )
            self._publish_gpu_error_unless_emitted(
                action, exc, device=device_text, package=package_text
            )
            raise
        finally:
            if output_root:
                shutil.rmtree(output_root, ignore_errors=True)
            if manual_session is not None:
                with self._lock:
                    if self._android_gpu_session is manual_session:
                        self._android_gpu_session = None
            if (
                capture_attempted
                and relaunch_needed
                and capture_device_id
                and package_text
            ):
                relaunch = opts.get("relaunch", True)
                if isinstance(relaunch, str):
                    relaunch = relaunch.strip().lower() not in (
                        "0",
                        "false",
                        "no",
                        "off",
                    )
                if self._relaunch_android_target_after_gpu_capture(
                    capture_device_id,
                    package_text,
                    force=bool(relaunch),
                ):
                    self._publish(
                        "capture_progress",
                        {
                            "scope": "gpu",
                            "phase": "relaunched",
                            "action": action,
                            "package": package_text,
                            "timestamp": time.time(),
                        },
                    )

    def gpu_trigger_android_capture(self):
        """Trigger the frame capture after a manual Android GPU arm.

        Called after :meth:`gpu_capture_android_frame` with
        ``manual_trigger=True`` reports the ``armed`` progress event. Sets
        ``debug.perfcattle.trigger=1``; the waiting capture call then pulls,
        validates and archives the current frame.
        """
        with self._lock:
            session = self._android_gpu_session
            if session is None:
                raise RuntimeError(
                    "no armed Android GPU capture session; arm GPU capture first"
                )
            if session.get("cancel_event") is not None and session[
                "cancel_event"
            ].is_set():
                raise RuntimeError("Android GPU capture was cancelled")
            if not session.get("armed"):
                raise RuntimeError(
                    "Android GPU capture is still restarting the app; wait until ready"
                )
            if session.get("triggered"):
                return {
                    "ok": True,
                    "already_triggered": True,
                    "serial": session.get("device_id", ""),
                }
            controller = session.get("controller")
            device_id = session.get("device_id", "")
            package = session.get("package", "")
            api_value = session.get("api", "")
            session["triggered"] = True
        action = "gpu_capture"
        try:
            result = controller.trigger(device_id)
        except Exception as exc:
            with self._lock:
                if self._android_gpu_session is session:
                    session["triggered"] = False
            self._publish_gpu_error_unless_emitted(
                action, exc, device=str(device_id), package=str(package)
            )
            raise
        frame_counters = session.get("frame_counters")
        counters_handle = None
        if frame_counters is not None:
            try:
                counters_handle = frame_counters.sample_window(
                    int(session.get("frames", 1) or 1)
                )
            except Exception:
                counters_handle = None
            with self._lock:
                if self._android_gpu_session is session:
                    session["counters_handle"] = counters_handle
        trigger_event = session.get("trigger_event")
        if trigger_event is not None:
            try:
                trigger_event.set()
            except Exception:
                pass
        self._publish(
            "capture_progress",
            {
                "scope": "gpu",
                "phase": "triggering",
                "action": action,
                "platform": Platform.Android,
                "device": device_id,
                "package": package,
                "api": api_value,
                "timestamp": time.time(),
            },
        )
        return result

    # -------------------------------------------- strict unified capture

    def _unified_android_scene(
        self, requested_scene, opts, package, device, activity
    ):
        report_dir = self._report_dir()
        if requested_scene:
            return requested_scene
        with self._lock:
            if self._state == _STATE_RUNNING and self._session_info is not None:
                active = getattr(self._session_info, "scene", None)
                if active:
                    try:
                        resolve_scene_dir(report_dir, str(active))
                        return str(active)
                    except ValueError:
                        pass
            last_report = self._last_report
            if (
                last_report is not None
                and getattr(last_report, "scene", None)
                and opts.get("attach_last_report", True)
            ):
                try:
                    resolve_scene_dir(report_dir, str(last_report.scene))
                    return str(last_report.scene)
                except ValueError:
                    pass
        options = dict(opts)
        options.update(
            {
                "platform": Platform.Android,
                "app": opts.get("app") or package,
                "devices": opts.get("devices") or device,
                "device": device,
                "gpu_package": package,
                "gpu_activity": activity,
                "scene_prefix": "unified",
                "model": "unified",
            }
        )
        return self._create_standalone_gpu_scene(package, options)

    def unified_trigger_android_capture(self):
        """Trigger the armed strict unified capture for the current screen."""
        with self._lock:
            session = self._android_unified_session
            if session is None:
                raise RuntimeError(
                    "no armed Android unified capture session; arm unified capture first"
                )
            cancel_event = session.get("cancel_event")
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Android unified capture was cancelled")
            if not session.get("armed"):
                raise RuntimeError(
                    "Android unified capture is still restarting the app; wait until ready"
                )
            if session.get("user_triggered"):
                return {
                    "ok": True,
                    "already_triggered": True,
                    "serial": session.get("device_id", ""),
                }
            session["user_triggered"] = True
            event = session.get("user_trigger_event")
        if event is not None:
            event.set()
        return {
            "ok": True,
            "triggered": True,
            "serial": session.get("device_id", ""),
        }

    def unified_android_frame_capture(
        self,
        platform,
        device,
        package,
        api="auto",
        timeout=30.0,
        activity=None,
        options=None,
        cancel_event=None,
        frame_debugger_timeout=10.0,
    ):
        """Arm and run one strict single-frame unified capture on Android.

        The call arms the GPU layer (restarting the app under it), publishes
        ``armed``, then blocks until :meth:`unified_trigger_android_capture`
        is called. After the trigger it runs the strict helper pause/step +
        GPU + FrameDebugger transaction. A ``perfcattle-unified-frame`` index
        is only archived when every same-frame check passes.
        """
        action = "unified_capture"
        opts = dict(options or {})
        platform_value = ""
        device_text = "" if device is None else str(device)
        package_text = "" if package is None else str(package)
        capture_device_id = None
        api_value = ""
        api_source = ""
        api_correction_from = ""
        activity_value = ""
        output_root = None
        controller = None
        gpu_thread = None
        session = None
        token = uuid.uuid4().hex
        effective_cancel = (
            cancel_event if cancel_event is not None else threading.Event()
        )
        capture_attempted = False
        try:
            platform = _validate_platform(platform)
            platform_value = platform
            if platform != Platform.Android:
                raise ValueError(
                    "Unified frame capture only supports Android targets"
                )
            device = _validate_device(device)
            package = _validate_package(package, platform)
            api_requested = str(api or "auto").strip().lower()
            if api_requested not in ("auto", "vulkan", "gles"):
                raise ValueError(
                    "unsupported Android GPU API {!r} "
                    "(supported: auto, vulkan, gles)".format(api)
                )
            try:
                timeout_value = float(timeout)
            except (TypeError, ValueError):
                raise ValueError("timeout must be a number") from None
            if not (timeout_value > 0):
                raise ValueError("timeout must be a positive number")
            try:
                frame_timeout_value = float(frame_debugger_timeout)
            except (TypeError, ValueError):
                raise ValueError(
                    "frame_debugger_timeout must be a number"
                ) from None
            if not (frame_timeout_value > 0):
                raise ValueError(
                    "frame_debugger_timeout must be a positive number"
                )

            requested_scene = None
            if opts.get("scene") is not None:
                requested_scene = str(opts["scene"])
                resolve_scene_dir(self._report_dir(), requested_scene)

            device_id = self._resolve_device_id(device, platform)
            capture_device_id = device_id
            if activity is not None and str(activity).strip():
                activity_value = self._normalize_android_activity(activity)
            else:
                activity_value = self.resolve_activity(
                    platform, device, package
                )
            if not activity_value:
                raise RuntimeError(
                    "no launchable activity found for {}".format(package)
                )

            adb_option = opts.get("adb")
            api_value, api_source, api_correction_from = (
                self._resolve_android_gpu_api(
                    device_id, package, api_requested, adb_option
                )
            )

            from perfcattle.gpu.android_controller import (
                android_layer_apk_path,
            )

            try:
                layer_apk = android_layer_apk_path(
                    api_value, explicit=opts.get("layer_apk")
                )
            except FileNotFoundError as exc:
                raise RuntimeError(str(exc)) from exc

            output_root = tempfile.mkdtemp(
                prefix="perfcattle-unified-android-"
            )
            controller = self._get_android_gpu_controller(
                api_value, adb=adb_option
            )
            gpu_trigger_event = threading.Event()
            user_trigger_event = threading.Event()
            worker_done = threading.Event()
            session = {
                "controller": controller,
                "device_id": device_id,
                "package": package,
                "api": api_value,
                "activity": activity_value,
                "armed": False,
                "user_triggered": False,
                "gpu_triggered": False,
                "trigger_event": gpu_trigger_event,
                "user_trigger_event": user_trigger_event,
                "cancel_event": effective_cancel,
                "worker_done": worker_done,
                "worker_result": None,
                "worker_error": None,
                "unity_result": None,
                "gpu_result": None,
                "token": token,
            }
            with self._lock:
                self._android_unified_session = session

            self._publish(
                "capture_progress",
                {
                    "scope": "unified",
                    "phase": "started",
                    "action": action,
                    "platform": Platform.Android,
                    "device": device,
                    "device_id": device_id,
                    "package": package,
                    "activity": activity_value,
                    "api": api_value,
                    "api_requested": api_requested,
                    "api_source": api_source,
                    "api_correction_from": api_correction_from,
                    "frames": 1,
                    "mode": "auto",
                    "capture_token": token,
                    "output_dir": output_root,
                    "timestamp": time.time(),
                },
            )

            def on_gpu_stage(stage, _session=session):
                if stage != "launched":
                    return
                with self._lock:
                    if self._android_unified_session is not _session:
                        return
                    _session["armed"] = True
                helper_status = {"available": False, "reason": ""}
                checker = getattr(self.unity, "strict_helper_status", None)
                if callable(checker):
                    try:
                        helper_status = checker()
                    except Exception as exc:
                        helper_status = {
                            "available": False,
                            "reason": str(exc),
                        }
                self._publish(
                    "capture_progress",
                    {
                        "scope": "unified",
                        "phase": "armed",
                        "action": action,
                        "platform": Platform.Android,
                        "device": device,
                        "device_id": device_id,
                        "package": package,
                        "activity": activity_value,
                        "api": api_value,
                        "api_requested": api_requested,
                        "api_source": api_source,
                        "api_correction_from": api_correction_from,
                        "frames": 1,
                        "capture_token": token,
                        "helper_available": bool(
                            helper_status.get("available")
                            if isinstance(helper_status, dict)
                            else False
                        ),
                        "helper_reason": (
                            helper_status.get("reason")
                            if isinstance(helper_status, dict)
                            else ""
                        ),
                        "timestamp": time.time(),
                    },
                )

            # The controller's overall deadline starts when the app is
            # launched, before the user clicks "capture current frame".
            # Keep a generous arm window (same as the standalone Android GPU
            # flow) and enforce the capture timeout only after the trigger.
            arm_grace_seconds = 300.0
            post_trigger_timeout = max(10.0, timeout_value)
            controller_timeout = arm_grace_seconds + post_trigger_timeout

            def gpu_worker():
                try:
                    kwargs = {
                        "activity": activity_value,
                        "api": api_value,
                        "wait_trigger": True,
                        "trigger_delay_ms": -1,
                        "gpu_timing": bool(opts.get("gpu_timing", False)),
                        "on_stage": on_gpu_stage,
                        "trigger_event": gpu_trigger_event,
                        "post_trigger_timeout": post_trigger_timeout,
                        "cancel_event": effective_cancel,
                        "defer_cleanup": True,
                    }
                    if opts.get("app_apk") is not None:
                        kwargs["app_apk"] = opts.get("app_apk")
                    if opts.get("remote_dir") is not None:
                        kwargs["remote_dir"] = opts.get("remote_dir")
                    capture_result = controller.capture(
                        device_id,
                        package,
                        layer_apk,
                        output_root,
                        frames=1,
                        timeout=controller_timeout,
                        **kwargs,
                    )
                    session["worker_result"] = capture_result
                except BaseException as exc:
                    session["worker_error"] = exc
                finally:
                    worker_done.set()

            capture_attempted = True
            gpu_thread = threading.Thread(
                target=gpu_worker, name="unified-gpu-arm", daemon=True
            )
            gpu_thread.start()

            # 1. Wait for the GPU layer to launch (arm) the target app.
            while not session["armed"]:
                if worker_done.wait(0.05):
                    break
                if effective_cancel.is_set():
                    break
            if effective_cancel.is_set():
                raise UnifiedCaptureError(
                    "Android unified capture cancelled",
                    code="capture_cancelled",
                    stage="arm",
                )
            if not session["armed"]:
                worker_error = session.get("worker_error")
                if worker_error is not None:
                    raise worker_error
                raise UnifiedCaptureError(
                    "GPU layer did not arm the target app",
                    code="gpu_arm_failed",
                    stage="arm",
                )

            # 2. Wait for the user to enter the target scene and trigger.
            while not session["user_trigger_event"].wait(0.05):
                if effective_cancel.is_set():
                    raise UnifiedCaptureError(
                        "Android unified capture cancelled",
                        code="capture_cancelled",
                        stage="armed",
                    )
                if worker_done.is_set():
                    worker_error = session.get("worker_error")
                    if worker_error is not None:
                        raise worker_error
                    raise UnifiedCaptureError(
                        "GPU capture ended before trigger",
                        code="gpu_arm_failed",
                        stage="armed",
                    )

            self._publish(
                "capture_progress",
                {
                    "scope": "unified",
                    "phase": "triggering",
                    "action": action,
                    "platform": Platform.Android,
                    "device": device,
                    "package": package,
                    "api": api_value,
                    "capture_token": token,
                    "timestamp": time.time(),
                },
            )

            frame_counters = None
            counters_handle = None
            try:
                from perfcattle.gpu.frame_counters import (
                    create_frame_gpu_counters,
                )

                frame_counters = create_frame_gpu_counters(
                    device_id, platform=Platform.Android
                )
                if frame_counters.prepare():
                    counters_handle = frame_counters.sample_window(1)
                else:
                    frame_counters = None
            except Exception as exc:
                logger.debug("unified frame GPU counters unavailable: %s", exc)
                frame_counters = None

            gpu_adapter = _UnifiedGpuAdapter(
                controller, session, device_id, gpu_trigger_event,
                effective_cancel,
            )

            def on_unified_stage(stage):
                self._publish(
                    "capture_progress",
                    {
                        "scope": "unified",
                        "phase": stage,
                        "action": action,
                        "platform": Platform.Android,
                        "package": package,
                        "capture_token": token,
                        "timestamp": time.time(),
                    },
                )

            capture_wait_timeout = post_trigger_timeout + 60.0

            def _run_normal_unified(reason_text):
                normal_unity = _UnifiedUnityAdapter(
                    self.unity,
                    session,
                    token,
                    effective_cancel,
                    manage_pause=True,
                )
                normal_coordinator = NormalUnifiedCapture(
                    normal_unity, gpu_adapter, token_factory=lambda: token
                )
                return normal_coordinator.run(
                    timeout=capture_wait_timeout,
                    frame_debugger_timeout=frame_timeout_value,
                    on_stage=on_unified_stage,
                    reason=reason_text,
                )

            def _publish_fallback_normal(code, reason_text, helper_reason=""):
                self._publish(
                    "capture_progress",
                    {
                        "scope": "unified",
                        "phase": "fallback_normal",
                        "action": action,
                        "platform": Platform.Android,
                        "package": package,
                        "capture_token": token,
                        "code": code,
                        "reason": reason_text,
                        "helper_reason": helper_reason,
                        "timestamp": time.time(),
                    },
                )

            # Decide strict vs normal at trigger time, after the app restarted
            # and Unity reconnected. Without a usable Helper the capture falls
            # back to normal unified capture instead of failing after restart.
            helper_status = {"available": False, "reason": ""}
            checker = getattr(self.unity, "strict_helper_status", None)
            if callable(checker):
                try:
                    helper_status = checker()
                except Exception as exc:
                    helper_status = {"available": False, "reason": str(exc)}
            if not isinstance(helper_status, dict):
                helper_status = {"available": bool(helper_status), "reason": ""}
            helper_reason = str(helper_status.get("reason") or "")
            helper_available = bool(helper_status.get("available"))

            if helper_available:
                unity_adapter = _UnifiedUnityAdapter(
                    self.unity,
                    session,
                    token,
                    effective_cancel,
                    manage_pause=False,
                )
                coordinator = StrictUnifiedCapture(
                    unity_adapter,
                    gpu_adapter,
                    token_factory=lambda: token,
                )
                try:
                    result = coordinator.run(
                        timeout=capture_wait_timeout,
                        helper_timeout=15.0,
                        frame_debugger_timeout=frame_timeout_value,
                        on_stage=on_unified_stage,
                    )
                except UnifiedCaptureError as strict_exc:
                    fallback_stages = (
                        "validating",
                        "unity_paused",
                        "frame_step_started",
                        "frame_step_confirmed",
                    )
                    if (
                        session.get("gpu_triggered")
                        or strict_exc.stage not in fallback_stages
                    ):
                        raise
                    fallback_reason = (
                        "Unity Helper strict transaction could not start "
                        "({}: {}); fell back to normal unified capture".format(
                            strict_exc.code, str(strict_exc)
                        )
                    )
                    _publish_fallback_normal(
                        strict_exc.code, fallback_reason, helper_reason
                    )
                    session["mode"] = "normal_trigger_window"
                    result = _run_normal_unified(fallback_reason)
            else:
                fallback_reason = (
                    "PerfCattle Unity Helper is unavailable"
                    + (": {}".format(helper_reason) if helper_reason else "")
                    + "; using normal unified capture, same-frame identity is not proven"
                )
                _publish_fallback_normal(
                    "helper_unavailable", fallback_reason, helper_reason
                )
                session["mode"] = "normal_trigger_window"
                result = _run_normal_unified(fallback_reason)

            frame_counter_values = None
            if frame_counters is not None and counters_handle is not None:
                try:
                    frame_counter_values = frame_counters.finish_window(
                        counters_handle
                    )
                except Exception as exc:
                    logger.debug(
                        "unified frame GPU counters read failed: %s", exc
                    )

            if gpu_thread is not None:
                gpu_thread.join(5.0)
            capture = session.get("gpu_result") or session.get(
                "worker_result"
            )
            if capture is None:
                raise UnifiedCaptureError(
                    "GPU capture result was lost",
                    code="gpu_capture_missing",
                    stage="gpu_captured",
                )
            if getattr(capture, "complete", False):
                validation_errors = []
                try:
                    validation_errors = validate_capture_files(
                        capture.capture_dir
                    )
                except Exception as exc:
                    validation_errors = [str(exc)]
                if validation_errors:
                    raise UnifiedCaptureError(
                        "GPU capture validation failed: "
                        + "; ".join(validation_errors),
                        code="gpu_capture_invalid",
                        stage="validate_gpu",
                    )
            else:
                raise UnifiedCaptureError(
                    "GPU capture is incomplete",
                    code="gpu_capture_incomplete",
                    stage="validate_gpu",
                )
            if getattr(capture, "replay", None) is None:
                try:
                    capture.replay = self._get_gpu_controller().replay_json(
                        capture.capture_dir
                    )
                except Exception as exc:
                    logger.warning(
                        "unified capture replay export failed: %s", exc
                    )

            scene = self._unified_android_scene(
                requested_scene, opts, package, device, activity_value
            )
            scene_dir = resolve_scene_dir(self._report_dir(), scene)
            archive_opts = dict(opts)
            archive_opts.update(
                {
                    "platform": Platform.Android,
                    "app": opts.get("app") or package,
                    "devices": opts.get("devices") or device,
                    "device": device,
                    "gpu_package": package,
                    "gpu_activity": activity_value,
                    "attach_last_report": opts.get(
                        "attach_last_report", True
                    ),
                }
            )
            if (
                isinstance(frame_counter_values, dict)
                and frame_counter_values
            ):
                archive_opts["frame_gpu_counters"] = frame_counter_values
            gpu_entry = self._archive_gpu_capture(
                capture,
                exe=package,
                args=activity_value,
                options=archive_opts,
                scene_name=scene,
                name="unified_frame_{}".format(token),
            )
            unity_result = (
                (result.get("unity") or {}).get("result")
                or session.get("unity_result")
                or {}
            )
            entry = archive_unified_frame(
                scene_dir,
                capture_token=token,
                unity_result=unity_result,
                gpu_entry=gpu_entry,
                sync=result["sync"],
                api=api_value,
                package=package,
                device=device,
            )
            unified_result = {
                "status": 1,
                "format": UNIFIED_FRAME_FORMAT,
                "name": entry["name"],
                "path": entry["path"],
                "scene": scene,
                "archive_dir": os.path.join(scene_dir, "unified"),
                "capture_token": token,
                "platform": Platform.Android,
                "api": api_value,
                "package": package,
                "device": device,
                "sync": result["sync"],
                "mode": (result.get("sync") or {}).get("mode", ""),
                "unity": (result.get("unity") or {}).get("summary") or {},
                "gpu": (result.get("gpu") or {}).get("summary") or {},
                "stages": result.get("stages") or [],
                "created_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.localtime()
                ),
            }
            self._publish(
                "capture_progress",
                {
                    "scope": "unified",
                    "phase": "archived",
                    "action": action,
                    "platform": Platform.Android,
                    "device": device,
                    "package": package,
                    "scene": scene,
                    "name": entry["name"],
                    "archive_dir": unified_result["archive_dir"],
                    "capture_token": token,
                    "sync": result["sync"],
                    "result": unified_result,
                    "timestamp": time.time(),
                },
            )
            return unified_result
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if session is None and not isinstance(exc, UnifiedCaptureError):
                # Input/target resolution validation failed before any capture
                # session existed (for example unsupported platform).
                raise
            error = (
                exc
                if isinstance(exc, UnifiedCaptureError)
                else UnifiedCaptureError(
                    str(exc),
                    code="strict_capture_failed",
                    stage="",
                    details={"exception": type(exc).__name__},
                )
            )
            if session is not None:
                if not session.get("gpu_triggered"):
                    try:
                        if controller is not None and capture_device_id:
                            controller.cancel(capture_device_id)
                    except Exception:
                        pass
                    effective_cancel.set()
                if gpu_thread is not None and gpu_thread.is_alive():
                    gpu_thread.join(15.0)
                artifacts = {}
                unity_result = session.get("unity_result")
                if isinstance(unity_result, dict):
                    for key in ("file", "json_file"):
                        if unity_result.get(key):
                            artifacts["unity_{}".format(key)] = (
                                unity_result.get(key)
                            )
                gpu_result = session.get("gpu_result") or session.get(
                    "worker_result"
                )
                gpu_dir = (
                    getattr(gpu_result, "capture_dir", "")
                    if gpu_result is not None
                    else ""
                )
                if gpu_dir and os.path.isdir(gpu_dir):
                    diag_dir = os.path.join(
                        self._report_dir(), "unified_failures", token, "gpu"
                    )
                    try:
                        os.makedirs(diag_dir, exist_ok=True)
                        for filename in os.listdir(gpu_dir):
                            src = os.path.join(gpu_dir, filename)
                            if os.path.isfile(src) and not os.path.islink(
                                src
                            ):
                                shutil.copy2(
                                    src, os.path.join(diag_dir, filename)
                                )
                        artifacts["gpu_capture_dir"] = diag_dir
                    except Exception as copy_exc:
                        logger.warning(
                            "failed to preserve unified GPU artifacts: %s",
                            copy_exc,
                        )
                failure_payload = {
                    "format": "perfcattle-unified-failure",
                    "code": error.code,
                    "stage": error.stage or "strict_capture_failed",
                    "message": str(error),
                    "details": dict(error.details),
                    "platform": Platform.Android,
                    "device": device_text,
                    "package": package_text,
                    "api": api_value,
                }
                expected_failure_file = os.path.join(
                    self._report_dir(), "unified_failures", token, "failure.json"
                )
                failure_payload["details"]["failure_file"] = (
                    expected_failure_file
                )
                failure_file = ""
                try:
                    failure_file = write_failure_diagnostics(
                        self._report_dir(),
                        token,
                        failure_payload,
                        artifacts=artifacts,
                    )
                except Exception as write_exc:
                    logger.warning(
                        "failed to write unified failure diagnostics: %s",
                        write_exc,
                    )
                error.details["failure_file"] = failure_file
                self._publish(
                    "capture_progress",
                    {
                        "scope": "unified",
                        "phase": "failed",
                        "action": action,
                        "platform": platform_value,
                        "device": device_text,
                        "package": package_text,
                        "capture_token": token,
                        "code": error.code,
                        "stage": error.stage,
                        "error": str(error),
                        "failure_file": failure_file,
                        "timestamp": time.time(),
                    },
                )
            self._publish(
                "error",
                {
                    "scope": "unified",
                    "action": action,
                    "message": str(error),
                    "error": str(error),
                    "code": error.code,
                    "stage": error.stage,
                    "exception": type(exc).__name__,
                    "timestamp": time.time(),
                },
            )
            raise error
        finally:
            if session is not None:
                worker_result = session.get("worker_result")
                worker_error = session.get("worker_error")
                cleanup_info = (
                    getattr(worker_result, "cleanup", None)
                    if worker_result is not None
                    else None
                )
                if isinstance(cleanup_info, dict) and cleanup_info.get(
                    "deferred"
                ):
                    snapshot = (
                        getattr(worker_result, "snapshot", None)
                        or cleanup_info.get("snapshot")
                    )
                    try:
                        cleanup_result = controller.cleanup(
                            capture_device_id,
                            package_text,
                            snapshot=snapshot,
                            remote_dir=opts.get("remote_dir"),
                            api=api_value,
                            force_stop=True,
                        )
                    except Exception as exc:
                        cleanup_result = {
                            "ok": False,
                            "errors": [str(exc)],
                            "force_stopped": True,
                            "snapshot": snapshot,
                        }
                    worker_result.cleanup = cleanup_result
                    if not cleanup_result.get("ok", False):
                        warning = "Android GPU cleanup incomplete: " + "; ".join(
                            cleanup_result.get("errors", [])
                        )
                        if warning not in worker_result.warnings:
                            worker_result.warnings.append(warning)
                        logger.warning(warning)
                force_stopped = None
                if worker_result is not None and isinstance(
                    getattr(worker_result, "cleanup", None), dict
                ):
                    force_stopped = worker_result.cleanup.get(
                        "force_stopped", True
                    )
                elif worker_error is not None and isinstance(
                    getattr(worker_error, "cleanup", None), dict
                ):
                    force_stopped = worker_error.cleanup.get(
                        "force_stopped", True
                    )
                if capture_attempted and force_stopped is not False:
                    relaunch = opts.get("relaunch", True)
                    if isinstance(relaunch, str):
                        relaunch = relaunch.strip().lower() not in (
                            "0",
                            "false",
                            "no",
                            "off",
                        )
                    if self._relaunch_android_target_after_gpu_capture(
                        capture_device_id, package_text, force=bool(relaunch)
                    ):
                        self._publish(
                            "capture_progress",
                            {
                                "scope": "unified",
                                "phase": "relaunched",
                                "action": action,
                                "package": package_text,
                                "timestamp": time.time(),
                            },
                        )
            if output_root:
                shutil.rmtree(output_root, ignore_errors=True)
            if session is not None:
                with self._lock:
                    if self._android_unified_session is session:
                        self._android_unified_session = None

    def list_unified_captures(self):
        return list_unified_capture_rows(self._report_dir())

    def load_unified_capture(self, scene, name):
        scene_dir = resolve_scene_dir(self._report_dir(), scene)
        document = load_unified_frame(scene_dir, name)
        return {
            "scene": str(scene),
            "name": str(name),
            "path": os.path.join(scene_dir, "unified", name),
            "kind": "unified",
            "data": document,
            "report_dir": self._report_dir(),
        }

    def gpu_replay_json(self, capture_path):
        """Export a GPU capture directory to replay JSON via gpu_replay."""
        controller = self._get_gpu_controller()
        try:
            return controller.replay_json(capture_path)
        except Exception as exc:
            self._publish_gpu_error_unless_emitted(
                "gpu_replay", exc, capture_path=str(capture_path)
            )
            raise

    def gpu_shutdown(self):
        """Stop active GPU sessions and release native resources. Idempotent."""
        with self._lock:
            controller = self._gpu_controller
            if controller is None or self._gpu_shutdown_done:
                return None
            self._gpu_shutdown_done = True
        try:
            return controller.shutdown()
        except Exception as exc:
            logger.warning("GPU controller shutdown failed: %s", exc)
            return None

    def _create_standalone_gpu_scene(self, exe, options):
        report_dir = self._report_dir()
        os.makedirs(report_dir, exist_ok=True)
        ctime = time.strftime("%Y-%m-%d-%H-%M-%S", time.localtime())
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        options = options if isinstance(options, dict) else {}
        scene_prefix = str(options.get("scene_prefix") or "gpu")
        model = str(options.get("model") or "gpu")
        base = "{}_{}".format(scene_prefix, stamp)
        scene = base
        counter = 2
        while True:
            path = os.path.join(report_dir, scene)
            if not os.path.exists(path) and not os.path.islink(path):
                break
            scene = "{}_{}".format(base, counter)
            counter += 1
        os.mkdir(path)
        platform = str(options.get("platform") or Platform.Windows)
        app = options.get("app") or os.path.basename(str(exe or "")) or "gpu"
        devices = (
            options.get("devices")
            or options.get("device")
            or ("local" if platform == Platform.Windows else "")
        )
        result = {
            "app": str(app),
            "icon": "",
            "platform": platform,
            "model": model,
            "devices": str(devices),
            "ctime": ctime,
            "video": 0,
            "cores": 0,
            "gpu_exe": str(exe or ""),
        }
        for key in ("gpu_package", "gpu_activity"):
            value = options.get(key)
            if value:
                result[key] = str(value)
        result_path = os.path.join(path, "result.json")
        temp_path = result_path + ".tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as fp:
                json.dump(result, fp, ensure_ascii=False)
                fp.flush()
                try:
                    os.fsync(fp.fileno())
                except OSError:
                    pass
            os.replace(temp_path, result_path)
        except Exception:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
            shutil.rmtree(path, ignore_errors=True)
            raise
        return scene

    def _archive_gpu_capture(
        self,
        capture,
        *,
        exe=None,
        args=None,
        options=None,
        scene_name=None,
        name=None,
    ):
        report_dir = self._report_dir()
        options = options if isinstance(options, dict) else {}
        with self._lock:
            if scene_name is None:
                if self._state == _STATE_RUNNING:
                    active_scene = None
                    session_info = self._session_info
                    if session_info is not None:
                        active_scene = getattr(session_info, "scene", None)
                    if active_scene:
                        try:
                            resolve_scene_dir(report_dir, str(active_scene))
                            scene_name = str(active_scene)
                        except ValueError:
                            scene_name = None
                    if scene_name is None:
                        scene_name = self._create_standalone_gpu_scene(exe, options)
                        if scene_name not in self._pending_gpu_scenes:
                            self._pending_gpu_scenes.append(scene_name)
                else:
                    candidate = None
                    last_report = self._last_report
                    if (
                        last_report is not None
                        and getattr(last_report, "scene", None)
                        and options.get("attach_last_report", True)
                    ):
                        candidate = last_report.scene
                    if candidate is None:
                        session_info = self._session_info
                        if session_info is not None:
                            candidate = getattr(session_info, "scene", None)
                    if candidate:
                        try:
                            resolve_scene_dir(report_dir, str(candidate))
                            scene_name = str(candidate)
                        except ValueError:
                            scene_name = None
                    if scene_name is None:
                        scene_name = self._create_standalone_gpu_scene(
                            exe, options
                        )
            scene_dir = resolve_scene_dir(report_dir, scene_name)
            frame_counters = options.get("frame_gpu_counters")
            entry = archive_gpu_capture(
                scene_dir,
                capture,
                name=name,
                replay_document=getattr(capture, "replay", None),
                exe=exe,
                args=args,
                extra=(
                    {"frame_gpu_counters": dict(frame_counters)}
                    if isinstance(frame_counters, dict) and frame_counters
                    else None
                ),
            )
            capture.scene = scene_name
            capture.name = entry["name"]
            capture.archive_dir = os.path.join(
                scene_dir, "gpu", entry["name"]
            )
            replay_path = os.path.join(capture.archive_dir, "replay.json")
            if os.path.isfile(replay_path):
                capture.replay_path = replay_path
            return entry

    def _merge_pending_gpu_scenes(self, scene):
        with self._lock:
            pending = list(self._pending_gpu_scenes)
            self._pending_gpu_scenes.clear()
        if not pending:
            return
        report_dir = self._report_dir()
        dest_dir = os.path.join(report_dir, str(scene))
        if not os.path.isdir(dest_dir):
            with self._lock:
                self._pending_gpu_scenes.extend(pending)
            return
        failed = []
        for pending_scene in pending:
            pending_dir = os.path.join(report_dir, pending_scene)
            if not os.path.isdir(pending_dir):
                continue
            try:
                _moved, failed_captures = merge_gpu_captures(
                    pending_dir, dest_dir
                )
            except Exception as exc:
                logger.warning(
                    "failed to merge pending GPU scene %s into %s: %s",
                    pending_scene,
                    scene,
                    exc,
                )
                failed.append(pending_scene)
                continue
            if failed_captures:
                logger.warning(
                    "failed to move %d GPU capture(s) from pending scene %s into %s: %s",
                    len(failed_captures),
                    pending_scene,
                    scene,
                    ", ".join(failed_captures),
                )
                failed.append(pending_scene)
                continue
            shutil.rmtree(pending_dir, ignore_errors=True)
        if failed:
            with self._lock:
                for pending_scene in failed:
                    if pending_scene not in self._pending_gpu_scenes:
                        self._pending_gpu_scenes.append(pending_scene)

