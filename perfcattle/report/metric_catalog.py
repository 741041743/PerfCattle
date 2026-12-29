# -*- coding: utf-8 -*-
"""对比报告的指标目录。

采集端往 ``unity_stats.log`` / ``gpu_stats.log`` 增加计数器时，在这里登记
一次即可：对比页的摘要行与曲线卡片、以及 ``compare.xls`` / ``compare.json``
的指标行都由本目录生成，避免“采集到了但对比报告里没有”的漂移。

字段：``key``、中文名、英文名、分组、小数位（0 表示整数）、
``page_extra``（对比页此前未展示，需要额外生成摘要行）、``chart``
（是否为该指标生成对比曲线）、单位。
"""

# key, cn, en, group, decimals, page_extra, chart, unit
UNITY_METRICS = (
    ("cpu_frame_ms", "CPU 帧耗时", "CPU Frame (ms)", "frame", 2, False, False, "ms"),
    ("render_frame_ms", "渲染线程", "Render Thread (ms)", "frame", 2, True, True, "ms"),
    ("cpu_total_ms", "CPU 总耗时", "CPU Total (ms)", "frame", 2, True, True, "ms"),
    ("gpu_frame_ms", "GPU 帧耗时", "GPU Frame (ms)", "frame", 2, False, False, "ms"),
    ("draw_calls", "Draw Calls", "Draw Calls", "batching", 0, False, False, ""),
    ("setpass_calls", "SetPass Calls", "SetPass Calls", "batching", 0, True, True, ""),
    ("batches", "Batches", "Batches", "batching", 0, True, True, ""),
    ("static_batches", "静态合批", "Static Batches", "batching", 0, True, True, ""),
    ("dynamic_batches", "动态合批", "Dynamic Batches", "batching", 0, True, True, ""),
    ("instanced_batches", "实例化合批", "Instanced Batches", "batching", 0, True, True, ""),
    ("static_batched_draws", "静态合批 DC", "Static Batched Draw Calls", "batching", 0, True, False, ""),
    ("dynamic_batched_draws", "动态合批 DC", "Dynamic Batched Draw Calls", "batching", 0, True, False, ""),
    ("instanced_batched_draws", "实例化合批 DC", "Instanced Batched Draw Calls", "batching", 0, True, False, ""),
    ("shadow_casters", "阴影投射", "Shadow Casters", "batching", 0, True, False, ""),
    ("triangles", "三角面", "Triangles (k)", "geometry", 1, False, False, "k"),
    ("vertices", "顶点", "Vertices (k)", "geometry", 1, False, False, "k"),
    ("gc_alloc_kb", "GC Alloc/帧", "GC Alloc (KB/frame)", "memory", 2, True, True, "KB"),
    ("used_memory_mb", "Unity 已用内存", "Unity Memory (MB)", "memory", 2, True, True, "MB"),
    ("gc_used_memory_mb", "Mono / GC 已用内存", "Mono / GC Memory (MB)", "memory", 2, True, True, "MB"),
    ("native_memory_mb", "Native 内存", "Native Memory (MB)", "memory", 2, True, True, "MB"),
    ("render_textures", "Render Textures", "Render Textures (Count)", "resources", 0, False, False, ""),
    ("render_textures_mb", "Render Textures", "Render Textures (MB)", "resources", 2, False, False, "MB"),
    ("render_textures_changes", "RT 切换", "Render Textures Changes", "resources", 0, False, False, ""),
    ("used_buffers", "Used Buffers", "Used Buffers (Count)", "resources", 0, False, False, ""),
    ("used_buffers_mb", "Used Buffers", "Used Buffers (MB)", "resources", 2, False, False, "MB"),
    ("vertex_upload", "VB 上传", "Vertex Uploads (Count)", "resources", 0, False, False, ""),
    ("vertex_upload_kb", "VB 上传", "Vertex Upload (KB)", "resources", 2, False, False, "KB"),
    ("index_upload", "IB 上传", "Index Uploads (Count)", "resources", 0, False, False, ""),
    ("index_upload_kb", "IB 上传", "Index Upload (KB)", "resources", 2, False, False, "KB"),
)

# key, cn, en, group, decimals, page_extra, chart, unit
GPU_METRICS = (
    ("gpu_temp", "GPU 温度", "Temperature (C)", "gpu", 2, True, True, "°C"),
    ("gpu_clock", "GPU 频率", "Clock (MHz)", "gpu", 1, True, True, "MHz"),
    ("gpu_bus", "GPU 总线", "Bus (MHz)", "gpu", 1, True, True, "MHz"),
    ("gpu_mem_app", "显存(应用)", "App Memory (MB)", "gpu", 2, True, True, "MB"),
    ("gpu_mem_total", "显存(总计)", "Total Memory (MB)", "gpu", 2, True, True, "MB"),
    ("gpu_bw_read_frame", "带宽读/帧", "Read (MB/frame)", "gpu", 2, True, True, "MB/frame"),
    ("gpu_bw_write_frame", "带宽写/帧", "Write (MB/frame)", "gpu", 2, True, True, "MB/frame"),
    ("gpu_overdraw", "Adreno GPU 片段倍率", "Adreno Fragment Overdraw Ratio (x)", "gpu", 2, True, True, "x"),
)

# 对比页补充分组：group -> (中文标题, 英文标题)
EXTRA_SECTIONS = (
    ("frame", "Unity 帧耗时", "Unity Frame"),
    ("batching", "Unity 批处理", "Unity Batching"),
    ("geometry", "Unity 几何", "Unity Geometry"),
    ("memory", "Unity 内存 / GC", "Unity Memory / GC"),
    ("resources", "Unity 渲染资源", "Unity Render Resources"),
    ("gpu", "GPU 扩展", "GPU Details"),
)

# ---------------------------------------------------------------------------
# Report KPI comparison rules (Task 6)
#
# Shared by the pure comparison functions and the desktop compare page.  A
# metric's direction describes which delta is good:
#   "higher"  -> an increase is an improvement (FPS, coverage, capture count)
#   "lower"   -> an increase is a regression (CPU/GPU/Render time, memory,
#                thermal, Jank)
#   "neutral" -> informational metrics that never become regressions
# ``threshold`` is the minimum relative change (in percent) required before a
# delta is marked as improvement / regression; tiny noise stays "unchanged".
KPI_COMPARE_RULES = {
    "duration": {"direction": "neutral", "threshold": 5.0},
    "sample_count": {"direction": "neutral", "threshold": 5.0},
    "coverage": {"direction": "higher", "threshold": 5.0},
    "fps_avg": {"direction": "higher", "threshold": 5.0},
    "fps_p1": {"direction": "higher", "threshold": 5.0},
    "jank_count": {"direction": "lower", "threshold": 5.0},
    "cpu_p95": {"direction": "lower", "threshold": 5.0},
    "gpu_p95": {"direction": "lower", "threshold": 5.0},
    "render_p95": {"direction": "lower", "threshold": 5.0},
    "memory_peak": {"direction": "lower", "threshold": 5.0},
    "memory_growth": {"direction": "lower", "threshold": 5.0},
    "thermal_peak": {"direction": "lower", "threshold": 5.0},
    "network_total": {"direction": "lower", "threshold": 5.0},
    "file_io_total": {"direction": "lower", "threshold": 5.0},
    "capture_count": {"direction": "neutral", "threshold": 5.0},
    "capture_complete": {"direction": "higher", "threshold": 5.0},
    "sync_verified": {"direction": "higher", "threshold": 5.0},
}
DEFAULT_COMPARE_THRESHOLD = 5.0

#: Preferred display order for KPI diff tables / cards.
KPI_METRIC_ORDER = (
    "fps_avg",
    "fps_p1",
    "jank_count",
    "cpu_p95",
    "gpu_p95",
    "render_p95",
    "memory_peak",
    "memory_growth",
    "thermal_peak",
    "network_total",
    "file_io_total",
    "duration",
    "sample_count",
    "coverage",
    "capture_count",
    "capture_complete",
    "sync_verified",
)

KPI_LABELS = {
    "duration": "采集时长",
    "sample_count": "样本数",
    "coverage": "覆盖率",
    "fps_avg": "平均 FPS",
    "fps_p1": "FPS 1% Low",
    "jank_count": "Jank 次数",
    "cpu_p95": "CPU P95",
    "gpu_p95": "GPU P95",
    "render_p95": "Render P95",
    "memory_peak": "内存峰值",
    "memory_growth": "内存增长",
    "thermal_peak": "温度峰值",
    "network_total": "网络流量",
    "file_io_total": "文件 IO",
    "capture_count": "捕获数量",
    "capture_complete": "完整捕获",
    "sync_verified": "严格校验",
}

KPI_UNITS = {
    "duration": "s",
    "sample_count": "个",
    "coverage": "ratio",
    "fps_avg": "fps",
    "fps_p1": "fps",
    "jank_count": "次",
    "render_p95": "ms",
    "memory_peak": "MB",
    "memory_growth": "MB",
    "thermal_peak": "°C",
    "network_total": "MB",
    "file_io_total": "MB",
}

#: Hotspot kinds use value semantics: slow frames are FPS samples (higher is
#: better), while Jank / thermal / memory / GPU hotspots worsen when they grow.
HOTSPOT_DIRECTIONS = {
    "slow_frame": "higher",
    "jank": "lower",
    "thermal": "lower",
    "memory_growth": "lower",
    "memory": "lower",
    "gpu": "lower",
    "unity": "lower",
    "frame": "lower",
    "event": "lower",
    "capture": "lower",
    "anomaly": "lower",
}


def kpi_direction(key):
    rule = KPI_COMPARE_RULES.get(str(key or ""))
    if rule:
        return rule["direction"]
    return "neutral"


def kpi_threshold(key):
    rule = KPI_COMPARE_RULES.get(str(key or ""))
    if rule:
        return float(rule["threshold"])
    return DEFAULT_COMPARE_THRESHOLD


def kpi_label(key):
    text = str(key or "")
    return KPI_LABELS.get(text, text)


def kpi_unit(key):
    return KPI_UNITS.get(str(key or ""), "")


def hotspot_direction(kind):
    return HOTSPOT_DIRECTIONS.get(str(kind or ""), "lower")
