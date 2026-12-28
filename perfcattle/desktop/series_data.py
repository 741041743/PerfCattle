"""Flask-free extraction of chart series and point counts from report logs.

The archived report logs (``ReportData.logs``) contain several shapes:
``{"x": 0.0, "y": 12.5}`` point dicts, nested series mappings (``gpu_stats``),
and key/value metadata. These helpers normalise them for the desktop chart,
tree and comparison widgets without recomputing any collector data.
"""
from __future__ import annotations

import math

#: ``(key, title, unit)`` for every selectable analysis/compare metric.
METRIC_SPECS = (
    ("cpu_app", "CPU 应用", "%"),
    ("cpu_sys", "CPU 系统", "%"),
    ("cpu_core", "CPU 核心", "%"),
    ("mem_total", "内存 总", "MB"),
    ("mem_swap", "内存 Swap", "MB"),
    ("mem_detail", "内存明细", "MB"),
    ("fps", "FPS", ""),
    ("jank", "Jank", ""),
    ("gpu", "GPU", "%"),
    ("gpu_stats", "GPU 状态", ""),
    ("network", "网络流量", ""),
    ("battery", "电池", ""),
    ("disk", "磁盘", "MB"),
    ("file_io", "文件 IO", ""),
    ("thermal", "温度", "°C"),
    ("unity_stats", "Unity 统计", ""),
    ("unity_correlation", "Unity 关联", ""),
)

#: Display titles for top-level ``ReportData.logs`` keys.
LOG_TITLES = {
    "cpu": "CPU",
    "cpu_core": "CPU 核心",
    "mem": "内存",
    "mem_detail": "内存明细",
    "fps": "FPS",
    "gpu": "GPU",
    "gpu_stats": "GPU 状态",
    "flow": "网络",
    "battery": "电池",
    "disk": "磁盘",
    "file_io": "文件 IO",
    "thermal": "温度",
    "unity_stats": "Unity 统计",
    "unity_correlation": "Unity 关联",
}

_BATTERY_LABELS = {
    "batteryLevel": "电量",
    "batteryTem": "电池温度",
    "batteryCurrent": "电流",
    "batteryVoltage": "电压",
    "batteryPower": "功率",
}

_GPU_STATS_LABELS = {
    "gpu_util": "GPU 负载 (%)",
    "gpu_clock": "GPU 频率 (MHz)",
    "gpu_bus": "GPU 总线 (MHz)",
    "gpu_mem_app": "应用显存 (MB)",
    "gpu_mem_total": "总显存 (MB)",
    "gpu_temp": "GPU 温度 (°C)",
    "gpu_bw_read": "读带宽 (MB/s)",
    "gpu_bw_write": "写带宽 (MB/s)",
    "gpu_bw_read_frame": "读/帧 (MB)",
    "gpu_bw_write_frame": "写/帧 (MB)",
    "gpu_overdraw": "Overdraw (x)",
}


def metric_spec(key):
    for spec in METRIC_SPECS:
        if spec[0] == key:
            return spec
    return (key, key or "指标", "")


def metric_title(key):
    return metric_spec(key)[1]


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


def points_from(value):
    """Normalise a point sequence to ``[(x, y), ...]`` with finite numbers.

    Accepts ``{"x": .., "y": ..}`` dicts (the archived log shape), two-item
    tuples/lists, or plain numeric lists (x becomes the item index).
    """
    if not isinstance(value, (list, tuple)):
        return []
    points = []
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
        points.append((x, y))
    return points


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _series_from_mapping(mapping, labels=None, skip=()):
    result = []
    for key, value in _as_dict(mapping).items():
        if key in skip:
            continue
        points = points_from(value)
        if not points:
            continue
        label = labels.get(key, key) if labels else str(key)
        result.append((label, points))
    return result


def _series_from_points(value, label):
    points = points_from(value)
    return [(label, points)] if points else []


def extract_metric(logs, key):
    """Return ``[(series_name, [(x, y), ...]), ...]`` for one metric key.

    Missing or malformed log payloads yield an empty list so callers can show
    a clear "no data" state instead of raising.
    """
    logs = _as_dict(logs)
    key = str(key or "")
    if key == "cpu_app":
        cpu = _as_dict(logs.get("cpu"))
        return _series_from_points(cpu.get("cpuAppData"), "CPU 应用")
    if key == "cpu_sys":
        cpu = _as_dict(logs.get("cpu"))
        return _series_from_points(cpu.get("cpuSysData"), "CPU 系统")
    if key == "cpu_core":
        data = _as_dict(logs.get("cpu_core"))
        return _series_from_mapping(data.get("cpu_core"))
    if key == "mem_total":
        mem = _as_dict(logs.get("mem"))
        return _series_from_points(mem.get("memTotalData"), "内存 总")
    if key == "mem_swap":
        mem = _as_dict(logs.get("mem"))
        return _series_from_points(mem.get("memSwapData"), "内存 Swap")
    if key == "mem_detail":
        detail = _as_dict(logs.get("mem_detail"))
        return _series_from_mapping(detail.get("memory_detail"))
    if key == "fps":
        fps = _as_dict(logs.get("fps"))
        return _series_from_points(fps.get("fps"), "FPS")
    if key == "jank":
        fps = _as_dict(logs.get("fps"))
        return _series_from_points(fps.get("jank"), "Jank")
    if key == "gpu":
        gpu = _as_dict(logs.get("gpu"))
        return _series_from_points(gpu.get("gpu"), "GPU")
    if key == "gpu_stats":
        stats = _as_dict(logs.get("gpu_stats"))
        return _series_from_mapping(
            stats.get("charts"), labels=_GPU_STATS_LABELS
        )
    if key == "network":
        flow = _as_dict(logs.get("flow"))
        result = []
        result.extend(_series_from_points(flow.get("upFlow"), "上行"))
        result.extend(_series_from_points(flow.get("downFlow"), "下行"))
        return result
    if key == "battery":
        battery = _as_dict(logs.get("battery"))
        result = []
        for name, label in _BATTERY_LABELS.items():
            result.extend(_series_from_points(battery.get(name), label))
        return result
    if key == "disk":
        disk = _as_dict(logs.get("disk"))
        result = []
        result.extend(_series_from_points(disk.get("used"), "已用"))
        result.extend(_series_from_points(disk.get("free"), "空闲"))
        return result
    if key == "file_io":
        io = _as_dict(logs.get("file_io"))
        result = []
        result.extend(_series_from_points(io.get("read"), "读取"))
        result.extend(_series_from_points(io.get("write"), "写入"))
        return result
    if key == "thermal":
        thermal = _as_dict(logs.get("thermal"))
        return _series_from_mapping(thermal.get("thermal"))
    if key == "unity_stats":
        stats = _as_dict(logs.get("unity_stats"))
        # "frame" is an internal frame-number reference, not a metric.
        return _series_from_mapping(stats.get("charts"), skip=("frame",))
    if key == "unity_correlation":
        correlation = _as_dict(logs.get("unity_correlation"))
        return _series_from_mapping(correlation.get("charts"))
    return []


def series_stats(points):
    """Return min/max/avg/latest/count for numeric ``(x, y)`` points."""
    values = []
    for point in points or []:
        if isinstance(point, dict):
            value = _as_float(point.get("y"))
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            value = _as_float(point[1])
        else:
            value = _as_float(point)
        if value is not None:
            values.append(value)
    if not values:
        return {"count": 0, "min": None, "max": None, "avg": None, "latest": None}
    return {
        "count": len(values),
        "min": min(values),
        "max": max(values),
        "avg": sum(values) / float(len(values)),
        "latest": values[-1],
    }


def count_points(value):
    """Count numeric ``(x, y)`` points recursively inside a log payload."""
    if isinstance(value, (list, tuple)):
        if value:
            points = points_from(value)
            if points:
                return len(points)
        return sum(count_points(item) for item in value if isinstance(item, (dict, list, tuple)))
    if isinstance(value, dict):
        return sum(
            count_points(item)
            for item in value.values()
            if isinstance(item, (dict, list, tuple))
        )
    return 0


def log_point_counts(logs):
    """Return ``[(title, point_count), ...]`` for non-empty log groups."""
    logs = _as_dict(logs)
    result = []
    for key, value in logs.items():
        count = count_points(value)
        if count <= 0:
            continue
        result.append((LOG_TITLES.get(key, str(key)), count))
    return result


def _child_counts(value, prefix=""):
    children = []
    if isinstance(value, dict):
        for key, item in value.items():
            count = count_points(item)
            if count > 0:
                label = "{}.{}".format(prefix, key) if prefix else str(key)
                children.append((label, count))
    return children


def log_tree(logs):
    """Return ``[(title, total_count, [(child_label, count), ...]), ...]``."""
    logs = _as_dict(logs)
    result = []
    for key, value in logs.items():
        total = count_points(value)
        if total <= 0:
            continue
        title = LOG_TITLES.get(key, str(key))
        result.append((title, total, _child_counts(value)))
    return result


def format_number(value, decimals=2):
    number = _as_float(value)
    if number is None:
        return "--"
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return ("{:.%df}" % decimals).format(number).rstrip("0").rstrip(".")
