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
from perfcattle.core.platform import Platform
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
        self.processes = {}
        self.ios_processes = {}
        self.launch_error = None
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

    def getPid(self, deviceId, pkgName, fast=False):
        self.calls.append(("getPid", deviceId, pkgName, bool(fast)))
        return list(self.processes.get((deviceId, pkgName), []))

    def getProcessesByiOS(self, udid, package):
        self.calls.append(("getProcessesByiOS", udid, package))
        return list(self.ios_processes.get((udid, package), []))

    def launchApp(self, deviceId, pkgName, platform=None):
        self.calls.append(("launchApp", deviceId, pkgName, platform))
        if self.launch_error is not None:
            raise self.launch_error
        return True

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
        obj = cls()
        obj.platform = kwargs.get(
            "platform", args[0] if args else Platform.Android
        )
        return obj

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
        if hasattr(cls, "recovered"):
            cls.recovered = 0
        if hasattr(cls, "stopped"):
            cls.stopped = 0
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


def test_list_packages_resolves_packages_for_any_device(tmp_path):
    devices = FakeDevices()
    devices.android_ids = ["serial-a", "serial-b"]
    devices.android_displays = ["serial-a(Pixel 8)", "serial-b(Redmi)"]
    devices.android_packages = {
        "serial-a": ["com.example.a"],
        "serial-b": ["com.example.b", "com.example.c"],
    }
    devices.device_id = "serial-b"
    service, _, _, _ = make_service(tmp_path, devices=devices)

    assert service.list_packages("Android", "serial-b(Redmi)") == [
        "com.example.b",
        "com.example.c",
    ]
    assert ("getIdbyDevice", "serial-b(Redmi)", "Android") in devices.calls
    assert ("getPkgname", "serial-b") in devices.calls

    devices.ios_packages = {"udid-2": ["com.example.ios.b"]}
    devices.device_id = "udid-2"
    assert service.list_packages("iOS", "udid-2") == ["com.example.ios.b"]
    assert ("getPkgnameByiOS", "udid-2") in devices.calls

    with pytest.raises(ValueError):
        service.list_packages("Windows", "serial-b")
    with pytest.raises(ValueError):
        service.list_packages("Android", "")


def test_list_packages_reports_device_lookup_failure(tmp_path):
    devices = FakeDevices()
    devices.device_id = None
    service, _, _, _ = make_service(tmp_path, devices=devices)
    with pytest.raises(ValueError, match="device"):
        service.list_packages("Android", "missing(Model)")


def test_list_processes_and_launch_app_delegate_to_devices(tmp_path):
    devices = FakeDevices()
    devices.device_id = "serial-1"
    devices.processes = {
        ("serial-1", "com.example.game"): ["100:com.example.game:main", "101:com.example.game:gpu"]
    }
    devices.ios_processes = {
        ("udid-1", "com.example.ios"): [
            {"pid": 7, "name": "com.example.ios", "start": "now", "kind": "app"},
            {"pid": 8, "name": "WebKit", "start": "", "kind": "system"},
            "9:plain",
            {"pid": None, "name": "ignored"},
        ]
    }
    service, _, _, _ = make_service(tmp_path, devices=devices)

    assert service.list_processes("Android", "serial-1", "com.example.game") == [
        "100:com.example.game:main",
        "101:com.example.game:gpu",
    ]
    assert ("getPid", "serial-1", "com.example.game", True) in devices.calls

    devices.device_id = "udid-1"
    assert service.list_processes("iOS", "udid-1", "com.example.ios") == [
        "7:com.example.ios",
        "8:WebKit",
        "9:plain",
    ]
    assert ("getProcessesByiOS", "udid-1", "com.example.ios") in devices.calls

    devices.device_id = "serial-1"
    assert service.launch_app("Android", "serial-1", "com.example.game") is True
    assert ("launchApp", "serial-1", "com.example.game", "Android") in devices.calls

    devices.launch_error = RuntimeError("no launcher activity")
    with pytest.raises(RuntimeError, match="no launcher activity"):
        service.launch_app("Android", "serial-1", "com.example.game")
    with pytest.raises(ValueError):
        service.list_processes("Android", "serial-1", "")


def test_describe_device_returns_packages_and_detail(tmp_path):
    devices = FakeDevices()
    devices.android_ids = ["serial-a", "serial-b"]
    devices.android_displays = ["serial-a(Pixel 8)", "serial-b(Redmi)"]
    devices.android_packages = {"serial-b": ["com.example.b"]}
    devices.details = {"serial-b": {"name": "Redmi", "brand": "Xiaomi"}}
    devices.device_id = "serial-b"
    service, _, _, _ = make_service(tmp_path, devices=devices)

    info = service.describe_device("Android", "serial-b(Redmi)")

    assert isinstance(info, DeviceInfo)
    assert info.device_id == "serial-b"
    assert info.platform == "Android"
    assert info.name == "Redmi"
    assert info.display_name == "serial-b(Redmi)"
    assert info.packages == ["com.example.b"]
    assert info.detail == {"name": "Redmi", "brand": "Xiaomi"}

    devices.ios_ids = ["udid-2"]
    devices.ios_packages = {"udid-2": ["com.example.ios.b"]}
    devices.details = {"udid-2": {"name": "iPhone 15"}}
    devices.device_id = "udid-2"
    ios_info = service.describe_device("iOS", "udid-2")

    assert ios_info.device_id == "udid-2"
    assert ios_info.platform == "iOS"
    assert ios_info.name == "udid-2"
    assert ios_info.display_name == "udid-2"
    assert ios_info.packages == ["com.example.ios.b"]
    assert ios_info.detail == {"name": "iPhone 15"}

    with pytest.raises(ValueError):
        service.describe_device("Windows", "udid-2")
    with pytest.raises(ValueError):
        service.describe_device("Android", "")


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


def test_start_apm_samples_cpu_core_memory_detail_and_gpu_stats(
    tmp_path, fake_collectors, monkeypatch
):
    service, _, store, _ = make_service(tmp_path)
    seen = {}
    done = threading.Event()

    def on_event(event):
        if event.kind == "metric":
            seen[event.payload["metric"]] = event.payload["values"]
            if {"cpu_core", "memory_detail", "gpu_stats"}.issubset(seen):
                done.set()

    service.subscribe(on_event)
    captured = {}

    def recording_factory(**kwargs):
        captured.update(kwargs)
        return FakeGpuStats()

    monkeypatch.setattr(service_module, "create_gpu_stats", recording_factory)
    monkeypatch.setattr(
        FakeMemory, "detail", {"java_heap": 1, "native_heap": 2}
    )
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        process="123:com.example.app",
        interval=0.02,
        cores=2,
        metrics={
            "cpu_core": True,
            "memory_detail": True,
            "gpu_stats": True,
        },
        baselines=False,
    )
    service.start_apm(options)
    try:
        assert wait_for(done.is_set)
        assert seen["cpu_core"] == {"coreCpuRate": [10.0, 20.0]}
        assert seen["memory_detail"] == {
            "available": True,
            "memory_detail": {"java_heap": 1, "native_heap": 2},
        }
        assert seen["gpu_stats"] == {
            "data": {"gpu_clock": 587.0, "gpu_bw_read": 1205.4}
        }
        assert captured["pid"] == "123"
        assert captured["pkgName"] == "com.example.app"
        assert captured["deviceId"] == "device-1"
        log_calls = [c for c in store.calls if c[0] == "add_json_log"]
        assert log_calls
        assert log_calls[0][1] == "gpu_stats.log"
        assert log_calls[0][2]["gpu_temp"]["status"] == "permission_denied"
    finally:
        service.stop_apm()


def test_start_apm_samples_ios_battery_four_tuple_and_energy(
    tmp_path, fake_collectors
):
    service, _, _, _ = make_service(tmp_path)
    seen = {}
    done = threading.Event()

    def on_event(event):
        if event.kind == "metric":
            seen[event.payload["metric"]] = event.payload["values"]
            if {"battery", "energy"}.issubset(seen):
                done.set()

    service.subscribe(on_event)
    options = CaptureOptions(
        platform="iOS",
        device="udid-1",
        package="com.example.ios",
        interval=0.02,
        metrics={"battery": True, "energy": True},
        baselines=False,
    )
    service.start_apm(options)
    try:
        assert wait_for(done.is_set)
        assert seen["battery"] == {
            "temperature": 30.5,
            "current": 100,
            "voltage": 4000,
            "power": 400,
        }
        assert seen["energy"] == {
            "value": {"energy.cost": 1.5, "energy.cpu.cost": 0.5}
        }
        assert "memory_detail" not in seen
        assert "cpu_core" not in seen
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
        metrics={"cpu": True, "network": True, "file_io": True},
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


# ------------------------------------------------ APM lifecycle/concurrency


def _blocking_make_report(store):
    entered = threading.Event()
    release = threading.Event()
    original = store.make_report

    def blocked(**kwargs):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("test release timeout")
        return original(**kwargs)

    store.make_report = blocked
    return entered, release


def _report_result_data():
    return {
        "app": "com.example.app",
        "platform": "Android",
        "devices": "Pixel(Pixel 8)",
        "ctime": "2026-01-01-00-00-00",
        "model": "normal",
        "video": 0,
    }


def _install_wait_probe(service):
    """Signal deterministically when a stop waiter blocks on the condition."""
    waited = threading.Event()
    original_wait = service._condition.wait

    def probe(timeout=None):
        waited.set()
        return original_wait(timeout)

    service._condition.wait = probe
    return waited


def _start_winning_notify_hook(service, options):
    """Make a new start_apm win the lock immediately after the owner notifies."""
    state = {"started": False, "session": None}
    original_notify_all = service._condition.notify_all

    def notify_then_start():
        if not state["started"]:
            state["started"] = True
            state["session"] = service.start_apm(options)
        return original_notify_all()

    service._condition.notify_all = notify_then_start
    return state


def test_concurrent_stop_apm_finalizes_once_and_returns_same_report(
    tmp_path, fake_collectors
):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    events = []
    service.subscribe(events.append)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    service.start_apm(options)
    entered, release = _blocking_make_report(store)
    results = []
    errors = []

    def call_stop():
        try:
            results.append(service.stop_apm())
        except Exception as exc:  # pragma: no cover - asserted empty
            errors.append(exc)

    first = threading.Thread(target=call_stop)
    first.start()
    assert wait_for(entered.is_set)
    waiter_waiting = _install_wait_probe(service)
    second = threading.Thread(target=call_stop)
    second.start()
    try:
        # The second caller must wait for the in-flight finalization rather
        # than finalizing the report a second time.
        assert wait_for(waiter_waiting.is_set)
        assert second.is_alive()
    finally:
        release.set()
        first.join(5)
        second.join(5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert len(results) == 2
    assert all(result.scene == "apm_test_scene" for result in results)
    assert len([c for c in store.calls if c[0] == "make_report"]) == 1
    assert len([e for e in events if e.kind == "report_complete"]) == 1
    assert service.is_running is False


def test_stale_stop_waiter_does_not_stop_newly_started_session(
    tmp_path, fake_collectors
):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    events = []
    service.subscribe(events.append)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    old_session = service.start_apm(options)
    entered, release = _blocking_make_report(store)
    waiter_waiting = _install_wait_probe(service)
    start_state = _start_winning_notify_hook(service, options)
    results = []
    errors = []

    def call_stop():
        try:
            results.append(service.stop_apm())
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    first = threading.Thread(target=call_stop)
    first.start()
    assert wait_for(entered.is_set)
    second = threading.Thread(target=call_stop)
    second.start()
    try:
        assert wait_for(waiter_waiting.is_set)
        release.set()
        first.join(5)
        second.join(5)
    finally:
        release.set()
        first.join(5)
        second.join(5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    new_session = start_state["session"]
    assert new_session is not None
    assert new_session is not old_session
    assert new_session.running is True
    assert service.is_running is True
    assert service.is_stopping is False
    assert service.session is new_session
    assert old_session.running is False
    assert [r.scene for r in results] == ["apm_test_scene", "apm_test_scene"]
    assert len([c for c in store.calls if c[0] == "make_report"]) == 1
    assert len([e for e in events if e.kind == "report_complete"]) == 1
    assert len([e for e in events if e.kind == "error"]) == 0

    report = service.stop_apm()
    assert report.scene == "apm_test_scene"
    assert new_session.running is False
    assert len([c for c in store.calls if c[0] == "make_report"]) == 2


def test_stale_stop_waiter_raises_old_error_after_new_start(
    tmp_path, fake_collectors
):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    old_session = service.start_apm(options)
    entered = threading.Event()
    release = threading.Event()
    original = store.make_report
    attempts = {"count": 0}

    def blocked(**kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            store.calls.append(("make_report", kwargs))
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test release timeout")
            raise RuntimeError("finalize boom")
        return original(**kwargs)

    store.make_report = blocked
    waiter_waiting = _install_wait_probe(service)
    start_state = _start_winning_notify_hook(service, options)
    errors = []

    def call_stop():
        try:
            service.stop_apm()
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=call_stop)
    first.start()
    assert wait_for(entered.is_set)
    second = threading.Thread(target=call_stop)
    second.start()
    try:
        assert wait_for(waiter_waiting.is_set)
        release.set()
        first.join(5)
        second.join(5)
    finally:
        release.set()
        first.join(5)
        second.join(5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert len(errors) == 2
    assert all(isinstance(err, RuntimeError) for err in errors)
    assert all("finalize boom" in str(err) for err in errors)
    new_session = start_state["session"]
    assert new_session is not None
    assert new_session is not old_session
    assert new_session.running is True
    assert service.is_running is True
    assert service.session is new_session
    assert attempts["count"] == 1
    assert len([c for c in store.calls if c[0] == "make_report"]) == 1

    report = service.stop_apm()
    assert report.scene == "apm_test_scene"
    assert new_session.running is False
    assert attempts["count"] == 2


def test_start_apm_rejected_while_stopping(tmp_path, fake_collectors):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    service.start_apm(options)
    entered, release = _blocking_make_report(store)
    errors = []
    first = threading.Thread(
        target=lambda: _capture_error(service.stop_apm, errors)
    )
    first.start()
    assert wait_for(entered.is_set)
    try:
        with pytest.raises(RuntimeError, match="stopping"):
            service.start_apm(options)
        assert service.is_stopping is True
        assert service.is_running is False
        # ``stopped`` means fully idle, not merely finishing the stop.
        assert service.stopped is False
    finally:
        release.set()
        first.join(5)
    assert not first.is_alive()
    assert errors == []
    assert len([c for c in store.calls if c[0] == "make_report"]) == 1
    assert service.stopped is True

    # Once the stop finishes a new session can start normally.
    service.start_apm(options)
    try:
        assert service.is_running is True
    finally:
        service.stop_apm()


def _capture_error(callback, errors):
    try:
        callback()
    except Exception as exc:  # pragma: no cover - surfaced via assertion
        errors.append(exc)


def test_stop_apm_join_timeout_keeps_stopping_state_and_retry_finalizes(
    tmp_path, fake_collectors, monkeypatch
):
    class SlowCPU(FakeCPU):
        entered = threading.Event()
        release = threading.Event()

        @classmethod
        def getObject(cls, *args, **kwargs):
            cls.last_kwargs = kwargs
            return cls()

        def getCpuRate(self, noLog=False, unified=False):
            type(self).entered.set()
            type(self).release.wait(5)
            return type(self).rate

    monkeypatch.setattr(service_module, "CPU", SlowCPU)
    monkeypatch.setattr(
        service_module, "_stop_join_timeout", lambda options: 0.05
    )
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    events = []
    service.subscribe(events.append)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    session = service.start_apm(options)
    assert wait_for(SlowCPU.entered.is_set)
    try:
        with pytest.raises(RuntimeError, match="did not exit"):
            service.stop_apm()
        # The sampler is still alive: keep STOPPING state and do not finalize
        # or clear the session while the old thread can still write logs.
        assert service.is_stopping is True
        assert service.session is session
        assert session.running is True
        assert not any(c[0] == "make_report" for c in store.calls)
        assert not [e for e in events if e.kind == "report_complete"]

        SlowCPU.release.set()
        report = service.stop_apm()

        assert report.scene == "apm_test_scene"
        assert len([c for c in store.calls if c[0] == "make_report"]) == 1
        assert len([e for e in events if e.kind == "report_complete"]) == 1
        assert session.running is False
        assert service.is_running is False
        assert service.is_stopping is False
        assert service.session is None
    finally:
        SlowCPU.release.set()


def test_start_apm_rolls_back_when_thread_start_fails(
    tmp_path, fake_collectors
):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    events = []
    service.subscribe(events.append)

    class FailingThread:
        def start(self):
            raise RuntimeError("thread start failed")

        def is_alive(self):
            return False

    original = service_module.PerfCattleService._create_sampler_thread

    def fake_create(self, *args):
        return FailingThread()

    service_module.PerfCattleService._create_sampler_thread = fake_create
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    try:
        with pytest.raises(RuntimeError, match="thread start failed"):
            service.start_apm(options)
        assert service.is_running is False
        assert service.is_stopping is False
        assert service.session is None
        assert service.stopped is True
        report = service.stop_apm()
        assert isinstance(report, ReportInfo)
        assert report.scene == ""
        assert not any(c[0] == "make_report" for c in store.calls)
        assert not [e for e in events if e.kind == "report_complete"]
    finally:
        service_module.PerfCattleService._create_sampler_thread = original

    session = service.start_apm(options)
    try:
        assert service.is_running is True
        assert session.running is True
    finally:
        service.stop_apm()


def test_start_apm_rolls_back_when_baselines_raise(tmp_path, fake_collectors):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    events = []
    service.subscribe(events.append)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"network": True},
        baselines=True,
    )

    def explode(*args, **kwargs):
        raise RuntimeError("baseline exploded")

    service._run_baselines = explode
    try:
        with pytest.raises(RuntimeError, match="baseline exploded"):
            service.start_apm(options)
    finally:
        del service._run_baselines

    assert service.is_running is False
    assert service.session is None
    report = service.stop_apm()
    assert report.scene == ""
    assert not any(c[0] == "make_report" for c in store.calls)
    assert not [e for e in events if e.kind == "report_complete"]


def test_stop_apm_skips_end_steps_for_disabled_metrics(
    tmp_path, fake_collectors
):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    service.start_apm(options)
    report = service.stop_apm()

    assert report.scene == "apm_test_scene"
    assert len([c for c in store.calls if c[0] == "make_report"]) == 1
    assert not any(
        c[:2] == ("record_net", "end") for c in store.calls
    )
    assert FakeFileIO.stopped == 0
    assert FakeBattery.recovered == 0


def test_stop_apm_isolates_failing_enabled_end_steps(
    tmp_path, fake_collectors
):
    store = FakeStore(tmp_path / "report")
    store.result_data["apm_test_scene"] = _report_result_data()
    service, _, _, _ = make_service(tmp_path, store=store)
    events = []
    service.subscribe(events.append)
    FakeNetwork.error = RuntimeError("network baseline failed")
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"cpu": True, "network": True},
        baselines=False,
    )
    service.start_apm(options)
    report = service.stop_apm()

    assert report.scene == "apm_test_scene"
    assert len([c for c in store.calls if c[0] == "make_report"]) == 1
    assert len([e for e in events if e.kind == "report_complete"]) == 1
    assert service.is_running is False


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
    (unity_dir / "meta.json").write_text(
        json.dumps({"app": "com.example"}), encoding="utf-8"
    )
    (unity_dir / "profiler.raw").write_bytes(b"raw-data")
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


def test_load_report_ignores_unity_metadata_and_raw_files(tmp_path):
    report_dir = tmp_path / "report"
    scene_dir = _write_scene(report_dir, "scene_unity_files")
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir()
    (unity_dir / "meta.json").write_text(
        json.dumps({"app": "com.example"}), encoding="utf-8"
    )
    (unity_dir / "profiler.raw").write_bytes(b"raw-data")
    (unity_dir / "preview.png").write_bytes(b"png")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    data = service.load_report("scene_unity_files")

    assert data.captures == []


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


def _make_directory_link(link, target, kind):
    link = str(link)
    target = str(target)
    if kind == "symlink":
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError) as exc:
            pytest.skip("symlinks unavailable: {}".format(exc))
    elif kind == "junction":
        if os.name != "nt":
            pytest.skip("directory junctions are Windows-only")
        try:
            import _winapi

            _winapi.CreateJunction(target, link)
        except Exception as exc:
            pytest.skip("junctions unavailable: {}".format(exc))
    else:  # pragma: no cover - test bug
        raise ValueError(kind)


@pytest.mark.parametrize("link_kind", ["symlink", "junction"])
def test_report_scene_rejects_escaping_links(tmp_path, link_kind):
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "result.json").write_text(
        json.dumps(_report_scene_result()), encoding="utf-8"
    )
    link = report_dir / "escaped"
    _make_directory_link(link, outside, link_kind)
    service, _, store, _ = make_service(
        tmp_path, store=_real_store(report_dir)
    )

    with pytest.raises(ValueError):
        service.load_report("escaped")
    with pytest.raises(ValueError):
        service.export_report("escaped", str(tmp_path / "out.zip"))

    removed, failed = service_module.remove_report_scenes(store, ["escaped"])
    assert removed == []
    assert failed
    assert failed[0]["scene"] == "escaped"
    assert (outside / "result.json").is_file()


def _report_scene_result():
    return {
        "app": "com.example",
        "platform": "Android",
        "model": "normal",
        "devices": "Pixel(Pixel 8)",
        "ctime": "2026-01-01-00-00-00",
        "video": 0,
        "cores": 8,
    }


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


def test_list_reports_exposes_lightweight_presentation_summary(tmp_path):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    gpu_dir = report_dir / "scene_gpu"
    gpu_dir.mkdir()
    (gpu_dir / "result.json").write_text(
        json.dumps({
            "app": "demo",
            "platform": "Windows",
            "model": "gpu",
            "ctime": "2026-03-01-00-00-00",
        }),
        encoding="utf-8",
    )
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    reports = {item.scene: item for item in service.list_reports()}

    perf = reports["scene_a"]
    assert perf.report_type == "performance"
    assert perf.health == "good"
    assert perf.anomaly_count is None
    assert isinstance(perf.completeness, dict)
    assert perf.completeness["status"] == "complete"
    assert perf.completeness["coverage"] == 1.0
    assert "100%" in perf.summary
    payload = perf.to_dict()
    assert payload["report_type"] == "performance"
    assert "completeness" in payload
    assert "summary" in payload
    assert perf.fps_p1 is None
    assert perf.cpu_p95 is None
    assert perf.cpu_p95_unit == ""
    assert perf.memory_peak is None
    assert perf.memory_peak_unit == ""
    assert perf.fingerprint

    gpu = reports["scene_gpu"]
    assert gpu.report_type == "gpu_frame"
    assert gpu.to_dict()["report_type"] == "gpu_frame"


def test_list_reports_fingerprint_covers_capture_subdirs(tmp_path):
    report_dir = tmp_path / "report"
    scene_dir = _write_scene(report_dir, "scene_a")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    first = service.list_reports()[0].fingerprint
    assert first
    gpu_dir = scene_dir / "gpu"
    gpu_dir.mkdir()
    (gpu_dir / "frame.bin").write_bytes(b"abc")
    second = service.list_reports()[0].fingerprint
    assert second != first


def test_list_reports_extracts_card_metrics_from_presentation(tmp_path, monkeypatch):
    from perfcattle.report.presentation import ReportPresentation

    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    def fake_build(report):
        return ReportPresentation(
            report_type="performance",
            health="good",
            completeness={"status": "complete", "coverage": 1.0},
            kpis=[
                {
                    "key": "fps_p1",
                    "label": "FPS 1% Low",
                    "value": 28.5,
                    "unit": "fps",
                },
                {
                    "key": "cpu_p95",
                    "label": "CPU P95",
                    "value": 62.0,
                    "unit": "%",
                },
                {
                    "key": "memory_peak",
                    "label": "内存峰值",
                    "value": 512.0,
                    "unit": "MB",
                },
            ],
            charts={},
            compositions={},
            hotspots=[],
            evidence=[],
            recommendations=[],
            summary="普通性能 · 覆盖率 100%",
        )

    monkeypatch.setattr(service_module, "build_presentation", fake_build)

    info = service.list_reports()[0]

    assert info.fps_p1 == 28.5
    assert info.cpu_p95 == 62.0
    assert info.cpu_p95_unit == "%"
    assert info.memory_peak == 512.0
    assert info.memory_peak_unit == "MB"
    assert info.anomaly_count is None
    payload = info.to_dict()
    assert payload["fps_p1"] == 28.5
    assert payload["cpu_p95_unit"] == "%"
    assert payload["memory_peak"] == 512.0
    assert payload["memory_peak_unit"] == "MB"


def test_list_reports_does_not_load_full_logs(tmp_path, monkeypatch):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    def _fail_log_load(*_args, **_kwargs):
        raise AssertionError("list_reports must not load full logs")

    monkeypatch.setattr(service_module, "build_log_data_handlers", _fail_log_load)

    reports = service.list_reports()

    assert [item.scene for item in reports] == ["scene_a"]
    assert reports[0].report_type == "performance"
    assert reports[0].completeness["sample_count"] is None
    assert reports[0].completeness["status"] == "complete"


def test_list_reports_leaves_anomaly_uncollected_for_invalid_capture(tmp_path):
    report_dir = tmp_path / "report"
    scene_dir = _write_scene(report_dir, "scene_bad_cap")
    # An empty capture directory is discovered as an invalid GPU capture.
    (scene_dir / "gpu" / "bad_cap").mkdir(parents=True)
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    reports = service.list_reports()

    assert len(reports) == 1
    info = reports[0]
    assert info.report_type == "performance"
    assert info.health == "critical"
    # List summaries do not analyze logs/hotspots, so anomaly count is unknown.
    assert info.anomaly_count is None
    assert info.completeness["capture_validation"]["status"] == "invalid"
    assert info.completeness["missing_count"] >= 1


def test_load_report_populates_presentation_without_breaking_fields(tmp_path):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    data = service.load_report("scene_a")

    assert isinstance(data, ReportData)
    assert data.logs["cpu"]["cpuAppData"]
    presentation = data.presentation
    assert isinstance(presentation, dict)
    assert presentation["report_type"] == "performance"
    assert presentation["health"] in ("good", "warning", "critical", "incomplete")
    assert presentation["completeness"]["status"]
    assert {item["key"] for item in presentation["kpis"]} >= {
        "duration", "sample_count", "coverage", "fps_avg", "fps_p1",
        "jank_count", "cpu_p95", "gpu_p95", "render_p95",
        "memory_peak", "memory_growth", "thermal_peak",
    }
    assert data.to_dict()["presentation"] == presentation


def test_load_report_presentation_failure_does_not_break_report(tmp_path, monkeypatch):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_a")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    def _boom(_report):
        raise RuntimeError("presentation failed")

    monkeypatch.setattr(service_module, "build_presentation", _boom)

    data = service.load_report("scene_a")

    assert data.scene == "scene_a"
    assert data.result["app"] == "com.example"
    assert data.logs["cpu"]["cpuAppData"]
    assert data.presentation == {}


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


class _FullUnity(FakeUnity):
    def __init__(self):
        super().__init__()
        self.arm_result = {
            "status": 1,
            "available": True,
            "arming": False,
            "mode": "protocol",
            "unity_version": "2022.3",
        }
        self.stats_result = {
            "status": 1,
            "available": True,
            "mode": "protocol",
            "values": {"cpu_frame_ms": 16.0},
        }
        self.snapshot_result = {"status": 1, "name": "memory_1.snap", "size": 100}

    def arm(self, device_id, pkg, pid=None, **kwargs):
        self.calls.append(("arm", device_id, pkg, pid, kwargs))
        return dict(self.arm_result)

    def wait_connected(self, timeout):
        self.calls.append(("wait_connected", timeout))
        return dict(self.arm_result)

    def start(self, device_id, pkg, pid=None, **kwargs):
        self.calls.append(("start", device_id, pkg, pid, kwargs))
        return dict(self.arm_result)

    def disarm(self, **kwargs):
        self.calls.append(("disarm", kwargs))
        return {"status": 1, "available": False}

    def apply_options(self, **kwargs):
        self.calls.append(("apply_options", kwargs))
        return {"status": 1, **kwargs}

    def stats(self):
        self.calls.append(("stats",))
        return dict(self.stats_result)

    def snapshot(self, **kwargs):
        self.calls.append(("snapshot", kwargs))
        return dict(self.snapshot_result)


def test_unity_facade_profiler_and_snapshot_delegates(tmp_path):
    unity = _FullUnity()
    service, _, _, _ = make_service(tmp_path, unity=unity)

    unsupported = service.unity_arm("iOS", "udid", "com.app")
    assert unsupported["available"] is False
    assert "android" in unsupported["msg"]
    unsupported = service.unity_arm("Android", "", "")
    assert unsupported["status"] == 0

    armed = service.unity_arm(
        "Android",
        "serial-1(Pixel)",
        "com.demo.game",
        process="123:com.demo.game:main",
        deep_profiling=True,
        areas=["CPU", "GPU"],
        fresh=True,
    )
    assert armed["available"] is True
    assert unity.calls[-1] == (
        "arm",
        "device-1",
        "com.demo.game",
        "123",
        {
            "deep_profiling": True,
            "areas": ["CPU", "GPU"],
            "record": False,
            "fresh": True,
        },
    )

    waited = service.unity_wait(
        "Android", "serial-1(Pixel)", "com.demo.game", timeout=3
    )
    assert waited["available"] is True
    assert unity.calls[-2][0] == "arm"
    assert unity.calls[-1] == ("wait_connected", 3.0)

    started = service.unity_start(
        "Android", "serial-1(Pixel)", "com.demo.game", record=True
    )
    assert started["available"] is True
    assert unity.calls[-1][0] == "start"
    assert unity.calls[-1][4]["record"] is True

    assert service.unity_disarm(stop=True, discard=True)["status"] == 1
    assert unity.calls[-1] == (
        "disarm",
        {"stop": True, "discard": True, "idle_only": False},
    )
    assert service.unity_options(deep_profiling=False, areas=[])["status"] == 1
    assert unity.calls[-1] == (
        "apply_options",
        {"deep_profiling": False, "areas": []},
    )
    assert service.unity_stats()["available"] is True
    assert unity.calls[-1] == ("stats",)
    snap = service.unity_snapshot(flags=15)
    assert snap["status"] == 1
    assert unity.calls[-1] == ("snapshot", {"flags": 15})
    versions = service.unity_versions()
    assert versions["status"] == 1
    assert versions["areas"]


def test_unity_capture_list_and_load(tmp_path):
    report_dir = tmp_path / "report"
    unity_dir = report_dir / "scene_a" / "unity"
    unity_dir.mkdir(parents=True)
    (unity_dir / "frame.frame-debugger.json").write_text(
        json.dumps({"format": "perfcattle-frame-debugger", "events": []}),
        encoding="utf-8",
    )
    service, _, _, _ = make_service(
        tmp_path, store=_real_store(report_dir)
    )
    items = service.list_unity_captures("frame")
    assert len(items) == 1
    assert items[0]["scene"] == "scene_a"
    assert items[0]["name"] == "frame.frame-debugger.json"
    loaded = service.load_unity_capture("scene_a", "frame.frame-debugger.json")
    assert loaded["kind"] == "frame"
    assert loaded["report_dir"] == str(report_dir)
    assert loaded["data"]["summary"]["event_count"] == 0
    with pytest.raises(ValueError):
        service.list_unity_captures("bogus")
    with pytest.raises(ValueError):
        service.load_unity_capture("scene_a", "../frame.frame-debugger.json")


def test_start_apm_recording_and_cadence_and_error_throttle(
    tmp_path, fake_collectors, monkeypatch
):
    recording = []

    class RecordingScrcpy:
        @classmethod
        def start_record(cls, device, options=None):
            recording.append(("start", device, dict(options or {})))
            return 0

        @classmethod
        def stop_record(cls):
            recording.append(("stop",))
            return True

    monkeypatch.setattr(service_module, "Scrcpy", RecordingScrcpy)
    service, _, store, _ = make_service(tmp_path)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=1.0,
        metrics={"cpu": True},
        baselines=False,
        record=True,
        record_options={"record_max_size": "1080"},
    )
    target = {"interval": 1.0}
    assert service._metric_delay(options, target, "cpu") == 1.0
    assert service._metric_delay(options, target, "memory_detail") == 3.0
    assert service._metric_delay(options, target, "gpu_stats") == 2.0
    assert service._metric_delay(options, target, "disk") == 3.0
    assert service._metric_delay(options, target, "energy") == 2.0
    assert service._metric_delay(
        options, target, "gpu", {"gpu": None, "status": "unavailable"}
    ) == 5.0
    assert service._metric_delay(
        options, target, "gpu", {"gpu": 40.0, "status": "ok"}
    ) == 1.0

    options.interval = 0.02
    service.start_apm(options)
    try:
        assert wait_for(
            lambda: any(call[0] == "start" for call in recording)
        )
        assert recording[0] == (
            "start",
            "device-1",
            {"record_max_size": "1080"},
        )
        error_events = []

        def collect_error(event):
            if (
                event.kind == "error"
                and event.payload.get("metric") == "cpu"
            ):
                error_events.append(event)

        service.subscribe(collect_error)
        FakeCPU.error = RuntimeError("cpu sampler exploded")
        assert wait_for(lambda: len(error_events) >= 1)
        count = len(error_events)
        time.sleep(0.12)
        # Repeated identical failures inside the throttle window are suppressed.
        assert len(error_events) == count == 1
    finally:
        FakeCPU.error = None
        report = service.stop_apm()
    assert recording[-1] == ("stop",)
    make_calls = [c for c in store.calls if c[0] == "make_report"]
    assert make_calls and make_calls[-1][1]["video"] == 1
    assert report.scene == "apm_test_scene"


def test_start_apm_ios_sets_request_target_context(
    tmp_path, fake_collectors, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        service_module.IOSPerformance,
        "begin_request",
        classmethod(lambda cls, *args: calls.append(("begin", args))),
    )
    monkeypatch.setattr(
        service_module.IOSPerformance,
        "end_request",
        classmethod(lambda cls: calls.append(("end",))),
    )
    service, _, _, _ = make_service(tmp_path)
    options = CaptureOptions(
        platform="iOS",
        device="udid-1",
        package="com.example.ios",
        process="123:com.example.ios",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
        process_start="start-1",
        network_process="456:net",
        network_process_start="start-2",
    )
    service.start_apm(options)
    try:
        assert wait_for(lambda: ("end",) in calls)
    finally:
        service.stop_apm()
    begins = [entry[1] for entry in calls if entry[0] == "begin"]
    assert begins
    assert begins[0] == (
        "123:com.example.ios",
        "start-1",
        "456:net",
        "start-2",
    )


def test_list_ios_processes_includes_start_times(tmp_path):
    devices = FakeDevices()
    devices.device_id = "udid-1"
    devices.ios_processes = {
        ("udid-1", "com.example.ios"): [
            {"pid": 7, "name": "com.example.ios", "start": "now", "kind": "app"},
            "9:plain",
            {"pid": None, "name": "ignored"},
        ]
    }
    service, _, _, _ = make_service(tmp_path, devices=devices)
    rows = service.list_ios_processes("udid-1", "com.example.ios")
    assert rows == [
        {
            "pid": 7,
            "name": "com.example.ios",
            "process": "7:com.example.ios",
            "start": "now",
            "kind": "app",
        },
        {
            "pid": "9",
            "name": "plain",
            "process": "9:plain",
            "start": "",
            "kind": "system",
        },
    ]


def test_export_unity_helper_writes_zip(tmp_path):
    import zipfile

    service, _, _, _ = make_service(tmp_path)
    destination = tmp_path / "helper" / "unity.zip"
    result = service.export_unity_helper(str(destination))
    assert result["status"] == 1
    assert result["path"] == str(destination)
    assert result["bytes"] > 0
    with zipfile.ZipFile(destination) as bundle:
        names = set(bundle.namelist())
    assert "PerfCattleCapture.cs" in names
    assert "PerfCattleCaptureRunner.cs" in names
    with pytest.raises(ValueError):
        service.export_unity_helper("")


def test_ios_dependencies_facade_check_status_install(tmp_path, monkeypatch):
    ios_deps_module = importlib.import_module("perfcattle.service.ios_dependencies")

    class FakeManager:
        def __init__(self, profile):
            self.profile = profile
            self.calls = []
            self.state = "missing"

        def check(self):
            self.calls.append(("check",))
            self.state = "ready"
            return self.snapshot()

        def snapshot(self):
            return {
                "state": self.state,
                "error": "",
                "profile": self.profile,
                "packages": {},
                "source": "test",
                "environment": "env",
                "collection_supported": True,
            }

        def start(self):
            self.calls.append(("start",))
            self.state = "creating"
            return self.snapshot()

        def log_tail(self):
            return "install log"

    managers = {
        "legacy": FakeManager("legacy"),
        "modern": FakeManager("modern"),
    }
    monkeypatch.setattr(
        ios_deps_module,
        "ios_dependencies",
        managers,
    )
    monkeypatch.setattr(
        ios_deps_module.IOSDependencies,
        "device_version",
        staticmethod(lambda device, timeout=12: "17.5"),
    )
    service, _, _, _ = make_service(tmp_path)

    checked = service.ios_dependencies_check("udid-1")
    assert checked["status"] == 1
    assert checked["ios_version"] == "17.5"
    assert checked["profile"] == "modern"
    assert checked["state"] == "ready"
    assert managers["modern"].calls == [("check",)]

    status = service.ios_dependencies_status("modern")
    assert status["status"] == 1
    assert status["state"] == "ready"
    assert status["log"] == "install log"

    started = service.ios_dependencies_install("modern")
    assert started["status"] == 1
    assert started["state"] == "creating"
    assert managers["modern"].calls[-1] == ("start",)

    missing = service.ios_dependencies_status("unknown")
    assert missing["status"] == 0
    assert "Unknown" in missing["msg"]
    assert service.ios_dependencies_check("")["status"] == 0
    monkeypatch.setattr(
        ios_deps_module.IOSDependencies,
        "device_version",
        staticmethod(lambda device, timeout=12: "16.7"),
    )
    legacy = service.ios_dependencies_check("udid-1")
    assert legacy["profile"] == "legacy"
    assert managers["legacy"].calls == [("check",)]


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


def test_start_apm_refreshes_stale_android_pid_before_sampling(
    tmp_path, fake_collectors
):
    devices = FakeDevices()
    devices.device_id = "device-1"
    devices.processes = {
        ("device-1", "com.example.app"): ["456:com.example.app"]
    }
    service, _, _, _ = make_service(tmp_path, devices=devices)
    seen = threading.Event()

    def on_event(event):
        if event.kind == "metric" and event.payload.get("metric") == "cpu":
            seen.set()

    service.subscribe(on_event)
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        process="123:com.example.app",
        interval=0.02,
        metrics={"cpu": True},
        baselines=False,
    )
    session = service.start_apm(options)
    try:
        assert wait_for(seen.is_set)
        assert session.process == "456:com.example.app"
        assert session.pid == "456"
        assert FakeCPU.last_kwargs["pid"] == "456"
        assert FakeCPU.last_kwargs["processName"] == "com.example.app"
    finally:
        service.stop_apm()


def test_start_apm_publishes_fallback_metric_when_collector_fails(
    tmp_path, fake_collectors
):
    service, _, _, _ = make_service(tmp_path)
    fallback = {}
    error_seen = threading.Event()

    def on_event(event):
        if event.kind == "error" and event.payload.get("metric") == "memory":
            error_seen.set()
        if event.kind == "metric" and event.payload.get("metric") == "memory":
            fallback.update(event.payload.get("values") or {})

    service.subscribe(on_event)
    FakeMemory.error = RuntimeError("memory sampler exploded")
    options = CaptureOptions(
        platform="Android",
        device="Pixel(Pixel 8)",
        package="com.example.app",
        interval=0.02,
        metrics={"memory": True},
        baselines=False,
    )
    service.start_apm(options)
    try:
        assert wait_for(lambda: error_seen.is_set() and "status" in fallback)
        assert fallback["totalPass"] is None
        assert fallback["swapPass"] is None
        assert fallback["status"] == "unavailable"
        assert "memory sampler exploded" in fallback["error"]
        assert service.is_running is True
    finally:
        FakeMemory.error = None
        service.stop_apm()


def test_slow_metric_does_not_block_other_metrics(
    tmp_path, fake_collectors, monkeypatch
):
    class SlowCPU(FakeCPU):
        release = threading.Event()

        @classmethod
        def getObject(cls, *args, **kwargs):
            cls.last_kwargs = kwargs
            return cls()

        def getCpuRate(self, noLog=False, unified=False):
            type(self).release.wait(5)
            return type(self).rate

    monkeypatch.setattr(service_module, "CPU", SlowCPU)
    service, _, _, _ = make_service(tmp_path)
    seen = {}
    memory_seen = threading.Event()
    cpu_seen = threading.Event()

    def on_event(event):
        if event.kind != "metric":
            return
        name = event.payload.get("metric")
        seen[name] = event.payload.get("values")
        if name == "memory":
            memory_seen.set()
        if name == "cpu":
            cpu_seen.set()

    service.subscribe(on_event)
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
        assert wait_for(memory_seen.is_set)
        assert not cpu_seen.is_set()
        SlowCPU.release.set()
        assert wait_for(cpu_seen.is_set)
    finally:
        SlowCPU.release.set()
        service.stop_apm()


# -------------------------------------------- final review fixes (reports)


def _gpu_scene_with_manifest(report_dir, scene="scene_gpu"):
    from tests.gpu_capture_helpers import write_capture_files

    scene_dir = Path(report_dir) / scene
    scene_dir.mkdir(parents=True, exist_ok=True)
    (scene_dir / "result.json").write_text(
        json.dumps(
            {
                "app": "demo",
                "platform": "Windows",
                "model": "gpu",
                "devices": "local",
                "ctime": "2026-03-01-00-00-00",
                "video": 0,
                "cores": 0,
            }
        ),
        encoding="utf-8",
    )
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {"vendor_id": 1, "device_id": 2, "description": "GPU"},
        "frame": {"index": 0, "begin_ns": 0, "end_ns": 1000},
        "resources": [],
        "events": [
            {
                "index": 0,
                "kind": "draw",
                "name": "Draw",
                "timestamp_ns": 1,
                "details": {"index_count": 3},
            }
        ],
        "warnings": [],
        "complete": True,
    }
    cap_dir = scene_dir / "gpu" / "cap_one"
    write_capture_files(cap_dir, doc)
    with open(cap_dir / "capture.pccap", "ab") as fp:
        fp.write(b"\x00" * (2 * 1024 * 1024))
    manifest = {
        "version": 1,
        "captures": [
            {
                "name": "cap_one",
                "kind": "gpu",
                "path": "gpu/cap_one/capture.json",
                "api": "d3d11",
                "complete": True,
                "valid": True,
                "event_count": 1,
                "resource_count": 0,
                "summary": {
                    "api": "d3d11",
                    "complete": True,
                    "event_count": 1,
                    "resource_count": 0,
                },
            }
        ],
    }
    (scene_dir / "gpu" / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return scene_dir


def test_list_reports_does_not_read_gpu_capture_binary(tmp_path, monkeypatch):
    import perfcattle.gpu.schema as gpu_schema
    import perfcattle.gpu.store as gpu_store

    report_dir = tmp_path / "report"
    _gpu_scene_with_manifest(report_dir)
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("list_reports must not read capture.pccap")

    monkeypatch.setattr(gpu_schema, "read_capture_binary", _forbidden)
    monkeypatch.setattr(gpu_schema, "validate_capture_files", _forbidden)
    monkeypatch.setattr(gpu_store, "validate_capture_files", _forbidden)

    reports = service.list_reports()

    assert [item.scene for item in reports] == ["scene_gpu"]
    info = reports[0]
    assert info.report_type == "gpu_frame"
    assert info.completeness["capture_validation"]["status"] == "ok"
    assert info.completeness["capture_validation"]["complete"] == 1



def test_list_reports_fingerprint_does_not_descend_into_capture_contents(
    tmp_path, monkeypatch
):
    report_dir = tmp_path / "report"
    scene_dir = _write_scene(report_dir, "scene_a")
    deep = scene_dir / "gpu" / "cap_one" / "nested"
    deep.mkdir(parents=True)
    (deep / "big.bin").write_bytes(b"x")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))
    scanned = []
    original_scandir = os.scandir

    def tracking_scandir(path="."):
        scanned.append(os.path.abspath(os.fspath(path)))
        return original_scandir(path)

    monkeypatch.setattr(service_module.os, "scandir", tracking_scandir)
    first = service.list_reports()[0].fingerprint
    assert first
    cap_dir = os.path.abspath(str(scene_dir / "gpu" / "cap_one"))
    assert all(not path.startswith(cap_dir + os.sep) for path in scanned)


def test_list_reports_retries_transient_read_and_logs_corrupt_json(
    tmp_path, monkeypatch
):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_flaky")
    corrupt = report_dir / "corrupt"
    corrupt.mkdir(parents=True)
    (corrupt / "result.json").write_text("{not json", encoding="utf-8")
    base_store = _real_store(report_dir)
    original_read = base_store.read_result
    attempts = {"scene_flaky": 0}

    def flaky_read(scene):
        if scene == "scene_flaky":
            attempts["scene_flaky"] += 1
            if attempts["scene_flaky"] == 1:
                raise json.JSONDecodeError("temporary", "", 0)
        return original_read(scene)

    base_store.read_result = flaky_read
    service, _, _, _ = make_service(tmp_path, store=base_store)
    warnings = []

    class _Logger:
        def warning(self, fmt, *args):
            warnings.append(fmt % args if args else fmt)

        def debug(self, *_args, **_kwargs):
            pass

        def info(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(service_module, "logger", _Logger())

    reports = service.list_reports()

    assert [item.scene for item in reports] == ["scene_flaky"]
    assert attempts["scene_flaky"] >= 2
    assert any(
        "corrupt" in message and ("JSON" in message or "result.json" in message)
        for message in warnings
    )



def test_make_report_writes_result_json_atomically(tmp_path, monkeypatch):
    import perfcattle.report.manager as manager_module

    report_dir = tmp_path / "report"
    report_dir.mkdir()
    store = _real_store(report_dir)
    replace_calls = []
    original_replace = manager_module.os.replace

    def tracking_replace(src, dst):
        replace_calls.append((str(src), str(dst)))
        return original_replace(src, dst)

    monkeypatch.setattr(manager_module.os, "replace", tracking_replace)
    scene = store.make_report(
        app="com.example",
        devices="serial",
        video=0,
        platform=Platform.Android,
        model="normal",
        cores=4,
    )
    result_path = report_dir / scene / "result.json"
    assert result_path.is_file()
    assert any(
        os.path.basename(src).endswith(".tmp")
        and os.path.abspath(dst) == os.path.abspath(str(result_path))
        for src, dst in replace_calls
    )
    assert json.loads(result_path.read_text(encoding="utf-8"))["app"] == "com.example"
    assert [name for name in os.listdir(report_dir / scene) if name.endswith(".tmp")] == []


def test_make_report_atomic_write_failure_leaves_no_partial_result(
    tmp_path, monkeypatch
):
    import perfcattle.report.manager as manager_module

    report_dir = tmp_path / "report"
    report_dir.mkdir()
    store = _real_store(report_dir)

    def failing_replace(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(manager_module.os, "replace", failing_replace)
    with pytest.raises(OSError):
        store.make_report(
            app="com.example",
            devices="serial",
            video=0,
            platform=Platform.Android,
            model="normal",
            cores=4,
        )
    created = list(report_dir.iterdir())
    assert len(created) == 1
    assert not (created[0] / "result.json").exists()
    assert [name for name in os.listdir(created[0]) if name.endswith(".tmp")] == []


def test_list_reports_empty_and_corrupt_logs_do_not_look_complete_or_good(
    tmp_path,
):
    report_dir = tmp_path / "report"
    scene_dir = _write_scene(report_dir, "scene_bad_logs")
    (scene_dir / "fps.log").write_text("", encoding="utf-8")
    (scene_dir / "mem_total.log").write_text("not-a-data-line\n", encoding="utf-8")
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))

    info = service.list_reports()[0]
    detail = service.load_report("scene_bad_logs")

    assert info.report_type == "performance"
    assert info.completeness["status"] != "complete"
    assert info.completeness["channels"]["fps"] is False
    assert info.completeness["channels"]["memory"] is False
    assert info.health != "good"
    assert info.health == detail.presentation["health"]


def test_list_reports_gpu_without_manifest_or_old_manifest_is_unverified(
    tmp_path,
):
    from tests.gpu_capture_helpers import write_capture_files

    report_dir = tmp_path / "report"
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {"vendor_id": 1, "device_id": 2, "description": "GPU"},
        "frame": {"index": 0, "begin_ns": 0, "end_ns": 1000},
        "resources": [],
        "events": [
            {
                "index": 0,
                "kind": "draw",
                "name": "Draw",
                "timestamp_ns": 1,
                "details": {"index_count": 3},
            }
        ],
        "warnings": [],
        "complete": True,
    }
    for scene, write_manifest in (
        ("scene_no_manifest", None),
        ("scene_old_manifest", {"version": 1, "captures": [{"name": "cap_one", "path": "gpu/cap_one/capture.json"}]}),
    ):
        scene_dir = report_dir / scene
        scene_dir.mkdir(parents=True)
        (scene_dir / "result.json").write_text(
            json.dumps(
                {
                    "app": "demo",
                    "platform": "Windows",
                    "model": "gpu",
                    "devices": "local",
                    "ctime": "2026-03-01-00-00-00",
                    "video": 0,
                    "cores": 0,
                }
            ),
            encoding="utf-8",
        )
        write_capture_files(scene_dir / "gpu" / "cap_one", doc)
        if write_manifest is not None:
            (scene_dir / "gpu" / "manifest.json").write_text(
                json.dumps(write_manifest), encoding="utf-8"
            )
    service, _, _, _ = make_service(tmp_path, store=_real_store(report_dir))
    reports = {item.scene: item for item in service.list_reports()}
    for scene in ("scene_no_manifest", "scene_old_manifest"):
        info = reports[scene]
        assert info.report_type == "gpu_frame", scene
        validation = info.completeness["capture_validation"]
        assert validation["status"] == "unverified", (scene, validation)
        assert validation["invalid"] == 0, (scene, validation)
        assert validation["unverified"] == 1, (scene, validation)
        assert info.health == "warning", (scene, info.health)


def test_list_reports_retry_stops_immediately_when_service_closed(
    tmp_path, monkeypatch
):
    report_dir = tmp_path / "report"
    _write_scene(report_dir, "scene_closed")
    base_store = _real_store(report_dir)
    original_read = base_store.read_result
    attempts = {"count": 0}

    def failing_read(scene):
        attempts["count"] += 1
        raise OSError("temporarily locked")

    base_store.read_result = failing_read
    service, _, _, _ = make_service(tmp_path, store=base_store)
    service.mark_closed()
    warnings = []

    class _Logger:
        def warning(self, fmt, *args):
            warnings.append(fmt % args if args else fmt)

        def debug(self, *_args, **_kwargs):
            pass

        def info(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(service_module, "logger", _Logger())
    assert service.list_reports() == []
    assert attempts["count"] == 1
    assert warnings
