"""Application service facade tests (no Flask / no real device required)."""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from perfcattle.application import (
    AppEvent,
    CaptureOptions,
    DeviceInfo,
    PerfCattleService,
    ReportData,
    ReportInfo,
    SessionInfo,
    TargetInfo,
)
from perfcattle.core.metrics import MetricSample
from perfcattle.core.selection_cache import ApmSelectionCache


REPO_ROOT = Path(__file__).resolve().parents[1]
service_module = importlib.import_module("perfcattle.application.service")


# --------------------------------------------------------------------- fakes


class FakeDevices:
    def __init__(self):
        self.calls = []
        self.device_id = "device-1"
        self.cpu_cores = 2
        self.android_ids = []
        self.android_displays = []
        self.android_packages = {}
        self.ios_ids = []
        self.ios_packages = {}
        self.details = {}
        self.error = None

    def _maybe_fail(self):
        if self.error is not None:
            raise self.error

    def getIdbyDevice(self, device, platform):
        self.calls.append(("getIdbyDevice", device, platform))
        self._maybe_fail()
        return self.device_id

    def getCpuCores(self, deviceId):
        self.calls.append(("getCpuCores", deviceId))
        return self.cpu_cores

    def getDeviceIds(self):
        self.calls.append(("getDeviceIds",))
        self._maybe_fail()
        return list(self.android_ids)

    def getDevices(self):
        self.calls.append(("getDevices",))
        self._maybe_fail()
        return list(self.android_displays)

    def getPkgname(self, deviceId):
        self.calls.append(("getPkgname", deviceId))
        return list(self.android_packages.get(deviceId, []))

    def getDeviceInfoByiOS(self):
        self.calls.append(("getDeviceInfoByiOS",))
        self._maybe_fail()
        return list(self.ios_ids)

    def getPkgnameByiOS(self, udid):
        self.calls.append(("getPkgnameByiOS", udid))
        return list(self.ios_packages.get(udid, []))

    def getDeviceDetail(self, deviceId, platform):
        self.calls.append(("getDeviceDetail", deviceId, platform))
        return dict(self.details.get(deviceId, {}))


class FakeStore:
    def __init__(self, report_dir):
        self.report_dir = str(report_dir)
        self.calls = []
        self.scene = "apm_test_scene"
        self.export_result = None
        self.log_payloads = {}
        self.result_data = {}

    def clear_file(self):
        self.calls.append(("clear_file",))

    def begin_session(self):
        self.calls.append(("begin_session",))
        os.makedirs(self.report_dir, exist_ok=True)
        scene_path = os.path.join(self.report_dir, "apm_session.json")
        with open(scene_path, "w", encoding="utf-8") as fp:
            json.dump({"clock": "10:00:00.000000"}, fp)
        return True

    def record_net(self, kind, send, recv):
        self.calls.append(("record_net", kind, send, recv))

    def add_json_log(self, path, log_time, value):
        self.calls.append(("add_json_log", os.path.basename(path), value))

    def make_report(self, **kwargs):
        self.calls.append(("make_report", kwargs))
        return self.scene

    def read_result(self, scene):
        self.calls.append(("read_result", scene))
        if scene in self.result_data:
            return dict(self.result_data[scene])
        path = os.path.join(self.report_dir, scene, "result.json")
        with open(path, encoding="utf-8") as fp:
            return json.load(fp)

    def export_report(self, platform, scene, max_frames=None, top_markers=None,
                      slow_frames=None):
        self.calls.append(
            ("export_report", platform, scene, max_frames, top_markers, slow_frames)
        )
        if self.export_result is not None:
            return dict(self.export_result)
        scene_dir = os.path.join(self.report_dir, scene)
        artifact = os.path.join(scene_dir, f"{scene}_export.zip")
        with open(artifact, "wb") as fp:
            fp.write(b"PK fake export")
        return {
            "status": 1,
            "msg": "success",
            "path": artifact,
            "package": True,
        }

    def getCpuLog(self, platform, scene):
        self.calls.append(("getCpuLog", platform, scene))
        return self.log_payloads.get("cpu", {"cpuAppData": [], "cpuSystemData": []})

    def getMemLog(self, platform, scene):
        self.calls.append(("getMemLog", platform, scene))
        return self.log_payloads.get("mem", {"memData": [], "swapData": []})

    def scene_time_range(self, scene):
        return {"min": 0.0, "max": 2.0}


class FakeUnity:
    def __init__(self):
        self.calls = []
        self.status_result = {"status": 1, "available": True, "files": []}
        self.capture_result = {"status": 1, "frames": 1, "captures": []}
        self.capture_error = None
        self.status_error = None

    def status(self):
        self.calls.append(("status",))
        if self.status_error is not None:
            raise self.status_error
        return dict(self.status_result)

    def frame_debugger_capture(self, **kwargs):
        self.calls.append(("frame_debugger_capture", kwargs))
        if self.capture_error is not None:
            raise self.capture_error
        return dict(self.capture_result)

    def stop(self, *args, **kwargs):
        self.calls.append(("stop", args, kwargs))
        return {"status": 1, "files": []}

    def finalize(self):
        self.calls.append(("finalize",))
        return None


class FakeSelectionCache:
    def __init__(self):
        self.saved = []
        self.cache = {}

    def save_selection(self, platform, device, package_name=None, process_name=None,
                       ios_targets=None):
        self.saved.append(
            {
                "platform": platform,
                "device": device,
                "package_name": package_name,
                "process_name": process_name,
                "ios_targets": ios_targets,
            }
        )
        entry = {}
        if package_name is not None:
            entry["packageName"] = str(package_name).strip()
        if process_name:
            entry["processName"] = str(process_name).strip()
        self.cache = {
            platform: {
                "lastDevice": device,
                "devices": {device: entry},
            }
        }
        return self.cache


# ------------------------------------------------------- collector fakes


class FakeCPU:
    cleared = 0
    last_kwargs = None
    rate = (12.5, 34.0)
    core_rate = [10.0, 20.0]
    error = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        cls.last_kwargs = kwargs
        if cls.error is not None:
            raise cls.error
        return cls()

    def getCpuRate(self, noLog=False, unified=False):
        return type(self).rate

    def getCoreCpuRate(self, cores=0, noLog=False, unified=False):
        return list(type(self).core_rate)


class FakeMemory:
    cleared = 0
    last_kwargs = None
    memory = (100, 20)
    detail = {"java_heap": 1, "native_heap": 2}
    error = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        cls.last_kwargs = kwargs
        if cls.error is not None:
            raise cls.error
        return cls()

    def getProcessMemory(self, noLog=False, unified=False):
        return type(self).memory

    def getAndroidMemoryDetail(self, noLog=False):
        return type(self).detail


class FakeFPS:
    cleared = 0
    last_kwargs = None
    result = (60, 2)
    error = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        cls.last_kwargs = kwargs
        if cls.error is not None:
            raise cls.error
        return cls()

    def getFPS(self, noLog=False):
        return type(self).result


class FakeGPU:
    cleared = 0
    last_kwargs = None
    result = 45.0
    error = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        cls.last_kwargs = kwargs
        if cls.error is not None:
            raise cls.error
        return cls()

    def getGPU(self, noLog=False):
        return type(self).result


class FakeNetwork:
    cleared = 0
    last_kwargs = None
    baseline = (1000, 2000)
    data = (10, 20)
    error = None
    last_source = "proc"
    last_scope = "uid"
    last_sample_time = 1234.5
    fallback_reason = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        cls.last_kwargs = kwargs
        if cls.error is not None:
            raise cls.error
        return cls()

    def setAndroidNet(self, wifi=True):
        return type(self).baseline

    def getNetWorkData(self, wifi=True, noLog=False, unified=False):
        return type(self).data


class FakeBattery:
    cleared = 0
    result_android = (80, 30.5)
    result_ios = (30.5, 100, 4000, 400)
    recovered = 0
    error = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        if cls.error is not None:
            raise cls.error
        return cls()

    def recoverBattery(self):
        type(self).recovered += 1

    def getBattery(self, noLog=False):
        platform = getattr(self, "platform", "Android")
        return type(self).result_ios if platform == "iOS" else type(self).result_android


class FakeDisk:
    cleared = 0
    data = {"used": 1000, "free": 2000, "disk_size": 3000}
    error = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        if cls.error is not None:
            raise cls.error
        return cls()

    def setInitialDisk(self):
        return None

    def setCurrentDisk(self):
        return None

    def getDisk(self, noLog=False, unified=False):
        return dict(type(self).data)


class FakeFileIO:
    cleared = 0
    last_kwargs = None
    data = (5, 7)
    error = None
    last_sample_time = 2222.0
    last_source = "storaged"
    last_scope = "package"
    fallback_reason = None
    stopped = 0

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        cls.last_kwargs = kwargs
        if cls.error is not None:
            raise cls.error
        return cls()

    def setAndroidFileIO(self):
        return (0, 0)

    def getFileIOData(self, noLog=False, unified=False):
        return type(self).data

    def stop(self):
        type(self).stopped += 1


class FakeThermal:
    cleared = 0
    sensors = [{"name": "CPU", "temp": "45000"}]
    error = None

    @classmethod
    def clear(cls):
        cls.cleared += 1

    @classmethod
    def getObject(cls, *args, **kwargs):
        if cls.error is not None:
            raise cls.error
        return cls()

    def setInitalThermalTemp(self):
        return None

    def setCurrentThermalTemp(self):
        return None

    def getThermalTemp(self, noLog=True, unified=False):
        return list(type(self).sensors)


class FakeEnergy:
    result = {"energy.cost": 1.5, "energy.cpu.cost": 0.5}

    def __init__(self, deviceId=None, packageName=None):
        self.deviceId = deviceId
        self.packageName = packageName

    def getEnergy(self):
        return dict(type(self).result)


class FakeGpuStats:
    sample_result = {
        "gpu_clock": MetricSample.ok("gpu_clock", 587.0, unit="MHz").to_dict(),
        "gpu_bw_read": MetricSample.ok("gpu_bw_read", 1205.4, unit="MB/s").to_dict(),
        "gpu_temp": {
            "metric": "gpu_temp", "value": None, "unit": "celsius",
            "status": "permission_denied", "source": None, "scope": None,
            "aggregation": None, "sample_epoch_ms": None,
            "sample_monotonic_ns": None, "collected_epoch_ms": None,
            "latency_ms": None, "cached": False, "stale_age_ms": None,
            "error": "denied",
        },
    }

    def sample(self):
        return dict(type(self).sample_result)


class FakeScrcpy:
    stop_result = False

    @classmethod
    def stop_record(cls):
        return cls.stop_result


@pytest.fixture
def fake_collectors(monkeypatch):
    """Patch every collector class used by the service sampling loop."""
    classes = {
        "CPU": FakeCPU,
        "Memory": FakeMemory,
        "FPS": FakeFPS,
        "GPU": FakeGPU,
        "Network": FakeNetwork,
        "Battery": FakeBattery,
        "Disk": FakeDisk,
        "FileIO": FakeFileIO,
        "ThermalSensor": FakeThermal,
    }
    for name, cls in classes.items():
        # Reset class-level state between tests.
        cls.error = None
        cls.cleared = 0
        if hasattr(cls, "last_kwargs"):
            cls.last_kwargs = None
        monkeypatch.setattr(service_module, name, cls)
    monkeypatch.setattr(service_module, "Energy", FakeEnergy)
    monkeypatch.setattr(
        service_module, "create_gpu_stats",
        lambda **kwargs: FakeGpuStats(),
    )
    monkeypatch.setattr(service_module, "clear_gpu_stats", lambda: None)
    monkeypatch.setattr(service_module, "Scrcpy", FakeScrcpy)
    return classes


def make_service(tmp_path, devices=None, store=None, unity=None, selection_cache=None):
    devices = devices or FakeDevices()
    store = store or FakeStore(tmp_path / "report")
    unity = unity or FakeUnity()
    service = PerfCattleService(
        devices=devices,
        store=store,
        unity=unity,
        selection_cache=selection_cache or FakeSelectionCache(),
    )
    return service, devices, store, unity


def wait_for(predicate, timeout=3.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# --------------------------------------------------------------- events


def test_subscribe_unsubscribe_multiple_subscribers_and_failure_isolation(tmp_path):
    service, _, _, unity = make_service(tmp_path)
    received = []
    second = []
    failures = []

    def good(event):
        received.append(event)

    def broken(event):
        failures.append(event)
        raise RuntimeError("callback exploded")

    unsubscribe = service.subscribe(good)
    service.subscribe(broken)
    service.subscribe(second.append)

    assert service.unity_status() == unity.status_result
    assert received and second and failures
    assert received[0] is failures[0]
    assert received[0].kind == "unity_status"
    assert received[0].payload == unity.status_result
    assert isinstance(received[0].timestamp, float)

    unsubscribe()
    received.clear()
    service.unity_status()
    assert received == []
    assert len(second) == 2


def test_event_bus_publish_is_thread_safe_and_callbacks_run_outside_lock():
    bus = service_module.EventBus()
    events = []
    lock = threading.Lock()

    def callback(event):
        with lock:
            events.append(event)
        # Re-entering subscribe from inside a callback must not deadlock.
        bus.subscribe(lambda _event: None)

    bus.subscribe(callback)

    def worker(index):
        for item in range(25):
            bus.publish("metric", {"metric": "cpu", "index": index * 25 + item})

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(events) == 100
    assert all(isinstance(event, AppEvent) for event in events)


def test_subscribe_rejects_non_callable(tmp_path):
    service, _, _, _ = make_service(tmp_path)
    with pytest.raises(TypeError):
        service.subscribe(None)


# ------------------------------------------------------------- devices


def test_list_devices_maps_android_devices_with_details(tmp_path):
    devices = FakeDevices()
    devices.android_ids = ["serial-a", "serial-b"]
    devices.android_displays = ["serial-a(Pixel 8)", "serial-b(Redmi)"]
    devices.android_packages = {"serial-a": ["com.example.a", "com.example.b"]}
    devices.details = {"serial-a": {"name": "Pixel 8", "brand": "Google"}}
    service, _, _, _ = make_service(tmp_path, devices=devices)

    result = service.list_devices("Android")

    assert [item.device_id for item in result] == ["serial-a", "serial-b"]
    assert all(isinstance(item, DeviceInfo) for item in result)
    assert result[0].platform == "Android"
    assert result[0].display_name == "serial-a(Pixel 8)"
    assert result[0].name == "Pixel 8"
    assert result[0].packages == ["com.example.a", "com.example.b"]
    assert result[0].detail == {"name": "Pixel 8", "brand": "Google"}
    assert result[1].display_name == "serial-b(Redmi)"
    assert result[1].packages == []
    assert result[1].detail == {}
    assert ("getPkgname", "serial-a") in devices.calls
    assert ("getPkgname", "serial-b") not in devices.calls


def test_list_devices_maps_ios_devices_with_details(tmp_path):
    devices = FakeDevices()
    devices.ios_ids = ["00008110-001A"]
    devices.ios_packages = {"00008110-001A": ["com.example.ios"]}
    devices.details = {"00008110-001A": {"name": "iPhone 15"}}
    service, _, _, _ = make_service(tmp_path, devices=devices)

    result = service.list_devices("iOS")

    assert len(result) == 1
    assert result[0].device_id == "00008110-001A"
    assert result[0].display_name == "00008110-001A"
    assert result[0].packages == ["com.example.ios"]
    assert result[0].detail == {"name": "iPhone 15"}


def test_list_devices_empty_and_error_and_invalid_platform(tmp_path):
    devices = FakeDevices()
    service, _, _, _ = make_service(tmp_path, devices=devices)
    assert service.list_devices("Android") == []
    assert service.list_devices("iOS") == []

    with pytest.raises(ValueError, match="platform"):
        service.list_devices("Windows")

    devices.error = RuntimeError("adb server not running")
    with pytest.raises(RuntimeError, match="adb server not running"):
        service.list_devices("Android")


# --------------------------------------------------------- select target


def test_select_target_validates_resolves_and_persists_selection(tmp_path):
    devices = FakeDevices()
    devices.device_id = "resolved-serial"
    cache = FakeSelectionCache()
    service, _, _, _ = make_service(
        tmp_path, devices=devices, selection_cache=cache
    )

    target = service.select_target(
        "Android", "Pixel(Pixel 8)", "com.example.app", "123:com.example.app:remote"
    )

    assert isinstance(target, TargetInfo)
    assert target.platform == "Android"
    assert target.device == "Pixel(Pixel 8)"
    assert target.device_id == "resolved-serial"
    assert target.package == "com.example.app"
    assert target.process == "123:com.example.app:remote"
    assert target.pid == "123"
    assert target.process_name == "com.example.app:remote"
    assert target.selection["packageName"] == "com.example.app"
    assert cache.saved == [
        {
            "platform": "Android",
            "device": "Pixel(Pixel 8)",
            "package_name": "com.example.app",
            "process_name": "123:com.example.app:remote",
            "ios_targets": None,
        }
    ]


def test_select_target_persists_to_selection_cache_file(tmp_path, monkeypatch):
    cache_path = tmp_path / "apm_selection.json"
    monkeypatch.setattr(ApmSelectionCache, "CACHE_PATH", str(cache_path))
    devices = FakeDevices()
    devices.device_id = "serial-1"
    service, _, _, _ = make_service(tmp_path, devices=devices, selection_cache=ApmSelectionCache)

    target = service.select_target("Android", "serial-1(Phone)", "com.example.app")

    assert target.selection["packageName"] == "com.example.app"
    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert saved["Android"]["devices"]["serial-1(Phone)"]["packageName"] == "com.example.app"


@pytest.mark.parametrize(
    "platform,device,package",
    [
        ("Windows", "dev", "com.example"),
        ("Android", "", "com.example"),
        ("Android", "dev", ""),
        ("Android", "dev", "   "),
        ("Android", "dev", "bad package"),
        ("iOS", "udid", "x" * 256),
    ],
)
def test_select_target_rejects_invalid_input(tmp_path, platform, device, package):
    cache = FakeSelectionCache()
    service, _, _, _ = make_service(tmp_path, selection_cache=cache)

    with pytest.raises(ValueError):
        service.select_target(platform, device, package)
    assert cache.saved == []


def test_select_target_reports_device_lookup_failure_as_value_error(tmp_path):
    devices = FakeDevices()
    devices.error = Exception("device disconnected")
    service, _, _, _ = make_service(tmp_path, devices=devices)

    with pytest.raises(ValueError, match="device"):
        service.select_target("Android", "dev(Phone)", "com.example")


# ------------------------------------------------------------ APM flow


def test_start_apm_samples_collectors_and_publishes_metric_events(
    tmp_path, fake_collectors
):
    service, devices, store, _ = make_service(tmp_path)
    events = []
    both_metrics = threading.Event()

    def on_event(event):
        events.append(event)
        if event.kind == "metric":
            seen = {
                item.payload.get("metric")
                for item in events
                if item.kind == "metric"
            }
            if {"cpu", "memory"}.issubset(seen):
                both_metrics.set()

    service.subscribe(on_event)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        process="123:com.example.app",
        interval=0.02,
        metrics={"cpu": True, "memory": True},
        baselines=False,
    )

    session = service.start_apm(options)

    try:
        assert isinstance(session, SessionInfo)
        assert session.running is True
        assert session.is_running is True
        assert session.stopped is False
        assert session.device_id == "device-1"
        assert session.package == "com.example.app"
        assert session.metrics == ["cpu", "memory"]
        assert service.is_running is True
        assert service.stopped is False
        assert wait_for(both_metrics.is_set)
        assert ("clear_file",) in store.calls
        assert ("begin_session",) in store.calls

        cpu_events = [
            event for event in events
            if event.kind == "metric" and event.payload["metric"] == "cpu"
        ]
        mem_events = [
            event for event in events
            if event.kind == "metric" and event.payload["metric"] == "memory"
        ]
        assert cpu_events and mem_events
        payload = cpu_events[0].payload
        assert payload["values"] == {"appCpuRate": 12.5, "systemCpuRate": 34.0}
        assert isinstance(payload["timestamp"], float)
        assert payload["platform"] == "Android"
        assert payload["device"] == "Pixel(Pixel 8)"
        assert payload["package"] == "com.example.app"
        assert mem_events[0].payload["values"] == {
            "totalPass": 100,
            "swapPass": 20,
        }
        # Same target kwargs contract as the Flask routes.
        assert FakeCPU.last_kwargs == {
            "pkgName": "com.example.app",
            "deviceId": "device-1",
            "platform": "Android",
            "pid": "123",
            "processName": "com.example.app",
        }
        assert FakeMemory.last_kwargs == FakeCPU.last_kwargs
    finally:
        service.stop_apm()


def test_start_apm_publishes_error_event_on_collector_failure_and_keeps_running(
    tmp_path, fake_collectors
):
    service, _, _, _ = make_service(tmp_path)
    events = []
    cpu_seen = threading.Event()
    error_seen = threading.Event()

    def on_event(event):
        events.append(event)
        if event.kind == "metric" and event.payload.get("metric") == "cpu":
            cpu_seen.set()
        if event.kind == "error" and event.payload.get("metric") == "memory":
            error_seen.set()

    service.subscribe(on_event)
    FakeMemory.error = RuntimeError("memory sampler exploded")
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True, "memory": True},
        baselines=False,
    )
    service.start_apm(options)
    try:
        assert wait_for(cpu_seen.is_set)
        assert wait_for(error_seen.is_set)
        error_event = next(
            event for event in events
            if event.kind == "error" and event.payload.get("metric") == "memory"
        )
        assert error_event.payload["scope"] == "metric"
        assert "memory sampler exploded" in error_event.payload["error"]
        assert service.is_running is True
    finally:
        service.stop_apm()


def test_start_apm_samples_all_metric_shapes(tmp_path, fake_collectors):
    service, _, store, _ = make_service(tmp_path)
    seen = {}
    done = threading.Event()

    def on_event(event):
        if event.kind == "metric":
            seen[event.payload["metric"]] = event.payload["values"]
            required = {"cpu", "memory", "fps", "gpu", "network", "battery",
                        "disk", "file_io", "thermal"}
            if required.issubset(seen):
                done.set()

    service.subscribe(on_event)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        cores=2,
        metrics={
            "cpu": True, "memory": True, "fps": True, "gpu": True,
            "network": True, "battery": True, "disk": True,
            "file_io": True, "thermal": True,
        },
        baselines=False,
    )
    service.start_apm(options)
    try:
        assert wait_for(done.is_set)
        assert seen["cpu"] == {"appCpuRate": 12.5, "systemCpuRate": 34.0}
        assert seen["memory"] == {"totalPass": 100, "swapPass": 20}
        assert seen["fps"] == {"fps": 60, "jank": 2}
        assert seen["gpu"]["gpu"] == 45.0
        assert seen["network"]["upflow"] == 10
        assert seen["network"]["downflow"] == 20
        assert seen["network"]["source"] == "proc"
        assert seen["battery"] == {"level": 80, "temperature": 30.5}
        assert seen["disk"]["available"] is True
        assert seen["disk"]["used"] == 1000
        assert seen["disk"]["free"] == 2000
        assert seen["file_io"]["read"] == 5
        assert seen["file_io"]["write"] == 7
        assert seen["thermal"]["available"] is True
        assert seen["thermal"]["sensors"] == [{"name": "CPU", "temp": "45000"}]
    finally:
        service.stop_apm()


def test_start_apm_runs_baselines_for_enabled_metrics(tmp_path, fake_collectors):
    service, _, store, _ = make_service(tmp_path)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        process="123:com.example.app",
        interval=0.5,
        metrics={"network": True, "disk": True, "file_io": True, "thermal": True},
        thermal=True,
        baselines=True,
    )
    service.start_apm(options)
    try:
        assert ("record_net", "pre", 1000, 2000) in store.calls
        assert FakeFileIO.last_kwargs["pkgName"] == "com.example.app"
    finally:
        service.stop_apm()


def test_start_twice_raises_and_stop_returns_report_info(tmp_path, fake_collectors):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = {
        "app": "com.example.app",
        "platform": "Android",
        "devices": "Pixel(Pixel 8)",
        "ctime": "2026-01-01-00-00-00",
        "model": "normal",
        "video": 0,
    }
    service, devices, store, unity = make_service(tmp_path, store=store)
    events = []
    service.subscribe(events.append)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.5,
        metrics={"cpu": True},
        baselines=False,
    )
    session = service.start_apm(options)

    with pytest.raises(RuntimeError, match="already running"):
        service.start_apm(options)

    report = service.stop_apm()

    assert isinstance(report, ReportInfo)
    assert report.scene == "apm_test_scene"
    assert report.app == "com.example.app"
    assert report.platform == "Android"
    assert report.devices == "Pixel(Pixel 8)"
    assert report.ctime == "2026-01-01-00-00-00"
    assert report.path.endswith(os.path.join("report", "apm_test_scene"))
    assert service.is_running is False
    assert service.stopped is True
    assert session.running is False
    assert session.scene == "apm_test_scene"
    assert any(
        kind == "make_report" for kind, *_rest in [
            item if isinstance(item, tuple) else (item,) for item in store.calls
        ]
    )
    make_call = [item for item in store.calls if item[0] == "make_report"][0]
    assert make_call[1]["app"] == "com.example.app"
    assert make_call[1]["devices"] == "Pixel(Pixel 8)"
    assert make_call[1]["platform"] == "Android"
    assert ("record_net", "end", 1000, 2000) in store.calls
    assert FakeFileIO.stopped >= 1
    assert ("finalize",) in unity.calls
    complete = [event for event in events if event.kind == "report_complete"]
    assert len(complete) == 1
    assert complete[0].payload["scene"] == "apm_test_scene"
    assert complete[0].payload["report"].scene == "apm_test_scene"


def test_stop_apm_when_idle_returns_empty_report_info(tmp_path, fake_collectors):
    service, _, store, unity = make_service(tmp_path)
    events = []
    service.subscribe(events.append)

    report = service.stop_apm()

    assert isinstance(report, ReportInfo)
    assert report.scene == ""
    assert events == []
    assert not any(call[0] == "make_report" for call in store.calls)
    assert not unity.calls


def test_start_apm_validates_options_and_interval(tmp_path, fake_collectors):
    service, _, _, _ = make_service(tmp_path)

    with pytest.raises(ValueError):
        service.start_apm(CaptureOptions(platform="Windows", device="d", package="p"))
    with pytest.raises(ValueError):
        service.start_apm(CaptureOptions(platform="Android", device="", package="p"))
    with pytest.raises(ValueError):
        service.start_apm(CaptureOptions(platform="Android", device="d", package=""))
    with pytest.raises(ValueError):
        service.start_apm(
            CaptureOptions(platform="Android", device="d", package="p", interval=0)
        )
    with pytest.raises(ValueError):
        service.start_apm(
            CaptureOptions(
                platform="Android", device="d", package="p",
                metrics={"does_not_exist": True},
            )
        )


# --------------------------------------------------------------- Unity


def test_unity_status_delegates_and_publishes_event(tmp_path):
    unity = FakeUnity()
    service, _, _, _ = make_service(tmp_path, unity=unity)
    events = []
    service.subscribe(events.append)

    result = service.unity_status()

    assert result == unity.status_result
    assert unity.calls == [("status",)]
    assert [event.kind for event in events] == ["unity_status"]
    assert events[0].payload == unity.status_result


def test_unity_status_error_publishes_error_event(tmp_path):
    unity = FakeUnity()
    unity.status_error = RuntimeError("unity down")
    service, _, _, _ = make_service(tmp_path, unity=unity)
    events = []
    service.subscribe(events.append)

    with pytest.raises(RuntimeError, match="unity down"):
        service.unity_status()

    assert any(event.kind == "error" for event in events)


def test_capture_unity_frame_delegates_and_publishes_progress(tmp_path):
    unity = FakeUnity()
    unity.capture_result = {"status": 1, "frames": 2, "captures": [{"name": "a"}]}
    service, _, _, _ = make_service(tmp_path, unity=unity)
    events = []
    service.subscribe(events.append)

    result = service.capture_unity_frame(frames=2, timeout=4.5)

    assert result == unity.capture_result
    assert unity.calls == [
        ("frame_debugger_capture", {"frames": 2, "timeout": 4.5})
    ]
    progress = [event for event in events if event.kind == "capture_progress"]
    assert [event.payload["phase"] for event in progress] == ["started", "completed"]
    assert progress[0].payload["frames"] == 2
    assert progress[0].payload["timeout"] == 4.5
    assert progress[1].payload["result"] == unity.capture_result
    assert progress[1].payload["success"] is True


def test_capture_unity_frame_omits_frames_when_none_and_defaults_to_one(tmp_path):
    unity = FakeUnity()
    service, _, _, _ = make_service(tmp_path, unity=unity)

    service.capture_unity_frame(frames=None, timeout=3)
    service.capture_unity_frame()

    assert unity.calls == [
        ("frame_debugger_capture", {"timeout": 3.0}),
        ("frame_debugger_capture", {"frames": 1, "timeout": 10.0}),
    ]


def test_capture_unity_frame_failure_publishes_error_and_progress(tmp_path):
    unity = FakeUnity()
    unity.capture_error = RuntimeError("no player")
    service, _, _, _ = make_service(tmp_path, unity=unity)
    events = []
    service.subscribe(events.append)

    with pytest.raises(RuntimeError, match="no player"):
        service.capture_unity_frame(frames=1, timeout=2)

    progress = [event for event in events if event.kind == "capture_progress"]
    assert progress[-1].payload["phase"] == "failed"
    assert "no player" in progress[-1].payload["error"]
    assert any(event.kind == "error" for event in events)


def test_capture_unity_frame_rejects_bad_frames(tmp_path):
    service, _, _, _ = make_service(tmp_path)
    with pytest.raises(ValueError, match="integer"):
        service.capture_unity_frame(frames="many")


# ------------------------------------------------------------- reports


def _write_scene(report_dir, scene, app="com.example", platform="Android",
                 ctime="2026-01-01-00-00-00", extra_result=None):
    scene_dir = Path(report_dir) / scene
    scene_dir.mkdir(parents=True, exist_ok=True)
    result = {
        "app": app,
        "platform": platform,
        "model": "normal",
        "devices": "Pixel(Pixel 8)",
        "ctime": ctime,
        "video": 0,
        "cores": 8,
    }
    if extra_result:
        result.update(extra_result)
    (scene_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
    (scene_dir / "cpu_app.log").write_text(
        "10:00:00=10.0\n10:00:01=20.0\n", encoding="utf-8"
    )
    (scene_dir / "cpu_sys.log").write_text(
        "10:00:00=30.0\n10:00:01=40.0\n", encoding="utf-8"
    )
    (scene_dir / "mem_total.log").write_text(
        "10:00:00=100\n10:00:01=110\n", encoding="utf-8"
    )
    (scene_dir / "fps.log").write_text(
        "10:00:00=60\n10:00:01=58\n", encoding="utf-8"
    )
    return scene_dir


def _real_store(report_dir):
    from perfcattle.report.manager import ReportStore

    store = ReportStore()
    store.report_dir = str(report_dir)
    store._log_io.report_dir = str(report_dir)
    return store


def test_list_reports_orders_newest_first_and_skips_broken_entries(tmp_path):
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    _write_scene(report_dir, "scene_old", ctime="2026-01-01-00-00-00")
    _write_scene(report_dir, "scene_new", ctime="2026-02-01-00-00-00")
    (report_dir / "stray.txt").write_text("not a scene", encoding="utf-8")
    (report_dir / "no_result").mkdir()
    corrupt = report_dir / "corrupt"
    corrupt.mkdir()
    (corrupt / "result.json").write_text("{not json", encoding="utf-8")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    reports = service.list_reports()

    assert [item.scene for item in reports] == ["scene_new", "scene_old"]
    assert all(isinstance(item, ReportInfo) for item in reports)
    assert reports[0].app == "com.example"
    assert reports[0].platform == "Android"
    assert reports[0].ctime == "2026-02-01-00-00-00"
    assert reports[0].devices == "Pixel(Pixel 8)"
    assert reports[0].cores == 8
    assert reports[0].path.endswith(os.path.join("report", "scene_new"))


def test_list_reports_handles_missing_report_dir(tmp_path):
    service, _, _, _ = make_service(
        tmp_path, store=_real_store(tmp_path / "does_not_exist")
    )
    assert service.list_reports() == []


def test_load_report_returns_metadata_logs_and_captures(tmp_path):
    report_dir = tmp_path / "report"
    scene_dir = _write_scene(report_dir, "scene_a")
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir()
    (unity_dir / "frame_debugger_1.frame-debugger.json").write_text(
        json.dumps({"events": []}), encoding="utf-8"
    )
    (unity_dir / "memory_1.snap").write_bytes(b"snap-bytes")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    data = service.load_report("scene_a")

    assert isinstance(data, ReportData)
    assert data.scene == "scene_a"
    assert data.path == str(scene_dir)
    assert data.metadata["app"] == "com.example"
    assert data.metadata["platform"] == "Android"
    assert data.metadata["devices"] == "Pixel(Pixel 8)"
    assert data.result["app"] == "com.example"
    assert data.logs["cpu"]["cpuAppData"]
    assert data.logs["mem"]["memTotalData"]
    assert {item["name"]: item["kind"] for item in data.captures} == {
        "frame_debugger_1.frame-debugger.json": "frame",
        "memory_1.snap": "memory",
    }
    assert all(item["size"] > 0 for item in data.captures)
    assert data.time_range == {"min": 0.0, "max": 1.0}


@pytest.mark.parametrize(
    "scene",
    ["../escaped", "a/b", "a\\b", "..", ".", "", "C:\\evil", "scene\0x"],
)
def test_load_report_and_export_report_reject_path_traversal(tmp_path, scene):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    with pytest.raises(ValueError):
        service.load_report(scene)
    with pytest.raises(ValueError):
        service.export_report(scene, str(tmp_path / "out.zip"))


def test_load_report_missing_scene_raises_value_error(tmp_path):
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))
    with pytest.raises(ValueError, match="scene not found"):
        service.load_report("missing")


def test_load_report_handles_corrupt_result_json(tmp_path):
    report_dir = tmp_path / "report"
    scene_dir = report_dir / "corrupt"
    scene_dir.mkdir(parents=True)
    (scene_dir / "result.json").write_text("{broken", encoding="utf-8")
    (scene_dir / "cpu_app.log").write_text("10:00:00=10\n", encoding="utf-8")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    data = service.load_report("corrupt")

    assert data.scene == "corrupt"
    assert data.result == {}
    assert data.metadata["app"] is None
    assert data.logs["cpu"]["cpuAppData"]


def test_export_report_uses_existing_exporter_and_copies_to_destination(tmp_path):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))
    destination = tmp_path / "exports" / "scene_a.xls"

    result = service.export_report("scene_a", str(destination))

    assert result == str(destination)
    assert destination.is_file()
    assert destination.read_bytes()[:2] == b"\xd0\xcf"  # legacy .xls header


def test_export_report_places_artifact_in_existing_directory(tmp_path):
    report_dir = tmp_path / "report"
    scene_dir = _write_scene(report_dir, "scene_a")
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir()
    (unity_dir / "profiler.raw").write_bytes(b"raw-data")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    result = service.export_report("scene_a", str(out_dir))

    assert result == str(out_dir / "scene_a_export.zip")
    assert Path(result).is_file()
    assert Path(result).read_bytes()[:2] == b"PK"


def test_export_report_validates_destination_and_handles_exporter_failure(tmp_path):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    store = FakeStore(report_dir)
    service, _, _, _ = make_service(tmp_path, store=store)

    with pytest.raises(ValueError):
        service.export_report("scene_a", "")
    store.export_result = {"status": 0, "msg": "boom"}
    with pytest.raises(RuntimeError, match="boom"):
        service.export_report("scene_a", str(tmp_path / "out.zip"))


def test_import_application_without_flask():
    code = (
        "import sys; import perfcattle.application.service; "
        "assert 'flask' not in sys.modules, sorted(m for m in sys.modules if m.startswith('flask'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
