# -*- coding: utf-8 -*-
"""Desktop parity tests: settings-driven capture, Unity Profiler flow, thresholds."""
from __future__ import annotations

import copy
import json
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QThreadPool, Signal
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from perfcattle.application import DeviceInfo, ReportInfo, SessionInfo, TargetInfo
from perfcattle.core.selection_cache import ApmSelectionCache
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop.pages.compare_page import ComparePage
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.pages.settings_page import SettingsPage


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(predicate, timeout=3.0):
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while True:
        app.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


class _Core:
    def __init__(self):
        self.is_running = False
        self.is_stopping = False
        self.start_options = []
        self.stop_calls = 0
        self.select_calls = []
        self.save_calls = []
        self.selection_cache = {}
        self.devices = [
            DeviceInfo(
                device_id="serial-1",
                platform="Android",
                name="Pixel 7",
                display_name="serial-1(Pixel 7)",
            )
        ]
        self.packages = ["com.demo.game"]
        self.processes = ["100:com.demo.game:main"]
        self.is_closed = False

    def subscribe(self, callback):
        return lambda: None

    def list_devices(self, platform):
        return list(self.devices)

    def list_packages(self, platform, device):
        return list(self.packages)

    def list_processes(self, platform, device, package, **kwargs):
        return list(self.processes)

    def load_selection(self):
        return copy.deepcopy(self.selection_cache)

    def save_selection(
        self,
        platform,
        device,
        package_name=None,
        process_name=None,
        ios_targets=None,
    ):
        self.save_calls.append(
            {
                "platform": platform,
                "device": device,
                "package_name": package_name,
                "process_name": process_name,
                "ios_targets": ios_targets,
            }
        )
        platform_cache = self.selection_cache.setdefault(platform, {})
        devices = platform_cache.setdefault("devices", {})
        entry = devices.setdefault(device, {})
        if package_name is not None:
            entry["packageName"] = str(package_name).strip()
        if process_name is not None:
            entry["processName"] = str(process_name).strip()
        if ios_targets is not None:
            entry["iosTargets"] = dict(ios_targets)
        platform_cache["lastDevice"] = device
        return self.selection_cache

    def select_target(self, platform, device, package, process=None, **kwargs):
        self.select_calls.append(
            {
                "platform": platform,
                "device": device,
                "package": package,
                "process": process,
            }
        )
        return TargetInfo(
            platform=platform,
            device=device,
            device_id=device,
            package=package,
            process=process,
        )

    def start_apm(self, options):
        self.start_options.append(options)
        self.is_running = True
        return SessionInfo(
            platform=options.platform,
            device=options.device,
            package=options.package,
            process=options.process,
            running=True,
        )

    def stop_apm(self):
        self.stop_calls += 1
        self.is_running = False
        return ReportInfo(scene="scene-1")


class _UnityCore(_Core):
    def __init__(self, report_dir=""):
        super().__init__()
        self.report_dir = report_dir
        self.unity_calls = []
        self.arm_result = {
            "status": 1,
            "available": True,
            "arming": False,
            "mode": "protocol",
            "unity_version": "2022.3.62f2",
            "recording": False,
        }
        self.wait_result = dict(self.arm_result)
        self.start_result = dict(self.arm_result, recording=True)
        self.stats_result = {
            "status": 1,
            "available": True,
            "recording": True,
            "mode": "protocol",
            "unity_version": "2022.3.62f2",
            "values": {"cpu_frame_ms": 16.2, "draw_calls": 300},
            "frame": 42,
        }
        self.snapshot_result = {
            "status": 1,
            "name": "memory_1.snap",
            "size": 2 * 1024 * 1024,
        }
        self.frame_result = {
            "status": 1,
            "name": "frame_debugger_1.frame-debugger.json",
            "frames": 1,
            "event_count": 12,
        }
        self.capture_rows = {
            "memory": [
                {
                    "scene": "unity_1",
                    "name": "memory_1.snap",
                    "kind": "memory",
                    "captured_at": "2026-12-25 10:00:00",
                    "app": "com.demo.game",
                    "size": 2048,
                }
            ],
            "frame": [],
        }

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
        self.unity_calls.append(
            (
                "arm",
                platform,
                device,
                package,
                process,
                deep_profiling,
                areas,
                record,
                fresh,
            )
        )
        return dict(self.arm_result, recording=bool(record))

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
        self.unity_calls.append(
            ("wait", platform, device, package, process, record, fresh, timeout)
        )
        return dict(self.wait_result)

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
        self.unity_calls.append(
            ("start", platform, device, package, process, record)
        )
        return dict(self.start_result)

    def unity_stop(self):
        self.unity_calls.append(("stop",))
        return {"status": 1}

    def unity_disarm(self, stop=False, discard=False, idle_only=False):
        self.unity_calls.append(("disarm", stop, discard, idle_only))
        return {"status": 1, "available": False}

    def unity_options(self, deep_profiling=None, areas=None):
        self.unity_calls.append(("options", deep_profiling, areas))
        return {"status": 1}

    def unity_stats(self):
        self.unity_calls.append(("stats",))
        return dict(self.stats_result)

    def unity_snapshot(self, flags=None):
        self.unity_calls.append(("snapshot", flags))
        return dict(self.snapshot_result)

    def unity_versions(self):
        return {
            "status": 1,
            "areas": [
                {"name": "CPU", "label": "CPU Usage", "default_enabled": True},
                {"name": "GPU", "label": "GPU Usage", "default_enabled": True},
            ],
            "default_areas": ["CPU", "GPU"],
        }

    def list_unity_captures(self, kind):
        self.unity_calls.append(("list_captures", kind))
        return list(self.capture_rows.get(kind, []))

    def load_unity_capture(self, scene, name):
        self.unity_calls.append(("load_capture", scene, name))
        return {
            "scene": scene,
            "name": name,
            "kind": "memory",
            "data": {"memory_stats": {}, "captures": []},
            "report_dir": self.report_dir,
        }

    def capture_unity_frame(self, frames=1, timeout=10):
        self.unity_calls.append(("frame", frames, timeout))
        return dict(self.frame_result)

    def export_unity_helper(self, destination):
        self.unity_calls.append(("helper", destination))
        return {"status": 1, "path": destination, "bytes": 100}


class _Service(QObject):
    eventReceived = Signal(object)
    errorOccurred = Signal(str)

    def __init__(self, core):
        super().__init__()
        self.core = core
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(4)
        self.is_closed = False

    @property
    def is_active(self):
        return bool(self.core.is_running or self.core.is_stopping)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        core = self.__dict__.get("core")
        if core is not None and hasattr(core, name):
            return getattr(core, name)
        raise AttributeError(name)

    def close(self):
        self.is_closed = True


def _settings_values(**overrides):
    values = {
        "collectCpu": "1",
        "collectMemory": "1",
        "collectNetwork": "1",
        "collectNetworkWifi": "1",
        "collectFileIO": "1",
        "collectFps": "1",
        "collectFpsSurfaceView": "1",
        "collectRecordScreen": "0",
        "collectGpu": "1",
        "collectGpuStats": "0",
        "collectBattery": "0",
        "collectMemoryDetail": "0",
        "collectThermal": "0",
        "collectCpuCore": "0",
        "collectDisk": "0",
        "collectEnergy": "0",
        "collectUnity": "0",
        "duration": 0,
        "recordMaxSize": "720",
        "recordMaxFps": "60",
        "recordVideoBitRate": "4M",
        "recordNoAudio": "1",
        "cpuWarning": 0,
        "memWarning": 0,
        "fpsWarning": 0,
        "gpuWarning": 0,
        "unityDeepProfiling": "0",
        "unityAreas": "",
    }
    values.update(overrides)
    return values


def _make_page(tmp_path, monkeypatch, core):
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    service = _Service(core)
    page = LivePage(service)
    page.refresh_devices()
    assert _wait_until(
        lambda: page.device_combo.count() > 0 and page.package_combo.count() > 0
    )
    if page.package_combo.currentText() != "com.demo.game":
        page.package_combo.setEditText("com.demo.game")
        page._on_package_editing_finished()
    assert _wait_until(lambda: page.process_combo.count() > 0)
    return page, service


def test_live_page_settings_drive_capture_options_duration_and_thresholds(
    tmp_path, monkeypatch
):
    values = _settings_values(
        collectCpu="1",
        collectMemory="1",
        collectFps="1",
        collectGpu="0",
        collectNetwork="0",
        collectFileIO="0",
        collectGpuStats="1",
        collectBattery="1",
        collectDisk="1",
        collectMemoryDetail="1",
        collectThermal="1",
        collectCpuCore="1",
        collectNetworkWifi="0",
        collectFpsSurfaceView="0",
        collectRecordScreen="1",
        duration=5,
        recordMaxSize="1080",
        recordMaxFps="30",
        recordVideoBitRate="6M",
        recordNoAudio="0",
        cpuWarning=80,
        memWarning=900,
        fpsWarning=30,
        gpuWarning=70,
        netdataRecvWarning=50,
        netdataSendWarning=10,
        betteryWarning=20,
    )
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(values)
    core = _Core()
    page, service = _make_page(tmp_path, monkeypatch, core)
    try:
        summary = page.metrics_summary_label.text()
        assert "CPU" in summary and "GPU 状态" in summary
        assert "网络" not in summary
        assert page._thresholds == {
            "cpu": 80,
            "memory": 900,
            "fps": 30,
            "gpu": 70,
            "network_recv": 50,
            "network_send": 10,
            "battery": 20,
        }

        page._on_event(
            {
                "kind": "metric",
                "payload": {
                    "metric": "cpu",
                    "values": {"appCpuRate": 85.0, "systemCpuRate": 95.0},
                },
            }
        )
        card = page.metric_grid.card("cpu")
        assert card is not None and card.warning is True
        assert "超过告警阈值 80%" in card.toolTip()
        page._on_event(
            {
                "kind": "metric",
                "payload": {
                    "metric": "cpu",
                    "values": {"appCpuRate": 25.0, "systemCpuRate": 40.0},
                },
            }
        )
        assert card.warning is False
        assert page.live_charts.chart("cpu") is not None
        assert page.live_charts.chart("cpu").has_data()
        page._on_event(
            {
                "kind": "metric",
                "payload": {"metric": "fps", "values": {"fps": 25.0, "jank": 0}},
            }
        )
        assert page.metric_grid.card("fps").warning is True
        page._on_event(
            {
                "kind": "metric",
                "payload": {
                    "metric": "network",
                    "values": {"upflow": 12.0, "downflow": 60.0},
                },
            }
        )
        network_card = page.metric_grid.card("network")
        assert network_card.warning is True
        assert "超过阈值" in network_card.toolTip()
        page._on_event(
            {
                "kind": "metric",
                "payload": {"metric": "battery", "values": {"level": 15.0}},
            }
        )
        battery_card = page.metric_grid.card("battery")
        assert battery_card.warning is True
        assert "低于告警阈值" in battery_card.toolTip()

        page.start_capture()
        assert _wait_until(lambda: len(core.start_options) == 1)
        options = core.start_options[0]
        assert options.metrics["cpu"] is True
        assert options.metrics["gpu"] is False
        assert options.metrics["network"] is False
        assert options.metrics["file_io"] is False
        assert options.metrics["gpu_stats"] is True
        assert options.metrics["battery"] is True
        assert options.metrics["cpu_core"] is True
        assert options.metrics["memory_detail"] is True
        assert options.metrics["thermal"] is True
        assert options.wifi is False
        assert options.surfaceview is False
        assert options.record is True
        assert options.thermal is True
        assert options.record_options == {
            "record_max_size": "1080",
            "record_max_fps": "30",
            "record_video_bit_rate": "6M",
            "record_no_audio": "0",
        }
        assert _wait_until(page._duration_timer.isActive)
        assert page._duration_timer.interval() == 5 * 60 * 1000

        page.stop_capture()
        assert _wait_until(lambda: core.stop_calls == 1)
        assert not page._duration_timer.isActive()
    finally:
        page.close()


def test_live_page_unity_connect_start_snapshot_frame_and_stop(tmp_path, monkeypatch):
    core = _UnityCore(str(tmp_path))
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(_settings_values(duration=0))
    page, service = _make_page(tmp_path, monkeypatch, core)
    try:
        # FrameDebugger is gated on a live Unity connection in the real flow.
        assert not page.unity_button.isEnabled()
        page.capture_unity_frame()
        assert core.unity_calls == []
        assert "请先连接 Unity" in page.log_panel.text()
        assert "Unity 未连接" in page.status_label.text()

        page.unity_switch.setChecked(True)
        assert _wait_until(
            lambda: any(call[0] == "arm" for call in core.unity_calls)
            and page._unity_connected
        )
        assert "已连接" in page.unity_status_label.text()
        # Unconfigured unityAreas must send the default module set so the
        # player enables profiler counter categories; otherwise the protocol
        # connects but live counter tiles stay empty.
        arm_call = next(c for c in core.unity_calls if c[0] == "arm")
        assert isinstance(arm_call[6], list)
        assert {"CPU", "GPU", "Rendering", "Memory"}.issubset(set(arm_call[6]))

        page.start_capture()
        assert _wait_until(
            lambda: len(core.start_options) == 1
            and any(call[0] == "start" for call in core.unity_calls)
            and "Unity 采集已开始" in page.log_panel.text()
        )
        kinds = [call[0] for call in core.unity_calls]
        assert kinds.index("wait") < kinds.index("start")
        wait_call = next(c for c in core.unity_calls if c[0] == "wait")
        assert wait_call[1:5] == (
            "Android",
            "serial-1",
            "com.demo.game",
            "100:com.demo.game:main",
        )
        assert wait_call[5:8] == (False, True, 15.0)
        start_call = next(c for c in core.unity_calls if c[0] == "start")
        assert start_call[-1] is True
        assert page._unity_connected is True
        assert "Unity 采集已开始" in page.log_panel.text()

        page._poll_unity_stats()
        assert _wait_until(
            lambda: page.unity_tile_labels["cpu_frame_ms"].text() == "16.2 ms"
            and page.unity_tile_labels["draw_calls"].text() == "300"
        )
        assert "已录制" in page.unity_status_label.text()

        assert page.unity_snapshot_button.isEnabled()
        page.unity_snapshot_button.click()
        assert _wait_until(
            lambda: any(call[0] == "snapshot" for call in core.unity_calls)
            and "MemoryProfiler 快照已保存" in page.log_panel.text()
        )
        assert "memory_1.snap" in page.log_panel.text()
        assert _wait_until(lambda: page.unity_capture_list.count() == 1)
        assert "内存" in page.unity_capture_list.item(0).text()

        page.unity_frames_spin.setValue(3)
        core.frame_result = {
            "status": 1,
            "name": "frame_debugger_1.frame-debugger.json",
            "frames": 3,
            "event_count": 12,
        }
        page.unity_button.click()
        assert _wait_until(
            lambda: ("frame", 3, 10) in core.unity_calls
            and "FrameDebugger 抓帧完成" in page.log_panel.text()
        )
        assert "12 个事件" in page.log_panel.text()
        assert "3 帧" in page.log_panel.text()

        # A status=0 capture result must be reported as failure, not success.
        page.log_panel.clear()
        core.frame_result = {"status": 0, "msg": "helper mode unsupported"}
        page.unity_button.click()
        assert _wait_until(
            lambda: "FrameDebugger 抓帧失败: helper mode unsupported"
            in page.log_panel.text()
        )
        assert "FrameDebugger 抓帧完成" not in page.log_panel.text()
        assert "抓帧失败" in page.status_label.text()

        page.stop_capture()
        assert _wait_until(
            lambda: core.stop_calls == 1
            and "采集已停止" in page.status_label.text()
        )
        disarm_calls = [call for call in core.unity_calls if call[0] == "disarm"]
        assert disarm_calls and disarm_calls[-1][1] is False
        assert page._unity_connected is False
        assert "采集已停止" in page.status_label.text()
    finally:
        page.close()


def test_unity_switch_persists_setting_and_requires_allowed_platform(
    tmp_path, monkeypatch
):
    core = _UnityCore(str(tmp_path))
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(_settings_values(collectUnity="0"))
    page, service = _make_page(tmp_path, monkeypatch, core)
    try:
        page.unity_switch.setChecked(True)
        assert _wait_until(
            lambda: any(call[0] == "arm" for call in core.unity_calls)
        )
        stored = json.loads(
            (tmp_path / "apm_settings.json").read_text(encoding="utf-8")
        )
        assert stored["collectUnity"] == "1"
        assert stored["unityDeepProfiling"] == "0"

        page.unity_switch.setChecked(False)
        assert _wait_until(
            lambda: any(call[0] == "disarm" for call in core.unity_calls)
        )
        disarm = [call for call in core.unity_calls if call[0] == "disarm"][-1]
        assert disarm[1] is True
        assert page._unity_connected is False
    finally:
        page.close()


class _IOSCore(_Core):
    def __init__(self):
        super().__init__()
        self.packages = ["com.demo.ios"]
        self.processes = ["7:com.demo.ios"]

    def list_ios_processes(self, device, package):
        return [
            {
                "pid": 7,
                "name": "com.demo.ios",
                "process": "7:com.demo.ios",
                "start": "start-1",
                "kind": "app",
            }
        ]


def test_live_page_ios_selection_persists_targets_and_passes_process_start(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(_settings_values())
    core = _IOSCore()
    page, service = _make_page(tmp_path, monkeypatch, core)
    try:
        page.platform_combo.setCurrentText("iOS")
        assert _wait_until(lambda: page.device_combo.count() > 0)
        page.package_combo.setEditText("com.demo.ios")
        page._on_package_editing_finished()
        assert _wait_until(
            lambda: page.process_combo.currentText() == "7:com.demo.ios"
        )
        saves = [call for call in core.save_calls if call["platform"] == "iOS"]
        assert any(
            call["package_name"] == "com.demo.ios"
            and call["process_name"] == "com.demo.ios"
            and call["ios_targets"]
            == {"process": "com.demo.ios", "network_process": ""}
            for call in saves
        )

        page.start_capture()
        assert _wait_until(lambda: len(core.start_options) == 1)
        assert core.start_options[0].process_start == "start-1"
        assert core.start_options[0].process == "7:com.demo.ios"
    finally:
        page.close()


class _IOSDepsCore(_IOSCore):
    def __init__(self):
        super().__init__()
        self.deps_check_calls = []
        self.deps_install_calls = []
        self.deps_state = "missing"

    def ios_dependencies_check(self, device):
        self.deps_check_calls.append(device)
        return {
            "status": 1,
            "ios_version": "17.5",
            "profile": "modern",
            "state": self.deps_state,
            "error": "",
        }

    def ios_dependencies_install(self, profile):
        self.deps_install_calls.append(profile)
        self.deps_state = "installing"
        return {"status": 1, "state": "installing", "profile": profile}

    def ios_dependencies_status(self, profile):
        return {"status": 1, "state": "ready", "profile": profile}


def test_live_page_ios_dependency_check_and_install_flow(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(_settings_values())
    core = _IOSDepsCore()
    page, service = _make_page(tmp_path, monkeypatch, core)
    try:
        page.platform_combo.setCurrentText("iOS")
        assert _wait_until(
            lambda: core.deps_check_calls
            and "依赖未就绪" in page.ios_deps_label.text()
        )
        assert page.ios_deps_button.text() == "安装依赖"
        assert page.ios_deps_container.isVisible() or not page.isVisible()

        monkeypatch.setattr(
            QMessageBox, "question", lambda *args, **kwargs: QMessageBox.Yes
        )
        page.ios_deps_button.click()
        assert _wait_until(
            lambda: core.deps_install_calls == ["modern"]
            and "正在准备" in page.ios_deps_label.text()
        )
        page._poll_ios_deps_status()
        assert _wait_until(
            lambda: "依赖已就绪" in page.ios_deps_label.text()
            and page.ios_deps_button.text() == "重新检查"
        )
    finally:
        page.close()


def test_live_page_unity_helper_download(tmp_path, monkeypatch):
    core = _UnityCore(str(tmp_path))
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(_settings_values())
    page, service = _make_page(tmp_path, monkeypatch, core)
    try:
        target = tmp_path / "helper.zip"
        monkeypatch.setattr(
            QFileDialog,
            "getSaveFileName",
            lambda *args, **kwargs: (str(target), "ZIP (*.zip)"),
        )
        page.unity_helper_button.click()
        assert _wait_until(
            lambda: ("helper", str(target)) in core.unity_calls
            and "Unity 采集脚本已保存" in page.log_panel.text()
        )
    finally:
        page.close()


def test_settings_page_new_thresholds_and_select_all(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    monkeypatch.setattr(
        ApmSelectionCache,
        "CACHE_PATH",
        str(tmp_path / "apm_selection.json"),
    )
    page = SettingsPage()
    try:
        page.net_recv_warning_spin.setValue(55)
        page.net_send_warning_spin.setValue(15)
        page.battery_warning_spin.setValue(25)
        page._set_all_collect_checks(True)
        assert all(check.isChecked() for check in page.collect_checks.values())
        page._set_all_collect_checks(False)
        assert not any(
            check.isChecked() for check in page.collect_checks.values()
        )
        page.collect_checks["collectCpu"].setChecked(True)
        assert page.save() is True
        stored = json.loads(
            (tmp_path / "apm_settings.json").read_text(encoding="utf-8")
        )
        assert stored["netdataRecvWarning"] == 55
        assert stored["netdataSendWarning"] == 15
        assert stored["betteryWarning"] == 25
        assert stored["collectCpu"] == "1"
        assert stored["collectGpu"] == "0"
    finally:
        page.close()


def test_live_page_auto_refreshes_devices_on_first_show(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(_settings_values(platform="iOS"))
    core = _Core()
    page = LivePage(_Service(core))
    try:
        assert page.platform_combo.currentText() == "iOS"
        page.show()
        assert _wait_until(
            lambda: page.device_combo.count() > 0
            and page.package_combo.count() > 0
        )
    finally:
        page.close()


def test_compare_select_all_and_clear_buttons():
    page = ComparePage(_Service(_Core()))
    try:
        reports = [
            {"scene": "scene_{}".format(index), "app": "com.demo.game",
             "platform": "Android", "devices": "serial-1",
             "ctime": "2026-12-25-10-00-00"}
            for index in range(10)
        ]
        page._populate_report_list(reports)
        page.select_all_button.click()
        selected = page._selected_scenes()
        assert len(selected) == 8
        assert selected == ["scene_{}".format(i) for i in range(8)]
        assert "最多选择" in page.status_label.text()
        page.clear_selection_button.click()
        assert page._selected_scenes() == []
        assert "已清空" in page.status_label.text()
    finally:
        page.close()


def test_report_detail_summary_strip_and_analyze_signal():
    from perfcattle.application import ReportData
    from perfcattle.desktop.pages.report_detail_page import ReportDetailPage

    logs = {
        "cpu": {
            "cpuAppData": [{"x": 0.0, "y": 10.0}, {"x": 1.0, "y": 30.0}]
        },
        "mem": {
            "memTotalData": [{"x": 0.0, "y": 100.0}, {"x": 1.0, "y": 120.0}]
        },
        "fps": {
            "fps": [{"x": 0.0, "y": 59.0}, {"x": 1.0, "y": 60.0}],
            "jank": [{"x": 0.0, "y": 1.0}],
        },
        "gpu": {"gpu": [{"x": 0.0, "y": 40.0}, {"x": 1.0, "y": 50.0}]},
        "unity_stats": {
            "charts": {
                "cpu_frame_ms": [{"x": 0.0, "y": 16.0}, {"x": 1.0, "y": 18.0}]
            }
        },
    }
    report = ReportData(
        scene="scene_a",
        logs=logs,
        time_range={"min": 0.0, "max": 2.0},
        metadata={"app": "com.demo.game", "platform": "Android"},
    )
    page = ReportDetailPage(_Service(_Core()))
    scenes = []
    page.analyzeRequested.connect(scenes.append)
    try:
        assert not page.analyze_button.isEnabled()
        page.set_report(report)
        titles = [entry[2] for entry in page.summary_strip.entries]
        assert "CPU 应用" in titles
        assert "内存" in titles
        assert "FPS" in titles
        assert "GPU" in titles
        assert "Unity 帧耗时" in titles
        entries = {entry[2]: entry for entry in page.summary_strip.entries}
        assert entries["CPU 应用"][3] == "20 %"
        assert "峰值 30%" in entries["CPU 应用"][4]
        assert entries["内存"][3] == "120 MB"
        assert "Jank 1" in entries["FPS"][4]
        assert entries["GPU"][3] == "50 %"
        assert entries["Unity 帧耗时"][3] == "17 ms"
        assert page.analyze_button.isEnabled()
        page.analyze_button.click()
        assert scenes == ["scene_a"]

        page.set_report(None)
        assert page.summary_strip.entries == []
        assert not page.analyze_button.isEnabled()
    finally:
        page.close()


def test_metric_grid_sparkline_history_and_reset():
    from perfcattle.desktop.widgets.metric_grid import MetricGrid

    grid = MetricGrid()
    grid.update_metric("cpu", {"values": {"appCpuRate": 10.0, "systemCpuRate": 20.0}})
    card = grid.card("cpu")
    assert card.sparkline.values == [10.0]
    assert card.sparkline.isHidden()
    grid.update_metric("cpu", {"values": {"appCpuRate": 30.0, "systemCpuRate": 40.0}})
    assert card.sparkline.values == [10.0, 30.0]
    assert not card.sparkline.isHidden()
    grid.update_metric(
        "gpu_stats",
        {"values": {"data": {"gpu_util": 42.0, "gpu_clock": 500}}},
    )
    gpu_card = grid.card("gpu_stats")
    assert gpu_card.sparkline.values == [42.0]
    grid.reset_history()
    assert card.sparkline.values == []
    assert card.sparkline.isHidden()
    assert gpu_card.sparkline.values == []
    card.close()
    gpu_card.close()
    grid.close()


class _LogcatCore(_Core):
    def __init__(self):
        super().__init__()
        self.logcat_calls = []

    def logcat_command(self, platform, device, process=None, app_only=True, **kwargs):
        import sys

        self.logcat_calls.append((platform, device, process, app_only))
        return [
            sys.executable,
            "-u",
            "-c",
            "import time\n"
            "print('hello-logcat', flush=True)\n"
            "print('ERROR boom', flush=True)\n"
            "time.sleep(20)",
        ]


def test_live_page_logcat_start_filter_clear_and_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", str(tmp_path / "apm_settings.json")
    )
    ApmSettingsCache.save_all(_settings_values())
    core = _LogcatCore()
    page, service = _make_page(tmp_path, monkeypatch, core)
    try:
        panel = page.logcat_panel
        assert panel.start_button.isEnabled()
        panel.filter_edit.setText("ERROR")
        panel.start_button.click()
        assert _wait_until(
            lambda: core.logcat_calls
            and "ERROR boom" in panel.text()
            and "hello-logcat" not in panel.text()
        )
        assert core.logcat_calls == [
            ("Android", "serial-1", "100:com.demo.game:main", True)
        ]
        panel.filter_edit.clear()
        assert _wait_until(
            lambda: "hello-logcat" in panel.text()
            and "ERROR boom" in panel.text()
        )
        panel.copy_button.click()
        app = QApplication.instance()
        assert "hello-logcat" in app.clipboard().text()
        panel.clear_button.click()
        assert panel.text() == ""
        panel.stop_button.click()
        assert _wait_until(lambda: not panel.stop_button.isEnabled())
        assert "Logcat 已停止" in panel.status_label.text()
        assert panel.start_button.isEnabled()
    finally:
        page.close()


def test_i18n_roundtrip_widget_tree_and_status_pill():
    from PySide6.QtWidgets import (
        QComboBox,
        QLabel,
        QPushButton,
        QTableWidget,
        QTabWidget,
    )

    from perfcattle.desktop import i18n
    from perfcattle.desktop.theme import set_status_pill

    label = QLabel("实时采集")
    button = QPushButton("开始采集")
    tabs = QTabWidget()
    tabs.addTab(QLabel("x"), "基础")
    combo = QComboBox()
    combo.addItems(["中文", "English"])
    table = QTableWidget(1, 2)
    table.setHorizontalHeaderLabels(["场景", "应用"])
    status = QLabel("就绪")
    try:
        i18n.set_language("en")
        for widget in (label, button, tabs, combo, table, status):
            i18n.apply_language(widget)
        set_status_pill(status, "就绪")
        assert label.text() == "Live Capture"
        assert button.text() == "Start Capture"
        assert tabs.tabText(0) == "General"
        assert combo.itemText(0) == "Chinese"
        assert table.horizontalHeaderItem(0).text() == "Scene"
        assert status.text() == "Ready"
        assert i18n.translate_text("发现 2 个设备") == "Found 2 device(s)"
        assert i18n.translate_text("时间范围: 0.00 – 6.00 秒") == (
            "Range: 0.00 – 6.00 s"
        )

        i18n.set_language("cn")
        for widget in (label, button, tabs, combo, table, status):
            i18n.apply_language(widget)
        set_status_pill(status, "就绪")
        assert label.text() == "实时采集"
        assert button.text() == "开始采集"
        assert tabs.tabText(0) == "基础"
        assert combo.itemText(0) == "中文"
        assert table.horizontalHeaderItem(0).text() == "场景"
        assert status.text() == "就绪"
    finally:
        i18n.set_language("cn")


def test_main_window_switches_language_via_settings(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QLabel

    from perfcattle.desktop import i18n
    from perfcattle.desktop.main_window import MainWindow

    settings_path = tmp_path / "apm_settings.json"
    selection_path = tmp_path / "apm_selection.json"
    monkeypatch.setattr(ApmSettingsCache, "CACHE_PATH", str(settings_path))
    monkeypatch.setattr(
        ApmSelectionCache, "CACHE_PATH", str(selection_path)
    )
    ApmSettingsCache.save_all(_settings_values(language="en"))
    core = _Core()
    window = MainWindow(_Service(core))
    try:
        i18n.set_language("en")
        i18n.apply_language(window)
        assert window.nav_list.item(0).text() == "Live Capture"
        assert window.settings_page.tabs.tabText(0) == "General"
        assert window.statusBar().currentMessage() == "Ready"
        labels = [
            label.text()
            for label in window.live_page.findChildren(QLabel)
        ]
        assert "Live Capture" in labels
        assert "采集目标" not in labels

        window.settings_page.language_combo.setCurrentIndex(
            window.settings_page.language_combo.findData("cn")
        )
        assert window.settings_page.save() is True
        assert window.nav_list.item(0).text() == "实时采集"
        assert window.settings_page.tabs.tabText(0) == "基础"
        labels = [
            label.text()
            for label in window.live_page.findChildren(QLabel)
        ]
        assert "实时采集" in labels
    finally:
        window.close()
        i18n.set_language("cn")
