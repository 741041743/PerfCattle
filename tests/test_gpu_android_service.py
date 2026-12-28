# -*- encoding: utf-8 -*-
"""Application-service tests for Android GPU capture integrated with targets."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from perfcattle.application.service import PerfCattleService
from perfcattle.gpu.android_controller import (
    AndroidGpuCapture,
    AndroidGpuError,
    android_layer_apk_path,
)
from perfcattle.gpu.schema import summarize_capture
from perfcattle.gpu.store import MANIFEST_FILENAME
from perfcattle.report.manager import ReportStore
from tests.gpu_capture_helpers import write_capture_files


class _Devices:
    adb = "adb-test"

    def __init__(self):
        self.activity = "com.demo.game/.MainActivity"
        self.activity_error = None
        self.launch_calls = []

    def getIdbyDevice(self, device, platform):
        return "serial-1"

    def resolveLauncherActivity(self, device_id, package):
        if self.activity_error is not None:
            raise self.activity_error
        if self.activity:
            return self.activity.format(package=package)
        return ""

    def launchApp(self, device_id, pkg_name, platform):
        self.launch_calls.append((device_id, pkg_name, platform))
        return True

    def getCpuCores(self, deviceId):
        return 8


def _store(tmp_path):
    report_dir = tmp_path / "report"
    report_dir.mkdir(exist_ok=True)
    store = ReportStore()
    store.report_dir = str(report_dir)
    store._log_io.report_dir = str(report_dir)
    return store


class _FakeReplayController:
    def __init__(self):
        self.replay_calls = []

    def set_event_callback(self, callback):
        self.callback = callback

    def replay_json(self, capture_path):
        self.replay_calls.append(str(capture_path))
        return {
            "supported": False,
            "unsupported": ["gpu_command_replay"],
            "warnings": ["GPU command replay is not supported"],
            "thumbnail": None,
        }

    def shutdown(self):
        return None


def _document(api="vulkan"):
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": api,
        "adapter": {
            "vendor_id": 20803,
            "device_id": 1124406273,
            "description": "Adreno (TM) 750",
        },
        "frame": {"index": 0, "begin_ns": 1000, "end_ns": 250000},
        "resources": [
            {
                "id": 1,
                "kind": "swapchain",
                "name": "swapchain",
                "width": 2340,
                "height": 1080,
            },
            {
                "id": 2,
                "kind": "buffer",
                "name": "vertex_buffer",
                "length": 64,
            },
        ],
        "events": [
            {
                "index": 0,
                "kind": "acquire",
                "name": "AcquireNextImage",
                "timestamp_ns": 1000,
                "details": {},
            },
            {
                "index": 1,
                "kind": "draw",
                "name": "Draw",
                "timestamp_ns": 2000,
                "details": {"vertex_count": 3},
            },
            {
                "index": 2,
                "kind": "present",
                "name": "Present",
                "timestamp_ns": 3000,
                "details": {},
            },
        ],
        "warnings": [],
        "complete": True,
    }


class _FakeAndroidController:
    def __init__(self, recorder, *, error=None):
        self.recorder = recorder
        self.error = error
        self.calls = []
        self.detect_calls = []
        self.trigger_calls = []
        self.trigger_event = threading.Event()

    def detect_api(self, serial=None, package=None):
        self.detect_calls.append((serial, package))
        return self.recorder.get("detect_result", "")

    def trigger(self, serial=None):
        self.trigger_calls.append(serial)
        self.trigger_event.set()
        return {
            "ok": True,
            "action": "trigger",
            "serial": serial or "",
            "property": "debug.perfcattle.trigger",
            "value": "1",
            "error": "",
        }

    def capture(
        self,
        serial,
        package,
        layer_apk,
        output_dir,
        app_apk=None,
        frames=1,
        timeout=10.0,
        cancel_event=None,
        *,
        activity="android.app.NativeActivity",
        remote_dir=None,
        poll_interval=None,
        install_layer=True,
        api=None,
        gpu_timing=False,
        wait_trigger=False,
        trigger_delay_ms=0,
        on_stage=None,
        trigger_event=None,
        post_trigger_timeout=None,
    ):
        self.calls.append(
            {
                "serial": serial,
                "package": package,
                "layer_apk": layer_apk,
                "output_dir": output_dir,
                "app_apk": app_apk,
                "frames": frames,
                "timeout": timeout,
                "cancel_event": cancel_event,
                "activity": activity,
                "api": api,
                "wait_trigger": wait_trigger,
                "trigger_delay_ms": trigger_delay_ms,
            }
        )
        self.recorder["controller"] = self
        self.recorder["output_dir"] = output_dir
        if on_stage is not None:
            on_stage("launched")
        if wait_trigger and trigger_delay_ms < 0:
            while not self.trigger_event.wait(0.01):
                if cancel_event is not None and cancel_event.is_set():
                    raise AndroidGpuError("Android GPU capture cancelled", stage="cancel")
        if cancel_event is not None and cancel_event.is_set():
            raise AndroidGpuError("Android GPU capture cancelled", stage="cancel")
        if self.error is not None:
            raise self.error
        doc = _document(api or "vulkan")
        write_capture_files(Path(output_dir), doc)
        return AndroidGpuCapture(
            complete=True,
            api=doc["api"],
            capture_dir=str(output_dir),
            json_path=str(Path(output_dir) / "capture.json"),
            summary=summarize_capture(doc),
            events=doc["events"],
            resources=doc["resources"],
            warnings=[],
            wait_trigger=bool(wait_trigger),
            triggered=bool(wait_trigger),
        )


def _service(tmp_path, devices=None, recorder=None, error=None):
    recorder = recorder if recorder is not None else {}

    def factory(**kwargs):
        recorder["factory_kwargs"] = dict(kwargs)
        return _FakeAndroidController(recorder, error=error)

    replay = _FakeReplayController()
    service = PerfCattleService(
        devices=devices if devices is not None else _Devices(),
        store=_store(tmp_path),
        selection_cache=object(),
        gpu_controller=replay,
        android_gpu_controller_factory=factory,
    )
    return service, replay, recorder


def _events(service):
    events = []
    service.subscribe(lambda event: events.append(event))
    return events


def test_android_layer_apk_path_resolves_explicit_env_and_built_assets(tmp_path, monkeypatch):
    explicit = tmp_path / "perfcattle-gpulayer.apk"
    explicit.write_bytes(b"apk")
    assert android_layer_apk_path("vulkan", explicit=explicit) == str(explicit)
    with pytest.raises(FileNotFoundError):
        android_layer_apk_path("vulkan", explicit=tmp_path / "missing.apk")

    env_dir = tmp_path / "layers"
    env_dir.mkdir()
    gles_apk = env_dir / "perfcattle-gleslayer.apk"
    gles_apk.write_bytes(b"apk")
    monkeypatch.setenv("PERFCATTLE_ANDROID_GPU_DIR", str(env_dir))
    assert android_layer_apk_path("gles") == str(gles_apk)

    with pytest.raises(ValueError):
        android_layer_apk_path("metal")


def test_android_layer_apk_path_resolves_frozen_package_assets(tmp_path, monkeypatch):
    meipass = tmp_path / "app" / "_internal"
    gpu_dir = meipass / "assets" / "android" / "gpu"
    gpu_dir.mkdir(parents=True)
    vulkan_apk = gpu_dir / "perfcattle-gpulayer.apk"
    vulkan_apk.write_bytes(b"apk")
    monkeypatch.delenv("PERFCATTLE_ANDROID_GPU_DIR", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "PerfCattle.exe"))

    assert android_layer_apk_path("vulkan") == str(vulkan_apk)


def test_service_resolve_activity_normalizes_component_and_validates(tmp_path):
    devices = _Devices()
    service, _replay, _recorder = _service(tmp_path, devices=devices)

    assert service.resolve_activity("Android", "Pixel", "com.demo.game") == (
        ".MainActivity"
    )
    devices.activity = "com.demo.game/com.demo.game.UnityPlayerActivity"
    assert service.resolve_activity("Android", "Pixel", "com.demo.game") == (
        "com.demo.game.UnityPlayerActivity"
    )
    devices.activity = ""
    with pytest.raises(RuntimeError, match="no launchable activity"):
        service.resolve_activity("Android", "Pixel", "com.demo.game")
    with pytest.raises(ValueError):
        service.resolve_activity("iOS", "udid", "com.demo.game")


def test_service_android_gpu_capture_archives_as_android_gpu_scene(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    recorder = {}
    service, replay, recorder = _service(tmp_path, recorder=recorder)
    events = _events(service)
    cancel_event = threading.Event()

    capture = service.gpu_capture_android_frame(
        "Android",
        "Pixel(Pixel 8)",
        "com.demo.game",
        api="gles",
        frames=2,
        timeout=12.0,
        wait_trigger=True,
        trigger_delay_ms=500,
        options={"layer_apk": str(layer_apk), "devices": "Pixel(Pixel 8)"},
        cancel_event=cancel_event,
    )

    assert recorder["factory_kwargs"] == {"adb": "adb-test", "api": "gles"}
    call = recorder["controller"].calls[0]
    assert call["serial"] == "serial-1"
    assert call["package"] == "com.demo.game"
    assert call["layer_apk"] == str(layer_apk)
    assert call["activity"] == ".MainActivity"
    assert call["api"] == "gles"
    assert call["frames"] == 2
    assert call["timeout"] == 12.0
    assert call["wait_trigger"] is True
    assert call["trigger_delay_ms"] == 500
    assert call["cancel_event"] is cancel_event
    assert not Path(recorder["output_dir"]).exists()

    assert capture.complete is True
    assert capture.api == "gles"
    assert capture.scene.startswith("gpu_")
    assert capture.exe == "com.demo.game"
    assert capture.args == ".MainActivity"
    assert replay.replay_calls
    assert capture.replay is not None
    assert capture.archive_dir
    assert Path(capture.archive_dir, "capture.pccap").is_file()
    assert Path(capture.archive_dir, "capture.json").is_file()
    assert Path(capture.archive_dir, "replay.json").is_file()

    scene_dir = Path(service.store.report_dir) / capture.scene
    result = json.loads((scene_dir / "result.json").read_text(encoding="utf-8"))
    assert result["platform"] == "Android"
    assert result["model"] == "gpu"
    assert result["app"] == "com.demo.game"
    assert result["devices"] == "Pixel(Pixel 8)"
    assert result["gpu_package"] == "com.demo.game"
    assert result["gpu_activity"] == ".MainActivity"

    manifest = json.loads(
        (scene_dir / "gpu" / MANIFEST_FILENAME).read_text(encoding="utf-8")
    )
    entry = manifest["captures"][0]
    assert entry["api"] == "gles"
    assert entry["complete"] is True
    assert entry["exe"] == "com.demo.game"
    assert entry["args"] == ".MainActivity"
    assert entry["has_replay"] is True

    phases = [
        event.payload.get("phase")
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "gpu"
    ]
    assert phases == ["started", "triggered", "archived", "relaunched"]
    archived = [
        event
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "gpu"
        and event.payload.get("phase") == "archived"
    ]
    assert archived[0].payload["scene"] == capture.scene
    assert archived[0].payload["platform"] == "Android"

    report = service.load_report(capture.scene)
    gpu_captures = [item for item in report.captures if item["kind"] == "gpu"]
    assert len(gpu_captures) == 1
    assert gpu_captures[0]["api"] == "gles"
    assert gpu_captures[0]["complete"] is True


def test_service_android_gpu_capture_manual_trigger_waits_for_trigger(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    service, _replay, recorder = _service(tmp_path)
    events = _events(service)
    result_box = {}

    def run():
        try:
            result_box["capture"] = service.gpu_capture_android_frame(
                "Android", "Pixel", "com.demo.game",
                api="vulkan", timeout=5.0, manual_trigger=True,
                wait_trigger=False, trigger_delay_ms=123,
                options={"layer_apk": str(layer_apk)},
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            result_box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    try:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if any(
                event.kind == "capture_progress"
                and event.payload.get("scope") == "gpu"
                and event.payload.get("phase") == "armed"
                for event in events
            ):
                break
            time.sleep(0.01)
        assert any(
            event.kind == "capture_progress"
            and event.payload.get("phase") == "armed"
            for event in events
        )
        call = recorder["controller"].calls[0]
        assert call["wait_trigger"] is True
        assert call["trigger_delay_ms"] == -1
        # Manual trigger must wait for the user instead of firing immediately.
        assert "capture" not in result_box
        assert service.gpu_trigger_android_capture()["ok"] is True
        assert recorder["controller"].trigger_calls == ["serial-1"]
        thread.join(5.0)
    finally:
        if thread.is_alive():
            service._android_gpu_session = None
            thread.join(1.0)
    assert "error" not in result_box, result_box.get("error")
    capture = result_box["capture"]
    assert capture.complete is True
    assert capture.api == "vulkan"
    phases = [
        event.payload.get("phase")
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "gpu"
    ]
    assert phases[:3] == ["started", "armed", "triggering"]
    assert "archived" in phases
    assert service._android_gpu_session is None


def test_service_android_gpu_trigger_requires_armed_session(tmp_path):
    service, _replay, _recorder = _service(tmp_path)
    with pytest.raises(RuntimeError, match="no armed"):
        service.gpu_trigger_android_capture()


def test_service_android_gpu_capture_relaunches_app_when_idle(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    devices = _Devices()
    service, _replay, _recorder = _service(tmp_path, devices=devices)
    events = _events(service)

    service.gpu_capture_android_frame(
        "Android", "Pixel", "com.demo.game", api="vulkan",
        options={"layer_apk": str(layer_apk)},
    )
    assert devices.launch_calls == [("serial-1", "com.demo.game", "Android")]
    assert any(
        event.kind == "capture_progress"
        and event.payload.get("phase") == "relaunched"
        for event in events
    )

    devices_opt_out = _Devices()
    service2, _replay2, _recorder2 = _service(
        tmp_path, devices=devices_opt_out
    )
    service2.gpu_capture_android_frame(
        "Android", "Pixel", "com.demo.game", api="vulkan",
        options={"layer_apk": str(layer_apk), "relaunch": False},
    )
    assert devices_opt_out.launch_calls == []


def test_service_android_gpu_capture_auto_detects_graphics_api(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    recorder = {"detect_result": "gles"}
    service, _replay, recorder = _service(tmp_path, recorder=recorder)
    events = _events(service)

    capture = service.gpu_capture_android_frame(
        "Android", "Pixel", "com.demo.game", api="auto",
        options={"layer_apk": str(layer_apk)},
    )

    # The factory creates a detector controller first, then the capture one.
    assert recorder["factory_kwargs"]["api"] == "gles"
    call = recorder["controller"].calls[0]
    assert call["api"] == "gles"
    assert capture.api == "gles"
    started = [
        event.payload for event in events
        if event.kind == "capture_progress"
        and event.payload.get("phase") == "started"
    ][0]
    assert started["api"] == "gles"
    assert started["api_requested"] == "auto"


def test_service_android_gpu_auto_detect_reuses_last_api_when_app_stopped(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    recorder = {"detect_result": "gles"}
    service, _replay, recorder = _service(tmp_path, recorder=recorder)

    first = service.gpu_capture_android_frame(
        "Android", "Pixel", "com.demo.game", api="auto",
        options={"layer_apk": str(layer_apk), "scene": None},
    )
    assert first.api == "gles"

    # A later capture after cleanup stopped the app cannot read its maps, but
    # the same target already detected as GLES earlier in this session.
    recorder["detect_result"] = ""
    second = service.gpu_capture_android_frame(
        "Android", "Pixel", "com.demo.game", api="auto",
        options={"layer_apk": str(layer_apk)},
    )
    assert second.api == "gles"
    assert recorder["controller"].calls[-1]["api"] == "gles"


def test_service_android_gpu_capture_corrects_mismatched_manual_api(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    recorder = {"detect_result": "gles"}
    service, _replay, recorder = _service(tmp_path, recorder=recorder)
    events = _events(service)

    capture = service.gpu_capture_android_frame(
        "Android", "Pixel", "com.demo.game", api="vulkan",
        options={"layer_apk": str(layer_apk)},
    )

    call = recorder["controller"].calls[0]
    assert call["api"] == "gles"
    assert capture.api == "gles"
    started = [
        event.payload for event in events
        if event.kind == "capture_progress"
        and event.payload.get("phase") == "started"
    ][0]
    assert started["api"] == "gles"
    assert started["api_requested"] == "vulkan"
    assert started["api_source"] == "corrected"
    assert started["api_correction_from"] == "vulkan"


def test_service_android_gpu_capture_auto_detect_failure_aborts_before_capture(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    service, _replay, recorder = _service(tmp_path)
    events = _events(service)

    with pytest.raises(RuntimeError, match="auto-detect"):
        service.gpu_capture_android_frame(
            "Android", "Pixel", "com.demo.game", api="auto",
            options={"layer_apk": str(layer_apk)},
        )
    assert "controller" not in recorder
    assert any(
        event.kind == "error" and event.payload.get("scope") == "gpu"
        for event in events
    )


def test_service_android_gpu_capture_attaches_to_existing_report_scene(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    service, _replay, _recorder = _service(tmp_path)
    scene_dir = Path(service.store.report_dir) / "apm_scene"
    scene_dir.mkdir()
    (scene_dir / "result.json").write_text(
        json.dumps(
            {
                "app": "com.demo.game",
                "platform": "Android",
                "model": "normal",
                "devices": "Pixel",
                "ctime": "2026-12-25-10-00-00",
                "video": 0,
                "cores": 8,
            }
        ),
        encoding="utf-8",
    )

    capture = service.gpu_capture_android_frame(
        "Android",
        "Pixel",
        "com.demo.game",
        api="vulkan",
        options={"scene": "apm_scene", "layer_apk": str(layer_apk)},
    )

    assert capture.scene == "apm_scene"
    assert (scene_dir / "gpu" / MANIFEST_FILENAME).is_file()
    assert [report.scene for report in service.list_reports()] == ["apm_scene"]
    report = service.load_report("apm_scene")
    assert any(item["kind"] == "gpu" for item in report.captures)


def test_service_android_gpu_capture_relaunches_app_when_apm_is_active(tmp_path):
    from perfcattle.application import service as service_module

    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    devices = _Devices()
    service, _replay, _recorder = _service(tmp_path, devices=devices)
    service._state = service_module._STATE_RUNNING
    service._target = {"device_id": "serial-1", "package": "com.demo.game"}
    events = _events(service)

    service.gpu_capture_android_frame(
        "Android", "Pixel", "com.demo.game", api="vulkan",
        options={"layer_apk": str(layer_apk)},
    )

    assert devices.launch_calls == [("serial-1", "com.demo.game", "Android")]
    assert any(
        event.kind == "capture_progress"
        and event.payload.get("scope") == "gpu"
        and event.payload.get("phase") == "relaunched"
        for event in events
    )


def test_service_android_gpu_capture_does_not_relaunch_after_deploy_failure(tmp_path):
    from perfcattle.application import service as service_module

    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    devices = _Devices()
    error = AndroidGpuError(
        "layer APK install failed", stage="deploy", cleanup={"force_stopped": False}
    )
    service, _replay, _recorder = _service(
        tmp_path, devices=devices, error=error
    )
    service._state = service_module._STATE_RUNNING
    service._target = {"device_id": "serial-1", "package": "com.demo.game"}
    events = _events(service)

    with pytest.raises(AndroidGpuError, match="install failed"):
        service.gpu_capture_android_frame(
            "Android", "Pixel", "com.demo.game",
            options={"layer_apk": str(layer_apk)},
        )

    assert devices.launch_calls == []
    assert not any(
        event.kind == "capture_progress"
        and event.payload.get("phase") == "relaunched"
        for event in events
    )


def test_service_android_gpu_capture_validates_inputs_without_touching_device(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    service, _replay, recorder = _service(tmp_path)

    with pytest.raises(ValueError, match="Android targets"):
        service.gpu_capture_android_frame(
            "iOS", "udid", "com.demo.game",
            options={"layer_apk": str(layer_apk)},
        )
    with pytest.raises(ValueError, match="unsupported Android GPU API"):
        service.gpu_capture_android_frame(
            "Android", "Pixel", "com.demo.game", api="metal",
            options={"layer_apk": str(layer_apk)},
        )
    with pytest.raises(ValueError, match="frames"):
        service.gpu_capture_android_frame(
            "Android", "Pixel", "com.demo.game", frames=0,
            options={"layer_apk": str(layer_apk)},
        )
    with pytest.raises(ValueError, match="timeout"):
        service.gpu_capture_android_frame(
            "Android", "Pixel", "com.demo.game", timeout=0,
            options={"layer_apk": str(layer_apk)},
        )
    assert "controller" not in recorder

    devices = _Devices()
    devices.activity = ""
    no_activity_service, _replay2, _recorder2 = _service(tmp_path, devices=devices)
    events = _events(no_activity_service)
    with pytest.raises(RuntimeError, match="no launchable activity"):
        no_activity_service.gpu_capture_android_frame(
            "Android", "Pixel", "com.demo.game",
            options={"layer_apk": str(layer_apk)},
        )
    errors = [event for event in events if event.kind == "error"]
    assert len(errors) == 1
    assert errors[0].payload["scope"] == "gpu"
    assert errors[0].payload["action"] == "gpu_capture"
    failed = [
        event
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("phase") == "failed"
    ]
    assert len(failed) == 1


def test_service_android_gpu_capture_publishes_controller_error_once(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    service, _replay, recorder = _service(
        tmp_path, error=AndroidGpuError("adb settings failed", stage="settings")
    )
    events = _events(service)

    with pytest.raises(AndroidGpuError, match="adb settings failed"):
        service.gpu_capture_android_frame(
            "Android", "Pixel", "com.demo.game",
            options={"layer_apk": str(layer_apk)},
        )

    errors = [event for event in events if event.kind == "error"]
    assert len(errors) == 1
    assert errors[0].payload["action"] == "gpu_capture"
    failed = [
        event
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("phase") == "failed"
    ]
    assert len(failed) == 1
    assert "adb settings failed" in failed[0].payload["error"]
    assert not Path(recorder["output_dir"]).exists()
