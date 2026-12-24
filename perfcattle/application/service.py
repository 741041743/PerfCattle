"""In-process facade over the APM monitoring, Unity capture and report logic.

This module intentionally has no Flask (or ``perfcattle.view``) imports so the
desktop UI can drive the same application flows without starting a web server.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import shutil
import threading
import time

from logzero import logger

from perfcattle.application.events import AppEvent, EventBus
from perfcattle.application.models import (
    CaptureOptions,
    DeviceInfo,
    ReportData,
    ReportInfo,
    SessionInfo,
    TargetInfo,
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
from perfcattle.core.metrics import MetricSample, plottable_value
from perfcattle.core.platform import Platform
from perfcattle.core.selection_cache import ApmSelectionCache
from perfcattle.device.manager import Devices
from perfcattle.report.captures import SUFFIXES, capture_folder
from perfcattle.report.manager import ReportStore
from perfcattle.service.unity_capture import unity_capture
from perfcattle.tools.recording import Scrcpy

_MEMORY_DETAIL_KEYS = (
    "java_heap", "native_heap", "code_pss", "stack_pss",
    "graphics_pss", "private_pss", "system_pss",
)

_ANDROID_ONLY_METRICS = {"memory_detail", "cpu_core", "gpu_stats", "file_io"}
_IOS_ONLY_METRICS = {"energy"}

_STOP_JOIN_MIN_SECONDS = 2.0


# ----------------------------------------------------------- shared helpers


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
    if os.path.islink(target):
        # A symlinked scene would escape the report root.
        if os.path.dirname(os.path.realpath(target)) != os.path.realpath(root):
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
    ):
        self.devices = devices if devices is not None else Devices()
        self.store = store if store is not None else ReportStore()
        self.unity = unity if unity is not None else unity_capture
        self.selection_cache = (
            selection_cache if selection_cache is not None else ApmSelectionCache
        )
        self.events = event_bus if event_bus is not None else EventBus()
        self._lock = threading.RLock()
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
    def stopped(self):
        return not self.is_running

    @property
    def session(self):
        with self._lock:
            return self._session_info

    def _is_running_locked(self):
        return bool(
            self._thread is not None
            and self._thread.is_alive()
            and self._stop_event is not None
            and not self._stop_event.is_set()
        )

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
            result[0].packages = list(self.devices.getPkgname(first_id) or [])
            result[0].detail = dict(
                self.devices.getDeviceDetail(
                    deviceId=first_id, platform=platform
                )
                or {}
            )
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
        result[0].packages = list(self.devices.getPkgnameByiOS(first_id) or [])
        result[0].detail = dict(
            self.devices.getDeviceDetail(deviceId=first_id, platform=platform) or {}
        )
        return result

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

    def select_target(self, platform, device, package, process=None, *,
                      ios_targets=None):
        platform = _validate_platform(platform)
        device = _validate_device(device)
        package = _validate_package(package, platform)
        process_value = None
        if process is not None and str(process).strip():
            process_value = str(process).strip()
        try:
            device_id = self.devices.getIdbyDevice(device, platform)
        except Exception as exc:
            raise ValueError("unable to resolve device: {}".format(exc)) from exc
        if not device_id:
            raise ValueError("unable to resolve device: {}".format(device))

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
        try:
            device_id = self.devices.getIdbyDevice(device, platform)
        except Exception as exc:
            raise ValueError("unable to resolve device: {}".format(exc)) from exc
        if not device_id:
            raise ValueError("unable to resolve device: {}".format(device))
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

    def start_apm(self, options):
        target = self._resolve_capture_target(options)
        metrics = options.enabled_metrics()
        platform = target["platform"]
        active_metrics = (
            name for name, enabled in metrics.items()
            if enabled and self._metric_supported(name, platform)
        )
        active_metrics = list(active_metrics)

        with self._lock:
            if self._is_running_locked():
                raise RuntimeError(
                    "APM capture is already running; call stop_apm() first"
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
            thread = threading.Thread(
                target=self._sample_loop,
                args=(options, target, active_metrics, stop_event, session),
                name="perfcattle-apm-sampler",
                daemon=True,
            )
            self._thread = thread
            self._stop_event = stop_event
            self._options = options
            self._session_info = session
            self._target = target
            # Baselines mirror the UI's set/network, set/file_io, set/disk and
            # set/thermal calls before polling starts. Failures are logged but
            # must not prevent collection.
            if options.baselines:
                self._run_baselines(options, target, metrics)
            thread.start()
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

    def _sample_loop(self, options, target, metrics, stop_event, session):
        interval = target["interval"]
        while not stop_event.is_set():
            started = time.monotonic()
            for name in metrics:
                if stop_event.is_set():
                    break
                sampler = getattr(self, "_sample_" + name, None)
                if sampler is None:
                    continue
                try:
                    values = sampler(options, target)
                    if values is None or stop_event.is_set():
                        continue
                    self._publish_metric(name, values, options)
                except Exception as exc:
                    logger.warning("sampling %s failed: %s", name, exc)
                    self._publish(
                        "error",
                        {
                            "scope": "metric",
                            "metric": name,
                            "message": str(exc),
                            "error": str(exc),
                            "exception": type(exc).__name__,
                            "timestamp": time.time(),
                            "platform": options.platform,
                            "device": options.device,
                            "package": options.package,
                        },
                    )
            elapsed = time.monotonic() - started
            stop_event.wait(max(0.0, interval - elapsed))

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

    def _collector_kwargs(self, target):
        return target_collector_kwargs(
            target["package"], target["device_id"], target["platform"],
            target["process"],
        )

    def _sample_cpu(self, options, target):
        collector = CPU.getObject(**self._collector_kwargs(target))
        app_rate, sys_rate = collector.getCpuRate()
        return {"appCpuRate": app_rate, "systemCpuRate": sys_rate}

    def _sample_cpu_core(self, options, target):
        collector = CPU.getObject(**self._collector_kwargs(target))
        result = collector.getCoreCpuRate(cores=target.get("cores", 0))
        return {"coreCpuRate": list(result or [])}

    def _sample_memory(self, options, target):
        collector = Memory.getObject(**self._collector_kwargs(target))
        total, swap = collector.getProcessMemory()
        return {"totalPass": total, "swapPass": swap}

    def _sample_memory_detail(self, options, target):
        collector = Memory.getObject(**self._collector_kwargs(target))
        detail = collector.getAndroidMemoryDetail()
        return {
            "available": detail is not None,
            "memory_detail": detail or {key: None for key in _MEMORY_DETAIL_KEYS},
        }

    def _sample_fps(self, options, target):
        collector = FPS.getObject(
            pkgName=target["package"],
            deviceId=target["device_id"],
            surfaceview=options.surfaceview,
            platform=target["platform"],
        )
        sample = collector.getFPS()
        if isinstance(sample, MetricSample):
            return {
                "fps": sample.value,
                "jank": None,
                "status": sample.status.value,
                "error": sample.error,
            }
        fps, jank = sample
        return {"fps": fps, "jank": jank}

    def _sample_gpu(self, options, target):
        collector = GPU.getObject(
            pkgName=target["package"],
            deviceId=target["device_id"],
            platform=target["platform"],
        )
        sample = collector.getGPU()
        if isinstance(sample, MetricSample):
            return {
                "gpu": sample.value,
                "status": sample.status.value,
                "error": sample.error,
            }
        return {"gpu": sample}

    def _sample_gpu_stats(self, options, target):
        stats = create_gpu_stats(
            deviceId=target["device_id"],
            pkgName=target["package"],
            pid=target.get("pid"),
            platform=target["platform"],
        )
        data = stats.sample() or {}
        if data:
            try:
                apm_time = datetime.datetime.now().strftime("%H:%M:%S.%f")
                self.store.add_json_log(
                    os.path.join(self.store.report_dir, "gpu_stats.log"),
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

    def _sample_network(self, options, target):
        collector = Network.getObject(**self._collector_kwargs(target))
        data = collector.getNetWorkData(wifi=options.wifi, noLog=False)
        return {
            "upflow": data[0],
            "downflow": data[1],
            "source": getattr(collector, "last_source", None),
            "scope": getattr(collector, "last_scope", None),
            "sample_time": getattr(collector, "last_sample_time", None),
            "fallback_reason": getattr(collector, "fallback_reason", None),
        }

    def _sample_battery(self, options, target):
        collector = Battery.getObject(
            deviceId=target["device_id"], platform=target["platform"]
        )
        final = collector.getBattery()
        if target["platform"] == Platform.Android:
            return {"level": final[0], "temperature": final[1]}
        return {
            "temperature": final[0],
            "current": final[1],
            "voltage": final[2],
            "power": final[3],
        }

    def _sample_disk(self, options, target):
        collector = Disk.getObject(
            deviceId=target["device_id"], platform=target["platform"]
        )
        value = collector.getDisk()
        return {
            "available": True,
            "used": value.get("used"),
            "free": value.get("free"),
        }

    def _sample_file_io(self, options, target):
        collector = FileIO.getObject(**self._collector_kwargs(target))
        data = collector.getFileIOData(noLog=False)
        return {
            "read": data[0],
            "write": data[1],
            "sample_time": getattr(collector, "last_sample_time", None),
            "source": getattr(collector, "last_source", None),
            "scope": getattr(collector, "last_scope", None),
            "fallback_reason": getattr(collector, "fallback_reason", None),
        }

    def _sample_thermal(self, options, target):
        collector = ThermalSensor.getObject(
            deviceId=target["device_id"], platform=target["platform"]
        )
        sensors = collector.getThermalTemp(noLog=False) or []
        return {"available": bool(sensors), "sensors": sensors}

    def _sample_energy(self, options, target):
        collector = Energy(
            deviceId=target["device_id"], packageName=target["package"]
        )
        return {"value": collector.getEnergy()}

    # ------------------------------------------------------------ stop

    def stop_apm(self):
        with self._lock:
            thread = self._thread
            stop_event = self._stop_event
            options = self._options
            session = self._session_info
            target = self._target
            active = session is not None and options is not None and target is not None
            if not active:
                return self._last_report or ReportInfo()
            if stop_event is not None:
                stop_event.set()

        # Join outside the service lock so callbacks triggered by the sampler
        # can safely call back into the service.
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            timeout = max(
                _STOP_JOIN_MIN_SECONDS,
                float(options.interval) * 3.0 + 2.0,
            )
            thread.join(timeout)
            if thread.is_alive():
                logger.warning(
                    "APM sampler thread did not exit within %.1fs", timeout
                )

        with self._lock:
            self._thread = None
            self._stop_event = None
            self._options = None
            self._session_info = None
            self._target = None

        try:
            info = self.finalize_report(
                platform=target["platform"],
                device=target["device"],
                package=target["package"],
                process=target["process"] or "",
                model=options.model,
                cores=target.get("cores", 0),
                wifi=options.wifi,
                record=options.record,
                thermal=options.thermal,
                device_id=target["device_id"],
            )
        except Exception as exc:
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
            with self._lock:
                session.running = False
            raise

        with self._lock:
            session.running = False
            session.scene = info.scene
            self._last_report = info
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
    ):
        """Archive the current collection exactly like ``/apm/create/report``."""
        platform = _validate_platform(platform)
        video = 0
        if platform == Platform.iOS:
            IOSPerformance.stop_requests()
        if platform == Platform.Android and model == "normal":
            resolved_id = device_id or self.devices.getIdbyDevice(device, platform)
            if recover_battery:
                battery = Battery.getObject(deviceId=resolved_id)
                battery.recoverBattery()
            pid, process_name = android_process(platform, process)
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
            disk = Disk.getObject(deviceId=resolved_id)
            disk.setCurrentDisk()
            file_io = FileIO.getObject(
                pkgName=package,
                deviceId=resolved_id,
                platform=platform,
                pid=pid,
                processName=process_name,
            )
            file_io.stop()
            if thermal:
                thermal_collector = ThermalSensor.getObject(deviceId=resolved_id)
                thermal_collector.setCurrentThermalTemp()
            if record:
                video = 1 if Scrcpy.stop_record() else 0
            clear_collector_sessions()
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
            if not os.path.isdir(path) or os.path.islink(path):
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
