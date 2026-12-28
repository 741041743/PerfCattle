"""Live chart widget tests: rolling history, multi-series and fallback states."""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from perfcattle.desktop.widgets.live_charts import LiveCharts


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(app):
    for _ in range(10):
        app.processEvents()
        time.sleep(0.002)


def test_live_charts_draw_cpu_memory_fps_gpu_bandwidth_and_thermal():
    app = QApplication.instance()
    charts = LiveCharts()
    try:
        charts.update_metric(
            "cpu", {"values": {"appCpuRate": 12.5, "systemCpuRate": 40.0}}
        )
        charts.update_metric(
            "memory", {"values": {"totalPass": 100.0, "swapPass": 4.0}}
        )
        charts.update_metric(
            "fps", {"values": {"fps": 60.0, "jank": 2.0}}
        )
        charts.update_metric(
            "gpu_stats",
            {
                "values": {
                    "data": {
                        "gpu_clock": 231.0,
                        "gpu_bus": 900.0,
                        "gpu_mem_app": 597.0,
                        "gpu_mem_total": 803.0,
                        "gpu_bw_read": 1200.0,
                        "gpu_bw_write": 600.0,
                        "gpu_temp": 55.1,
                        "gpu_overdraw": 1.8,
                    }
                }
            },
        )
        charts.update_metric(
            "thermal",
            {
                "values": {
                    "available": True,
                    "sensors": [
                        {"name": "CPU", "temp": "62600"},
                        {"name": "GPU", "temp": "55100"},
                        {"name": "Memory", "temp": "55300"},
                        {"name": "Battery", "temp": "38100"},
                    ],
                }
            },
        )

        cpu = charts.chart("cpu")
        assert cpu is not None and cpu.has_data()
        assert dict(cpu.series())["应用"][-1][1] == 12.5
        assert dict(cpu.series())["系统"][-1][1] == 40.0

        memory = charts.chart("memory")
        assert dict(memory.series())["总内存"][-1][1] == 100.0

        fps = charts.chart("fps")
        assert dict(fps.series())["FPS"][-1][1] == 60.0
        assert dict(fps.series())["Jank"][-1][1] == 2.0

        assert charts.chart("gpu_clock") is not None
        assert dict(charts.chart("gpu_clock").series())["频率"][-1][1] == 231.0
        assert dict(charts.chart("gpu_memory").series())["应用显存"][-1][1] == 597.0
        bandwidth = dict(charts.chart("gpu_bandwidth").series())
        assert bandwidth["读 (MB/s)"][-1][1] == 1200.0
        assert bandwidth["写/帧"][-1][1] == pytest.approx(10.0)
        assert dict(charts.chart("gpu_temp").series())["GPU 温度"][-1][1] == 55.1
        assert dict(charts.chart("gpu_overdraw").series())["Overdraw"][-1][1] == 1.8

        thermal = dict(charts.chart("thermal").series())
        assert thermal["CPU"][-1][1] == 62.6
        assert thermal["GPU"][-1][1] == 55.1
        assert thermal["Memory"][-1][1] == 55.3
        assert thermal["Battery"][-1][1] == 38.1

        # A second sample appends instead of replacing.
        charts.update_metric(
            "cpu", {"values": {"appCpuRate": 20.0, "systemCpuRate": 45.0}}
        )
        assert len(dict(charts.chart("cpu").series())["应用"]) == 2
        _pump(app)
    finally:
        charts.close()


def test_live_charts_keep_unavailable_metric_visible_and_recover():
    app = QApplication.instance()
    charts = LiveCharts()
    try:
        charts.update_metric(
            "gpu", {"values": {"gpu": None, "status": "unavailable"}}
        )
        chart = charts.chart("gpu")
        assert chart is not None
        assert chart.has_data() is False
        assert "不可用" in chart.title()

        charts.update_metric("gpu", {"values": {"gpu": 42.0}})
        assert chart.has_data() is True
        assert "不可用" not in chart.title()
        assert dict(chart.series())["GPU"][-1][1] == 42.0

        charts.reset()
        assert charts.chart_ids() == []
        assert charts.chart("gpu") is None
        assert charts.placeholder.isHidden() is False
        _pump(app)
    finally:
        charts.close()


def test_live_charts_support_network_file_io_disk_battery_and_cpu_core():
    charts = LiveCharts()
    try:
        charts.update_metric(
            "cpu_core", {"coreCpuRate": [10.0, 20.0]}
        )
        charts.update_metric("network", {"upflow": 10.0, "downflow": 20.0})
        charts.update_metric("file_io", {"read": 5.0, "write": 7.0})
        charts.update_metric("disk", {"used": 2048.0, "free": 4096.0})
        charts.update_metric(
            "battery", {"level": 80.0, "temperature": 38.1}
        )
        charts.update_metric(
            "memory_detail",
            {"available": True, "memory_detail": {"java_heap": 12.0, "native_heap": 30.0}},
        )

        core = dict(charts.chart("cpu_core").series())
        assert core["核心 0"][-1][1] == 10.0
        assert core["核心 1"][-1][1] == 20.0
        network = dict(charts.chart("network").series())
        assert network["上行"][-1][1] == 10.0
        assert network["下行"][-1][1] == 20.0
        io = dict(charts.chart("file_io").series())
        assert io["读取"][-1][1] == 5.0
        assert io["写入"][-1][1] == 7.0
        disk = dict(charts.chart("disk").series())
        assert disk["已用"][-1][1] == 2.0
        assert disk["可用"][-1][1] == 4.0
        assert dict(charts.chart("battery_level").series())["电量"][-1][1] == 80.0
        assert dict(charts.chart("battery_temp").series())["温度"][-1][1] == 38.1
        detail = dict(charts.chart("memory_detail").series())
        assert detail["Java Heap"][-1][1] == 12.0
        assert detail["Native Heap"][-1][1] == 30.0
    finally:
        charts.close()
