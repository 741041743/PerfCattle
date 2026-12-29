"""Flask-free extraction of chart series and point counts from report logs.

The archived report logs (``ReportData.logs``) contain several shapes:
``{"x": 0.0, "y": 12.5}`` point dicts, nested series mappings (``gpu_stats``),
and key/value metadata. These helpers normalise them for the desktop chart,
tree and comparison widgets without recomputing any collector data.
"""
from __future__ import annotations

import json
import math
import os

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

# ------------------------------------------------------- capture presentation
#
# Pure-Python helpers that normalise archived capture entries/documents for the
# report detail page. They never fabricate missing values: unavailable fields
# stay ``None`` so the UI can render 未采集 / 不适用.


def _field_of(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        value = obj.get(name, default)
    else:
        value = getattr(obj, name, default)
    return default if value is None else value


def _mapping_of(value):
    return value if isinstance(value, dict) else {}


def _first_not_none(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _finite_number(value):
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


def _int_number(value):
    number = _finite_number(value)
    if number is None:
        return None
    return int(round(number))


def _capture_group(entry):
    kind = str(_field_of(entry, "kind", "") or "").strip().lower()
    name = str(_field_of(entry, "name", "") or "").strip().lower()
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
    return ""


def capture_entries(report, group=None):
    """Return ``ReportData.captures`` dicts filtered by report type group."""
    captures = _field_of(report, "captures", []) or []
    entries = [item for item in captures if isinstance(item, dict)]
    if group is None:
        return entries
    return [item for item in entries if _capture_group(item) == group]


def _select_capture_entry(entries, selected_name):
    """Pick the explicitly selected capture entry, else fall back to first."""
    selected = str(selected_name or "").strip()
    if selected:
        for entry in entries:
            if str(_field_of(entry, "name", "") or "") == selected:
                return entry, True
    return (entries[0] if entries else {}), False


def _entry_summary(entry):
    entry = _mapping_of(entry)
    summary = entry.get("summary")
    merged = dict(summary) if isinstance(summary, dict) else {}
    for key, value in entry.items():
        if key == "summary":
            continue
        if key not in merged:
            merged[key] = value
    return merged


def _document_map(documents):
    return documents if isinstance(documents, dict) else {}


def _document_for(name, documents):
    docs = _document_map(documents)
    value = docs.get(name)
    if isinstance(value, dict):
        if "format" in value or "events" in value or "memory_stats" in value:
            return value
        nested = value.get("document") or value.get("data")
        if isinstance(nested, dict):
            return nested
    return {}


def _safe_read_json(path):
    try:
        if not path or not os.path.isfile(path) or os.path.islink(path):
            return {}
        with open(path, "r", encoding="utf-8-sig") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _within_root(path, root):
    """Return True only when ``path`` resolves inside ``root``."""
    if not path or not root:
        return False
    try:
        root_real = os.path.realpath(str(root))
        path_real = os.path.realpath(str(path))
        return os.path.commonpath([root_real, path_real]) == root_real
    except (OSError, ValueError):
        return False


def format_measurement(value, unit="", decimals=4):
    """Format a numeric KPI value with unit-aware rules.

    ``ratio`` units become percentages, ``B`` values use readable byte units,
    and missing/invalid values return ``None`` so callers show 未采集.
    """
    if value is None or isinstance(value, bool):
        return None
    unit = str(unit or "").strip()
    number = _finite_number(value)
    if number is None:
        if isinstance(value, (int, float)):
            return None
        text_value = str(value).strip().lower()
        if text_value in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            return None
    if unit == "ratio" and number is not None:
        percent = number * 100.0
        if abs(percent - round(percent)) < 1e-9:
            return "{}%".format(int(round(percent)))
        return "{}%".format(format_number(percent, 1))
    if unit == "B" and number is not None:
        magnitude = abs(number)
        if magnitude >= 1024 * 1024 * 1024:
            return "{:.2f} GB".format(number / (1024 ** 3))
        if magnitude >= 1024 * 1024:
            return "{:.2f} MB".format(number / (1024 ** 2))
        if magnitude >= 1024:
            return "{:.2f} KB".format(number / 1024.0)
        return "{:.0f} B".format(number)
    if number is not None:
        if abs(number - round(number)) < 1e-9:
            text = str(int(round(number)))
        else:
            text = format_number(number, decimals)
    else:
        text = str(value).strip()
    if not text:
        return None
    if not unit:
        return text
    if unit in ("%", "°C", "x"):
        return "{}{}".format(text, unit)
    return "{} {}".format(text, unit)


def format_compare_value(value, unit=""):
    """Format a KPI value for comparison views using unit-aware rules.

    ``ratio`` values use :func:`format_measurement` percentage output so the
    compare page and PK table show the same ``80%`` representation.
    """
    return format_measurement(value, unit)


def format_compare_delta(delta, unit=""):
    """Format a signed KPI delta; ``ratio`` deltas become percentage points."""
    number = _as_float(delta)
    if number is None:
        return None
    unit = str(unit or "").strip()
    if unit == "ratio":
        number = number * 100.0
        unit = "%"
    text = format_number(abs(number), 2)
    if text == "--":
        return None
    sign = "+" if number > 0 else ("-" if number < 0 else "")
    text = "{}{}".format(sign, text)
    if not unit:
        return text
    if unit in ("%", "°C", "x"):
        return "{}{}".format(text, unit)
    return "{} {}".format(text, unit)


def _memory_log_values(logs):
    detail = _mapping_of(
        _mapping_of(_mapping_of(logs).get("mem_detail")).get("memory_detail")
    )
    values = {}
    for key, points in detail.items():
        pairs = points_from(points)
        if pairs:
            values[str(key)] = pairs[-1][1]
    return values


def memory_metrics(report, documents=None):
    """Extract memory snapshot KPIs, diff rows, composition and hotspots."""
    entries = capture_entries(report, "memory")
    docs = _document_map(documents)
    logs = _mapping_of(_field_of(report, "logs", {}))

    snapshots = []
    for entry in entries:
        name = str(_field_of(entry, "name", "") or "")
        summary = _entry_summary(entry)
        doc = _document_for(name, docs)
        stats = _mapping_of(doc.get("memory_stats"))
        pss = _mapping_of(doc.get("pss"))
        alloc = _mapping_of(doc.get("native_allocations"))
        source = _mapping_of(doc.get("source"))
        total_pss_kb = _first_not_none(
            _finite_number(summary.get("total_pss_kb")),
            _finite_number(summary.get("pss_total_kb")),
            _finite_number(pss.get("total_kb")),
        )
        used_bytes = _finite_number(stats.get("total_used_bytes"))
        unity_used_mb = _first_not_none(
            _finite_number(summary.get("unity_used_mb")),
            _finite_number(stats.get("total_used_mb")),
            used_bytes / 1048576.0 if used_bytes is not None else None,
        )
        allocation_count = _first_not_none(
            _int_number(summary.get("allocation_count")),
            _int_number(alloc.get("count")),
        )
        snapshot_size = _first_not_none(
            _finite_number(_field_of(entry, "size")),
            _finite_number(source.get("size_bytes")),
        )
        snapshots.append(
            {
                "name": name,
                "total_pss_kb": total_pss_kb,
                "unity_used_mb": unity_used_mb,
                "allocation_count": allocation_count,
                "size_bytes": snapshot_size,
                "entry": entry,
                "summary": summary,
                "document": doc,
            }
        )

    latest = snapshots[-1] if snapshots else {}
    latest_summary = _mapping_of(latest.get("summary"))
    # Only use the latest snapshot's own document; falling back to an older
    # snapshot would present stale values as the newest KPI/composition.
    doc = _mapping_of(latest.get("document"))
    stats = _mapping_of(doc.get("memory_stats"))
    pss = _mapping_of(doc.get("pss"))
    parts = _mapping_of(pss.get("parts_kb"))
    objects = _mapping_of(doc.get("native_objects"))
    log_values = _memory_log_values(logs)

    def _from_log(key):
        value = _finite_number(log_values.get(key))
        return value

    total_pss_kb = _finite_number(latest.get("total_pss_kb"))
    if total_pss_kb is None:
        total_pss_kb = _finite_number(pss.get("total_kb"))
    java_value = _first_not_none(
        _finite_number(parts.get("Java Heap")),
        _finite_number(latest_summary.get("java_kb")),
    )
    java_unit = "KB"
    if java_value is None:
        java_value, java_unit = _from_log("java_heap"), "MB"
    native_value = _first_not_none(
        _finite_number(parts.get("Native Heap")),
        _finite_number(latest_summary.get("native_kb")),
    )
    native_unit = "KB"
    if native_value is None:
        native_value, native_unit = _from_log("native_heap"), "MB"
    graphics_used_mb = _finite_number(stats.get("graphics_used_mb"))
    graphics_value = _first_not_none(
        graphics_used_mb,
        _finite_number(parts.get("Graphics")),
        _finite_number(latest_summary.get("graphics_kb")),
    )
    graphics_unit = "MB" if graphics_used_mb is not None else "KB"
    if graphics_value is None:
        graphics_value, graphics_unit = _from_log("graphics_pss"), "MB"
    private_value = _first_not_none(
        _finite_number(parts.get("Private Other")),
        _finite_number(parts.get("Private Dirty")),
        _finite_number(parts.get("Unknown")),
        _finite_number(latest_summary.get("private_kb")),
    )
    private_unit = "KB"
    if private_value is None:
        private_value, private_unit = _from_log("private_pss"), "MB"
    reserved_bytes = _finite_number(stats.get("total_reserved_bytes"))
    unity_reserved_mb = _first_not_none(
        _finite_number(latest_summary.get("unity_reserved_mb")),
        _finite_number(stats.get("total_reserved_mb")),
        reserved_bytes / 1048576.0 if reserved_bytes is not None else None,
    )
    used_stats_bytes = _finite_number(stats.get("total_used_bytes"))
    unity_used_mb = _first_not_none(
        _finite_number(latest.get("unity_used_mb")),
        _finite_number(stats.get("total_used_mb")),
        used_stats_bytes / 1048576.0 if used_stats_bytes is not None else None,
    )
    allocation_count = _first_not_none(
        _int_number(latest.get("allocation_count")),
        _int_number(_mapping_of(doc.get("native_allocations")).get("count")),
    )
    native_objects = _first_not_none(
        _int_number(objects.get("count")),
        _int_number(latest_summary.get("native_object_count")),
    )
    snapshot_size = _finite_number(latest.get("size_bytes"))

    def kpi(key, label, value, unit=""):
        return {
            "key": key,
            "label": label,
            "value": value,
            "unit": unit,
            "status": "ok" if value is not None else "not_collected",
        }

    kpis = [
        kpi("pss_total", "Total PSS", total_pss_kb, "KB"),
        kpi("private_dirty", "Private Dirty", private_value, private_unit),
        kpi("java", "Java", java_value, java_unit),
        kpi("native", "Native", native_value, native_unit),
        kpi("graphics", "Graphics", graphics_value, graphics_unit),
        kpi("unity_used", "Unity Used", unity_used_mb, "MB"),
        kpi("unity_reserved", "Unity Reserved", unity_reserved_mb, "MB"),
        kpi("allocation_count", "分配数", allocation_count, "个"),
        kpi("native_objects", "Native Object", native_objects, "个"),
        kpi("snapshot_size", "快照大小", snapshot_size, "B"),
    ]

    diff_rows = []
    has_two = len(snapshots) >= 2
    first = snapshots[0] if snapshots else {}
    for key, label, unit in (
        ("total_pss_kb", "Total PSS", "KB"),
        ("unity_used_mb", "Unity Used", "MB"),
        ("allocation_count", "分配数", "个"),
    ):
        before = _finite_number(first.get(key)) if has_two else None
        after = _finite_number(latest.get(key)) if has_two else None
        delta = (
            _finite_number(after - before)
            if before is not None and after is not None
            else None
        )
        diff_rows.append(
            {
                "key": key,
                "label": label,
                "before": before,
                "after": after,
                "delta": delta,
                "unit": unit,
                "status": "ok" if delta is not None else "not_collected",
            }
        )
    diff = {
        "status": "ok"
        if has_two and any(row["delta"] is not None for row in diff_rows)
        else "not_collected",
        "snapshot_count": len(snapshots),
        "rows": diff_rows,
    }

    composition = []
    if parts:
        for key, value in parts.items():
            number = _finite_number(value)
            if number is not None and number > 0:
                composition.append({"label": str(key), "value": number})
    if not composition:
        labels = doc.get("memory_labels")
        if isinstance(labels, list):
            for row in labels:
                if not isinstance(row, dict):
                    continue
                value = _first_not_none(
                    _finite_number(row.get("allocated_bytes")),
                    _finite_number(row.get("label_size_bytes")),
                    _finite_number(row.get("label_size_mb")),
                )
                name = str(row.get("name") or "").strip()
                if name and value is not None and value > 0:
                    composition.append({"label": name, "value": value})
    if not composition and log_values:
        for key, value in log_values.items():
            number = _finite_number(value)
            if number is not None and number > 0:
                composition.append({"label": str(key), "value": number})

    hotspots = []
    if diff["status"] == "ok":
        for row in diff_rows:
            delta = row.get("delta")
            if delta is None or delta == 0:
                continue
            hotspots.append(
                {
                    "type": "memory_growth",
                    "label": "内存增长",
                    "instance": "{} (snapshot #{})".format(
                        row.get("label") or "Memory",
                        len(snapshots),
                    ),
                    "snapshot_index": len(snapshots) - 1,
                    "time": None,
                    "value": delta,
                    "unit": row.get("unit", ""),
                    "risk": "warning" if delta > 0 else "info",
                    "source": "memory_snapshot",
                }
            )

    trend_series = []
    for key, label in (
        ("total_pss_kb", "Total PSS"),
        ("unity_used_mb", "Unity Used"),
        ("allocation_count", "分配数"),
    ):
        points = [
            (float(index), _finite_number(snapshot.get(key)))
            for index, snapshot in enumerate(snapshots)
        ]
        points = [(x, y) for x, y in points if y is not None]
        if points:
            trend_series.append((label, points))

    return {
        "entries": entries,
        "kpis": kpis,
        "snapshots": snapshots,
        "diff": diff,
        "composition": composition,
        "hotspots": hotspots,
        "trend_series": trend_series,
    }


def _event_time_ms(event):
    event = _mapping_of(event)
    detail = _mapping_of(event.get("detail"))
    details = _mapping_of(event.get("details"))
    for source in (event, details, detail):
        for key, scale in (
            ("gpu_time_ms", 1.0),
            ("duration_ms", 1.0),
            ("time_ms", 1.0),
            ("gpu_time_ns", 1e-6),
            ("duration_ns", 1e-6),
            ("time_ns", 1e-6),
        ):
            value = _finite_number(source.get(key))
            if value is not None:
                return value * scale
    return None


_FRAME_DRAW_TYPES = {
    "StaticBatch", "DynamicBatch", "Mesh", "DynamicGeometry",
    "InstancedMesh", "DrawProcedural", "DrawProceduralIndirect",
    "DrawProceduralIndexed", "DrawProceduralIndexedIndirect",
    "SRPBatch", "HybridBatch",
}


def _frame_event_kind(event):
    event = _mapping_of(event)
    kind = str(event.get("kind") or "").strip().lower()
    if kind:
        return kind
    type_name = str(event.get("type_name") or "").strip()
    if type_name in _FRAME_DRAW_TYPES:
        return "draw"
    if type_name.startswith("Clear") and type_name != "ClearNone":
        return "clear"
    if type_name in ("ComputeDispatch", "RayTracingDispatch"):
        return "dispatch"
    if type_name in ("ResolveRT", "ResolveDepth"):
        return "resolve"
    if type_name in ("GrabIntoRT",):
        return "copy"
    if type_name in ("SetRenderTarget", "BeginSubpass"):
        return "target"
    return "other"


def unity_capture_metrics(
    report, documents=None, scene_dir="", selected_name=None
):
    """Extract Unity FrameDebugger KPIs, event composition and slow events."""
    entries = capture_entries(report, "unity_frame")
    docs = _document_map(documents)
    entry, explicit = _select_capture_entry(entries, selected_name)
    name = str(_field_of(entry, "name", "") or "")
    summary_fields = _entry_summary(entry)
    doc = _document_for(name, docs)
    if not doc and not explicit:
        for candidate in entries:
            candidate_name = str(_field_of(candidate, "name", "") or "")
            candidate_doc = _document_for(candidate_name, docs)
            if candidate_doc:
                doc = candidate_doc
                name = candidate_name
                summary_fields = _entry_summary(candidate)
                break
    if doc:
        try:
            from perfcattle.unity.frame_analysis import analyze_frame_debugger

            analyze_frame_debugger(doc)
        except Exception:
            pass

    doc_summary = _mapping_of(doc.get("summary"))
    analysis = _mapping_of(doc.get("analysis"))
    analysis_stats = _mapping_of(analysis.get("stats"))
    events = doc.get("events") if isinstance(doc.get("events"), list) else []
    merged = dict(summary_fields)
    for source in (doc_summary, analysis_stats, doc):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if merged.get(key) in (None, "", {}, []) and value not in (None, "", {}, []):
                merged[key] = value

    def _value(*keys):
        for key in keys:
            value = merged.get(key)
            if value is not None and value != "":
                return value
        return None

    draw_calls = _int_number(_value("draw_calls", "draw_call_count"))
    setpass = _int_number(_value("setpass", "setpass_calls"))
    triangles = _int_number(_value("triangles", "triangle_count", "triangles_count"))
    vertices = _int_number(_value("vertices", "vertex_count"))
    render_passes = _int_number(_value("render_passes", "pass_groups"))
    shaders = _int_number(_value("shaders", "shader_count"))
    textures = _int_number(_value("textures", "texture_count"))
    render_targets = _int_number(_value("render_targets", "render_target_count"))
    meshes = _int_number(_value("meshes", "mesh_count"))
    batches = _int_number(_value("batches", "batch_count"))
    event_count = _int_number(_value("event_count"))
    if event_count is None and events:
        event_count = len(events)

    def kpi(key, label, value, unit=""):
        return {
            "key": key,
            "label": label,
            "value": value,
            "unit": unit,
            "status": "ok" if value is not None else "not_collected",
        }

    kpis = [
        kpi("draw_calls", "Draw Calls", draw_calls),
        kpi("setpass", "SetPass", setpass),
        kpi("triangles", "Triangles", triangles),
        kpi("vertices", "Vertices", vertices),
        kpi("render_passes", "Render Passes", render_passes),
        kpi("shaders", "Shaders", shaders),
        kpi("textures", "Textures", textures),
        kpi("render_targets", "Render Targets", render_targets),
        kpi("meshes", "Meshes", meshes),
        kpi("batches", "Batches", batches),
        kpi("event_count", "事件", event_count),
    ]

    composition = []
    counts = _mapping_of(doc.get("event_counts"))
    if counts:
        for kind, value in counts.items():
            number = _int_number(value)
            if number and number > 0:
                composition.append({"label": str(kind), "value": number})
    if not composition and events:
        buckets = {}
        for event in events:
            kind = _frame_event_kind(event)
            buckets[kind] = buckets.get(kind, 0) + 1
        labels = {
            "draw": "Draw",
            "clear": "Clear",
            "dispatch": "Dispatch",
            "resolve": "Resolve",
            "copy": "Copy",
            "target": "Target",
            "other": "Other",
        }
        for kind, value in buckets.items():
            composition.append({"label": labels.get(kind, kind), "value": value})

    slow_events = []
    for position, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        details = _mapping_of(event.get("detail"))
        draw_count = _int_number(
            _first_not_none(event.get("draws"), details.get("draw_call_count"))
        )
        vertex_count = _int_number(
            _first_not_none(event.get("vertices"), details.get("vertex_count"))
        )
        slow_events.append(
            {
                "index": _int_number(_first_not_none(event.get("index"), position)),
                "name": str(event.get("name") or ""),
                "type_name": str(event.get("type_name") or event.get("type") or ""),
                "kind": str(event.get("kind") or _frame_event_kind(event)),
                "draws": draw_count,
                "vertices": vertex_count,
                "duration_ms": _event_time_ms(event),
            }
        )
    timed = [row for row in slow_events if row["duration_ms"] is not None]
    if timed:
        timed.sort(key=lambda row: (-row["duration_ms"], row["index"] or 0))
        slowest = timed[:10]
    else:
        slowest = sorted(
            slow_events,
            key=lambda row: (-(row["vertices"] or 0), row["index"] or 0),
        )[:10]

    screenshot = None
    preview = doc.get("preview")
    if isinstance(preview, dict) and preview.get("file"):
        screenshot = {
            "file": str(preview.get("file")),
            "width": preview.get("width"),
            "height": preview.get("height"),
            "event_index": preview.get("event_index"),
        }

    return {
        "entries": entries,
        "entry": entry,
        "document": doc,
        "kpis": kpis,
        "composition": composition,
        "slow_events": slowest,
        "screenshot": screenshot,
        "event_count": event_count,
    }


def _gpu_event_counts(events):
    counts = {}
    for event in events or []:
        if not isinstance(event, dict):
            continue
        kind = str(event.get("kind") or "unknown").strip() or "unknown"
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _gpu_timing_hotspots(doc, summary):
    hotspots = []
    events = doc.get("events") if isinstance(doc.get("events"), list) else []
    event_by_index = {
        _int_number(event.get("index")): event
        for event in events
        if isinstance(event, dict)
    }
    top = summary.get("top_gpu_draws")
    if isinstance(top, list) and top:
        for rank, row in enumerate(top[:10]):
            if not isinstance(row, dict):
                continue
            value_ns = _finite_number(row.get("gpu_time_ns"))
            if value_ns is None:
                continue
            index = _int_number(row.get("event_index"))
            event = event_by_index.get(index, {})
            timestamp = _finite_number(event.get("timestamp_ns"))
            hotspots.append(
                {
                    "type": "gpu",
                    "type_label": "GPU",
                    "label": str(row.get("name") or "Draw"),
                    "instance": str(row.get("name") or "Draw #{}".format(index)),
                    "time": round(timestamp / 1e9, 6) if timestamp is not None else None,
                    "value": round(value_ns / 1e6, 4),
                    "unit": "ms",
                    "risk": "critical" if rank == 0 else "warning",
                    "source": "gpu_capture",
                    "event_index": index,
                }
            )
        return hotspots
    timings = {}
    for event in events:
        if not isinstance(event, dict) or event.get("kind") != "gpu_timings":
            continue
        details = _mapping_of(event.get("details"))
        for row in details.get("results") or []:
            if isinstance(row, (list, tuple)) and len(row) == 2:
                idx = _int_number(row[0])
                value = _finite_number(row[1])
                if idx is not None and value is not None:
                    timings[idx] = value
    for rank, (idx, value_ns) in enumerate(
        sorted(timings.items(), key=lambda item: -item[1])[:10]
    ):
        event = event_by_index.get(idx, {})
        timestamp = _finite_number(event.get("timestamp_ns"))
        hotspots.append(
            {
                "type": "gpu",
                "type_label": "GPU",
                "label": str(event.get("name") or "Draw"),
                "instance": str(event.get("name") or "Draw #{}".format(idx)),
                "time": round(timestamp / 1e9, 6) if timestamp is not None else None,
                "value": round(value_ns / 1e6, 4),
                "unit": "ms",
                "risk": "critical" if rank == 0 else "warning",
                "source": "gpu_capture",
                "event_index": idx,
            }
        )
    return hotspots


def gpu_capture_metrics(
    report,
    documents=None,
    scene_dir="",
    capture_paths=None,
    selected_name=None,
):
    """Extract GPU capture KPIs, stage composition and hotspots."""
    entries = capture_entries(report, "gpu_frame")
    docs = _document_map(documents)
    entry, explicit = _select_capture_entry(entries, selected_name)
    name = str(_field_of(entry, "name", "") or "")
    summary_fields = _entry_summary(entry)
    doc = _document_for(name, docs)
    if not doc and not explicit:
        for candidate in entries:
            candidate_name = str(_field_of(candidate, "name", "") or "")
            candidate_doc = _document_for(candidate_name, docs)
            if candidate_doc:
                doc = candidate_doc
                name = candidate_name
                summary_fields = _entry_summary(candidate)
                break

    computed = {}
    if doc:
        try:
            from perfcattle.gpu.schema import summarize_capture

            computed = summarize_capture(doc)
        except Exception:
            computed = {}
    summary = dict(summary_fields)
    for key, value in computed.items():
        if summary.get(key) in (None, "", {}, []) and value not in (None, "", {}, []):
            summary[key] = value
    events = doc.get("events") if isinstance(doc.get("events"), list) else []
    resources = doc.get("resources") if isinstance(doc.get("resources"), list) else []

    counters = _mapping_of(doc.get("frame_gpu_counters"))
    if not counters:
        counters = _mapping_of(summary.get("frame_gpu_counters"))
    if not counters and isinstance(capture_paths, dict) and scene_dir:
        path = capture_paths.get(name)
        if path and _within_root(str(path), str(scene_dir)):
            directory = os.path.dirname(os.path.abspath(str(path)))
            counter_path = os.path.join(directory, "gpu_counters.json")
            if _within_root(counter_path, str(scene_dir)):
                counters = _mapping_of(_safe_read_json(counter_path))
    if not counters and scene_dir and name:
        counter_path = os.path.join(
            str(scene_dir), "gpu", name, "gpu_counters.json"
        )
        if _within_root(counter_path, str(scene_dir)):
            counters = _mapping_of(_safe_read_json(counter_path))

    def _from_summary(*keys):
        for key in keys:
            for source in (summary, doc):
                value = source.get(key) if isinstance(source, dict) else None
                if value is not None and value != "":
                    return value
        return None

    def _from_counters(*keys):
        for key in keys:
            value = counters.get(key)
            if value is not None and value != "":
                return value
        return None

    draw_events = [
        event
        for event in events
        if isinstance(event, dict) and event.get("kind") == "draw"
    ]
    vertex_sum = None
    if draw_events:
        counts = [
            _int_number(
                _mapping_of(event.get("details")).get("vertex_count")
            )
            for event in draw_events
        ]
        if all(value is not None for value in counts):
            vertex_sum = sum(counts)
    summary_vertex = _int_number(
        _from_summary("vertex_count_total", "vertices")
    )
    if draw_events and vertex_sum is None and summary_vertex in (None, 0):
        vertex_total = None
    else:
        vertex_total = _first_not_none(summary_vertex, vertex_sum)
    frame_ns = _finite_number(_from_summary("frame_duration_ns"))
    if frame_ns is None and doc:
        frame = _mapping_of(doc.get("frame"))
        begin = _finite_number(frame.get("begin_ns"))
        end = _finite_number(frame.get("end_ns"))
        if begin is not None and end is not None and end >= begin:
            frame_ns = end - begin
    frame_ms = round(frame_ns / 1e6, 4) if frame_ns is not None else None
    draw_count = _int_number(
        _first_not_none(
            _from_summary("draw_count"),
            len(draw_events) if draw_events else None,
        )
    )
    dispatch_events = [
        event
        for event in events
        if isinstance(event, dict) and event.get("kind") == "dispatch"
    ]
    dispatch_count = _int_number(
        _first_not_none(
            _from_summary("dispatch_count"),
            len(dispatch_events) if events else None,
        )
    )
    fragment = _int_number(
        _first_not_none(
            _from_counters(
                "rb_frag_invocations", "fragment_count",
                "fragment_invocations", "fragments",
            ),
            _from_summary("fragment_count", "fragment_invocations"),
        )
    )
    read_mb = _finite_number(
        _first_not_none(
            _from_counters("l2_read_mb"), _from_summary("gpu_bw_read_frame")
        )
    )
    write_mb = _finite_number(
        _first_not_none(
            _from_counters("l2_write_mb"), _from_summary("gpu_bw_write_frame")
        )
    )
    bandwidth = None
    bandwidth_detail = None
    if read_mb is not None or write_mb is not None:
        bandwidth = round(sum(v for v in (read_mb, write_mb) if v is not None), 3)
        bandwidth_detail = {"read_mb": read_mb, "write_mb": write_mb}
    vram_mb = _finite_number(
        _first_not_none(
            _from_summary("vram_mb", "gpu_mem_mb"),
            _from_counters("vram_mb", "gpu_mem_mb"),
        )
    )
    vram_bytes = _finite_number(
        _first_not_none(
            _from_summary("vram_bytes", "gpu_mem_bytes"),
            _from_counters("vram_bytes", "gpu_mem_bytes"),
        )
    )
    vram_unit = "MB"
    if vram_mb is not None:
        vram = vram_mb
    elif vram_bytes is not None:
        vram = vram_bytes / 1048576.0
    else:
        vram = None
    overdraw = _finite_number(
        _first_not_none(
            _from_counters("gpu_overdraw", "overdraw"),
            _from_summary("gpu_overdraw", "overdraw"),
            doc.get("overdraw") if doc else None,
        )
    )
    texture_reads = _finite_number(
        _first_not_none(
            _from_counters("tp_l1_requests", "texture_reads"),
            _from_summary("texture_reads", "tp_l1_requests"),
        )
    )
    resource_count = _int_number(
        _first_not_none(
            _from_summary("resource_count"),
            len(resources) if resources else None,
        )
    )

    def kpi(key, label, value, unit="", detail=None):
        item = {
            "key": key,
            "label": label,
            "value": value,
            "unit": unit,
            "status": "ok" if value is not None else "not_collected",
        }
        if detail:
            item["detail"] = detail
        return item

    kpis = [
        kpi("gpu_frame_time", "GPU Frame Time", frame_ms, "ms"),
        kpi("draw_count", "Draw Count", draw_count),
        kpi("vertex", "Vertex", vertex_total),
        kpi("fragment", "Fragment", fragment),
        kpi("compute", "Compute", dispatch_count),
        kpi("bandwidth", "Bandwidth", bandwidth, "MB", bandwidth_detail),
        kpi("vram", "VRAM", vram, vram_unit),
        kpi("overdraw", "Overdraw", overdraw, "x"),
        kpi("texture_reads", "Texture Reads", texture_reads),
        kpi("resource_count", "资源", resource_count),
    ]

    counts = _mapping_of(summary.get("event_counts"))
    if not counts:
        counts = _gpu_event_counts(events)
    composition = []
    for kind, value in counts.items():
        number = _int_number(value)
        if number and number > 0:
            composition.append({"label": str(kind), "value": number})

    hotspots = _gpu_timing_hotspots(doc, summary)
    return {
        "entries": entries,
        "entry": entry,
        "document": doc,
        "summary": summary,
        "kpis": kpis,
        "composition": composition,
        "hotspots": hotspots,
        "counters": counters,
    }


def _sync_status_label(status):
    lowered = str(status or "").strip().lower()
    if lowered in ("exact", "strict", "verified"):
        return "已严格校验"
    if lowered == "unverified":
        return "未严格校验"
    if lowered in ("failed", "invalid", "error"):
        return "校验失败"
    if lowered == "partial":
        return "部分不完整"
    return "未采集"


def unified_capture_metrics(
    report, documents=None, scene_dir="", selected_name=None
):
    """Extract strict/normal unified frame KPIs, sync state and side evidence."""
    entries = capture_entries(report, "unified_frame")
    docs = _document_map(documents)
    entry, explicit = _select_capture_entry(entries, selected_name)
    name = str(_field_of(entry, "name", "") or "")
    fields = _entry_summary(entry)
    doc = _document_for(name, docs)
    if not doc and scene_dir and name:
        relative = str(_field_of(entry, "path", "") or "")
        candidate = relative or os.path.join("unified", name)
        if os.path.isabs(candidate):
            candidate_path = candidate
        else:
            candidate_path = os.path.join(str(scene_dir), candidate)
        if _within_root(candidate_path, str(scene_dir)):
            doc = _safe_read_json(candidate_path)
    if not doc and not explicit:
        for candidate_entry in entries:
            candidate_name = str(_field_of(candidate_entry, "name", "") or "")
            candidate_doc = _document_for(candidate_name, docs)
            if candidate_doc:
                doc = candidate_doc
                name = candidate_name
                fields = _entry_summary(candidate_entry)
                break

    sync = _mapping_of(doc.get("sync"))
    unity = _mapping_of(sync.get("unity"))
    gpu = _mapping_of(sync.get("gpu"))
    helper = _mapping_of(sync.get("helper"))
    analysis = _mapping_of(doc.get("analysis"))
    correlation = _mapping_of(analysis.get("correlation"))

    status = str(_first_not_none(fields.get("sync_status"), sync.get("status")) or "")
    mode = str(_first_not_none(fields.get("mode"), sync.get("mode")) or "")
    reason = str(_first_not_none(sync.get("reason"), fields.get("reason")) or "")
    frame_hash = _first_not_none(fields.get("frame_hash"), unity.get("frame_hash"))
    gpu_frame_index = _first_not_none(
        fields.get("gpu_frame_index"), gpu.get("frame_index")
    )
    api = str(_first_not_none(fields.get("api"), doc.get("api")) or "")
    unity_events = _int_number(
        _first_not_none(unity.get("event_count"), fields.get("unity_event_count"))
    )
    gpu_events = _int_number(
        _first_not_none(gpu.get("event_count"), fields.get("event_count"))
    )
    draw_calls = _int_number(
        _first_not_none(unity.get("detail_count"), fields.get("draw_calls"))
    )
    details_complete = _first_not_none(
        unity.get("details_complete"), fields.get("details_complete")
    )
    status_text = _sync_status_label(status)

    def kpi(key, label, value, unit=""):
        return {
            "key": key,
            "label": label,
            "value": value,
            "unit": unit,
            "status": "ok" if value is not None and value != "" else "not_collected",
        }

    kpis = [
        kpi("unity_frame_hash", "Unity Frame ID", frame_hash),
        kpi("gpu_frame_index", "GPU Frame ID", gpu_frame_index),
        kpi("sync_status", "校验状态", status_text if status else None),
        kpi("unity_events", "Unity 事件", unity_events),
        kpi("gpu_events", "GPU 事件", gpu_events),
        kpi("draw_calls", "Draw Calls", draw_calls),
        kpi("api", "API", api or None),
        kpi("capture_count", "捕获数量", len(entries) or None, "个"),
    ]

    evidence = []
    unity_refs = _mapping_of(doc.get("unity"))
    gpu_refs = _mapping_of(doc.get("gpu"))
    for side, refs, labels in (
        (
            "unity",
            unity_refs,
            {
                "json": "Unity Frame JSON",
                "raw": "Unity Frame Raw",
                "screenshot": "Unity 截图",
            },
        ),
        (
            "gpu",
            gpu_refs,
            {
                "capture_json": "GPU Capture JSON",
                "capture_binary": "GPU Capture Binary",
                "replay": "GPU Replay",
                "thumbnail": "GPU 缩略图",
            },
        ),
    ):
        for key, label in labels.items():
            rel = refs.get(key)
            if not isinstance(rel, str) or not rel:
                continue
            if scene_dir:
                candidate = rel if os.path.isabs(rel) else os.path.join(
                    str(scene_dir), rel
                )
                if not _within_root(candidate, str(scene_dir)):
                    continue
            evidence.append(
                {
                    "kind": "capture",
                    "side": side,
                    "label": label,
                    "path": rel,
                    "status": "available",
                }
            )

    return {
        "entries": entries,
        "entry": entry,
        "document": doc,
        "kpis": kpis,
        "sync": {
            "status": status,
            "status_text": status_text,
            "mode": mode,
            "reason": reason,
            "frame_hash": frame_hash,
            "gpu_frame_index": gpu_frame_index,
            "api": api,
            "unity_events": unity_events,
            "gpu_events": gpu_events,
            "draw_calls": draw_calls,
            "details_complete": details_complete,
            "helper": helper,
        },
        "correlation": {
            "status": str(correlation.get("status") or "not_collected"),
            "reason": str(correlation.get("reason") or ""),
        },
        "evidence": evidence,
    }


def memory_growth_hotspot(presentation):
    """Build a UI-only memory growth hotspot from a performance presentation."""
    if not isinstance(presentation, dict):
        try:
            from dataclasses import asdict, is_dataclass

            if is_dataclass(presentation) and not isinstance(presentation, type):
                presentation = asdict(presentation)
        except Exception:
            pass
    data = _mapping_of(presentation)
    kpis = data.get("kpis") if isinstance(data.get("kpis"), list) else []
    kpi_map = {
        str(item.get("key")): item for item in kpis if isinstance(item, dict)
    }
    growth = _finite_number(_mapping_of(kpi_map.get("memory_growth")).get("value"))
    if growth is None or growth <= 0:
        return None
    timestamp = None
    memory_chart = _mapping_of(_mapping_of(data.get("charts")).get("memory"))
    for series in memory_chart.get("series") or []:
        if not isinstance(series, dict):
            continue
        points = series.get("points") or []
        if points:
            last = points[-1]
            if isinstance(last, dict):
                timestamp = _finite_number(last.get("x"))
            elif isinstance(last, (list, tuple)) and last:
                timestamp = _finite_number(last[0])
            if timestamp is not None:
                break
    return {
        "type": "memory_growth",
        "label": "内存增长",
        "instance": "Memory",
        "time": timestamp,
        "value": round(growth, 2),
        "unit": "MB",
        "risk": "warning",
        "source": "mem_total",
    }
