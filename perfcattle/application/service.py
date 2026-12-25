"""In-process facade over the APM monitoring, Unity capture and report logic.

This module intentionally has no Flask (or ``perfcattle.view``) imports so the
desktop UI can drive the same application flows without starting a web server.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import threading
import time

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
from perfcattle.gpu.schema import validate_capture_files
from perfcattle.gpu.store import (
    MANIFEST_FILENAME,
    archive_gpu_capture,
    list_gpu_report_captures,
    merge_gpu_captures,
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
from perfcattle.service.unity_capture import unity_capture
from perfcattle.tools.recording import Scrcpy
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
    return max(_STOP_JOIN_MIN_SECONDS, float(options.interval) * 3.0 + 2.0)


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
    ):
        self.devices = devices if devices is not None else Devices()
        self.store = store if store is not None else ReportStore()
        self.unity = unity if unity is not None else unity_capture
        self.selection_cache = (
            selection_cache if selection_cache is not None else ApmSelectionCache
        )
        self.events = event_bus if event_bus is not None else EventBus()
        self._lock = threading.RLock()
        self._gpu_controller = gpu_controller
        self._gpu_callback_bound = False
        self._gpu_shutdown_done = False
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

    def _sample_loop(self, options, target, metrics, stop_event, session):
        """Sample each metric on its own cadence without blocking the others.

        The original web UI scheduled each metric independently (1s for most,
        2-3s for expensive metrics). Keep per-metric due times here so a slow
        collector neither delays the whole loop nor causes repeated cached
        samples and log spam.
        """
        base_interval = float(target["interval"])
        ios = target["platform"] == Platform.iOS
        due = {name: time.monotonic() for name in metrics}
        error_state = {}
        while not stop_event.is_set():
            for name in metrics:
                if stop_event.is_set():
                    break
                sampler = getattr(self, "_sample_" + name, None)
                if sampler is None:
                    due[name] = time.monotonic() + base_interval
                    continue
                if time.monotonic() < due.get(name, 0.0):
                    continue
                try:
                    if ios:
                        IOSPerformance.begin_request(
                            target.get("process") or "",
                            target.get("process_start") or "",
                            target.get("network_process") or "",
                            target.get("network_process_start") or "",
                        )
                    try:
                        values = sampler(options, target)
                    finally:
                        if ios:
                            IOSPerformance.end_request()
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
                except Exception as exc:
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
                    due[name] = time.monotonic() + self._metric_delay(
                        options, target, name
                    )
            upcoming = [due[name] for name in metrics if name in due]
            wait = (
                min(upcoming) - time.monotonic()
                if upcoming
                else base_interval
            )
            stop_event.wait(max(0.0, wait))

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
        )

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
                data = self.store.read_result(name)
            except Exception:
                # Corrupt or partially written result.json: skip, do not crash.
                continue
            if not isinstance(data, dict):
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = 0.0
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
                    kind = "frame"
                elif lowered.endswith(SUFFIXES["memory"]):
                    kind = "memory"
                else:
                    kind = "other"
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
            time_range = self.store.scene_time_range(scene)
        except Exception:
            time_range = {"min": 0.0, "max": 0.0}

        return ReportData(
            scene=scene,
            path=scene_dir,
            metadata=metadata,
            result=result,
            logs=logs,
            captures=captures,
            time_range=time_range,
        )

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
        base = "gpu_{}".format(stamp)
        scene = base
        counter = 2
        while True:
            path = os.path.join(report_dir, scene)
            if not os.path.exists(path) and not os.path.islink(path):
                break
            scene = "{}_{}".format(base, counter)
            counter += 1
        os.mkdir(path)
        options = options if isinstance(options, dict) else {}
        app = options.get("app") or os.path.basename(str(exe or "")) or "gpu"
        devices = (
            options.get("devices")
            or options.get("device")
            or "local"
        )
        result = {
            "app": str(app),
            "icon": "",
            "platform": Platform.Windows,
            "model": "gpu",
            "devices": str(devices),
            "ctime": ctime,
            "video": 0,
            "cores": 0,
            "gpu_exe": str(exe or ""),
        }
        result_path = os.path.join(path, "result.json")
        try:
            with open(result_path, "w", encoding="utf-8") as fp:
                json.dump(result, fp, ensure_ascii=False)
        except Exception:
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
            entry = archive_gpu_capture(
                scene_dir,
                capture,
                replay_document=getattr(capture, "replay", None),
                exe=exe,
                args=args,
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

