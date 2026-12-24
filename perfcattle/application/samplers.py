"""Shared sampling helpers used by the Flask metric routes and the sampler loop.

Every metric has exactly one implementation here: collectors are resolved,
called with the same arguments and logging semantics, and the live payload is
assembled in one place.  Route modules keep request parsing and HTTP envelope
shaping (``status``/``msg``/fallbacks); ``PerfCattleService`` keeps session
lifecycle and event publication.

Helpers accept the collector class/factory as an explicit keyword (defaulting
to the real collector) so the HTTP modules can keep redirecting their
module-level monkeypatch targets and tests can substitute fakes.
"""
from __future__ import annotations

import datetime
import os

from logzero import logger

from perfcattle.collector.battery import Battery
from perfcattle.collector.cpu import CPU
from perfcattle.collector.disk import Disk
from perfcattle.collector.energy import Energy
from perfcattle.collector.file_io import FileIO
from perfcattle.collector.fps import FPS
from perfcattle.collector.gpu import GPU
from perfcattle.collector.gpu_stats import create_gpu_stats
from perfcattle.collector.memory import Memory
from perfcattle.collector.network import Network
from perfcattle.collector.thermal import ThermalSensor
from perfcattle.core.metrics import MetricSample, plottable_value
from perfcattle.core.platform import Platform

MEMORY_DETAIL_KEYS = (
    "java_heap", "native_heap", "code_pss", "stack_pss",
    "graphics_pss", "private_pss", "system_pss",
)


# ----------------------------------------------------------- process helpers


def parse_process(process):
    """Split an Android ``"pid:process:name"`` selector into (pid, name)."""
    if process and ":" in process:
        return process.split(":", 1)
    if process:
        return process, None
    return None, None


def android_process(platform, process):
    if process and platform == Platform.Android:
        return parse_process(process)
    return None, None


def target_collector_kwargs(pkgname, device_id, platform, process):
    pid, process_name = android_process(platform, process)
    return {
        "pkgName": pkgname,
        "deviceId": device_id,
        "platform": platform,
        "pid": pid,
        "processName": process_name,
    }


def empty_memory_detail():
    return {key: None for key in MEMORY_DETAIL_KEYS}


# ------------------------------------------------------------ metric samplers


def sample_cpu(
    package, device_id, platform, process=None, *,
    cpu_cls=CPU, no_log=False,
):
    collector = cpu_cls.getObject(
        **target_collector_kwargs(package, device_id, platform, process)
    )
    if no_log:
        app_rate, sys_rate = collector.getCpuRate(noLog=True)
    else:
        app_rate, sys_rate = collector.getCpuRate()
    return {"appCpuRate": app_rate, "systemCpuRate": sys_rate}


def sample_cpu_core(
    package, device_id, platform, process=None, cores=0, *,
    cpu_cls=CPU, no_log=False,
):
    collector = cpu_cls.getObject(
        **target_collector_kwargs(package, device_id, platform, process)
    )
    if no_log:
        result = collector.getCoreCpuRate(cores=cores, noLog=True)
    else:
        result = collector.getCoreCpuRate(cores=cores)
    return {"coreCpuRate": list(result or [])}


def sample_memory(
    package, device_id, platform, process=None, *,
    memory_cls=Memory, no_log=False,
):
    collector = memory_cls.getObject(
        **target_collector_kwargs(package, device_id, platform, process)
    )
    if no_log:
        total, swap = collector.getProcessMemory(noLog=True)
    else:
        total, swap = collector.getProcessMemory()
    return {"totalPass": total, "swapPass": swap}


def read_memory_detail(
    package, device_id, platform, process=None, *,
    memory_cls=Memory, no_log=False,
):
    collector = memory_cls.getObject(
        **target_collector_kwargs(package, device_id, platform, process)
    )
    if no_log:
        return collector.getAndroidMemoryDetail(noLog=True)
    return collector.getAndroidMemoryDetail()


def sample_memory_detail(
    package, device_id, platform, process=None, *,
    memory_cls=Memory, no_log=False,
):
    detail = read_memory_detail(
        package, device_id, platform, process,
        memory_cls=memory_cls, no_log=no_log,
    )
    return {
        "available": detail is not None,
        "memory_detail": detail or empty_memory_detail(),
    }


def sample_fps(
    package, device_id, platform, *, surfaceview=True,
    fps_cls=FPS, no_log=False,
):
    collector = fps_cls.getObject(
        pkgName=package,
        deviceId=device_id,
        surfaceview=surfaceview,
        platform=platform,
    )
    sample = collector.getFPS(noLog=True) if no_log else collector.getFPS()
    if isinstance(sample, MetricSample):
        return {
            "fps": sample.value,
            "jank": None,
            "status": sample.status.value,
            "error": sample.error,
        }
    fps, jank = sample
    return {"fps": fps, "jank": jank}


def sample_gpu(
    package, device_id, platform, *, gpu_cls=GPU, no_log=False,
):
    collector = gpu_cls.getObject(
        pkgName=package,
        deviceId=device_id,
        platform=platform,
    )
    sample = collector.getGPU(noLog=True) if no_log else collector.getGPU()
    if isinstance(sample, MetricSample):
        return {
            "gpu": sample.value,
            "status": sample.status.value,
            "error": sample.error,
        }
    return {"gpu": sample}


def read_gpu_stats(
    package, device_id, platform, pid=None, *,
    gpu_stats_factory=create_gpu_stats,
):
    stats = gpu_stats_factory(
        deviceId=device_id,
        pkgName=package,
        pid=pid,
        platform=platform,
    )
    return stats.sample() or {}


def sample_gpu_stats(
    package, device_id, platform, pid=None, *,
    gpu_stats_factory=create_gpu_stats, store=None,
):
    data = read_gpu_stats(
        package, device_id, platform, pid=pid,
        gpu_stats_factory=gpu_stats_factory,
    )
    if data and store is not None:
        try:
            apm_time = datetime.datetime.now().strftime("%H:%M:%S.%f")
            store.add_json_log(
                os.path.join(store.report_dir, "gpu_stats.log"),
                apm_time,
                data,
            )
        except Exception as exc:
            logger.debug("gpu_stats logging failed: %s", exc)
    live = {}
    for key, sample in data.items():
        value = plottable_value(sample)
        if value is not None:
            live[key] = value
    return {"data": live}


def sample_network(
    package, device_id, platform, process=None, *, wifi=True,
    network_cls=Network, no_log=False,
):
    collector = network_cls.getObject(
        **target_collector_kwargs(package, device_id, platform, process)
    )
    data = collector.getNetWorkData(wifi=wifi, noLog=no_log)
    return {
        "upflow": data[0],
        "downflow": data[1],
        "source": getattr(collector, "last_source", None),
        "scope": getattr(collector, "last_scope", None),
        "sample_time": getattr(collector, "last_sample_time", None),
        "fallback_reason": getattr(collector, "fallback_reason", None),
    }


def sample_battery(
    device_id, platform, *, battery_cls=Battery, no_log=False,
):
    collector = battery_cls.getObject(deviceId=device_id, platform=platform)
    final = collector.getBattery(noLog=True) if no_log else collector.getBattery()
    if platform == Platform.Android:
        return {"level": final[0], "temperature": final[1]}
    return {
        "temperature": final[0],
        "current": final[1],
        "voltage": final[2],
        "power": final[3],
    }


def sample_disk(
    device_id, platform, *, disk_cls=Disk, no_log=False,
):
    collector = disk_cls.getObject(deviceId=device_id, platform=platform)
    value = collector.getDisk(noLog=True) if no_log else collector.getDisk()
    return {
        "available": True,
        "used": value.get("used"),
        "free": value.get("free"),
    }


def sample_file_io(
    package, device_id, platform, process=None, *,
    file_io_cls=FileIO, no_log=False,
):
    collector = file_io_cls.getObject(
        **target_collector_kwargs(package, device_id, platform, process)
    )
    data = collector.getFileIOData(noLog=no_log)
    return {
        "read": data[0],
        "write": data[1],
        "sample_time": getattr(collector, "last_sample_time", None),
        "source": getattr(collector, "last_source", None),
        "scope": getattr(collector, "last_scope", None),
        "fallback_reason": getattr(collector, "fallback_reason", None),
    }


def sample_thermal(
    device_id, platform, *, no_log=False, thermal_cls=ThermalSensor,
):
    collector = thermal_cls.getObject(deviceId=device_id, platform=platform)
    sensors = collector.getThermalTemp(noLog=no_log) or []
    return {"available": bool(sensors), "sensors": sensors}


def sample_energy(
    device_id, package, *, energy_cls=Energy,
):
    collector = energy_cls(deviceId=device_id, packageName=package)
    return {"value": collector.getEnergy()}
