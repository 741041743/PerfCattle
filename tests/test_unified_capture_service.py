# -*- coding: utf-8 -*-
"""Application-service tests for strict Android unified frame capture."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from perfcattle.application.service import PerfCattleService
from perfcattle.core.platform import Platform
from perfcattle.gpu.android_controller import AndroidGpuCapture, AndroidGpuError
from perfcattle.gpu.schema import summarize_capture
from perfcattle.report.manager import ReportStore
from perfcattle.unity.unified_capture import UnifiedCaptureError
from tests.gpu_capture_helpers import write_capture_files


class _Devices:
    adb = "adb-test"

    def __init__(self):
        self.activity = "com.demo.game/.MainActivity"
        self.launch_calls = []

    def getIdbyDevice(self, device, platform):
        return "serial-1"

    def resolveLauncherActivity(self, device_id, package):
        return self.activity.format(package=package)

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
        return {"supported": False, "unsupported": ["gpu_command_replay"], "warnings": []}

    def shutdown(self):
        return None


def _gpu_document(api="vulkan", events=None):
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": api,
        "adapter": {"vendor_id": 20803, "device_id": 1124406273, "description": "Adreno"},
        "frame": {"index": 7, "begin_ns": 1000, "end_ns": 40000},
        "resources": [{"id": 1, "kind": "swapchain", "name": "swapchain", "width": 1920, "height": 1080}],
        "events": [
            {"index": 0, "kind": "draw", "name": "Draw", "timestamp_ns": 2000, "details": {"vertex_count": 3}},
            {"index": 1, "kind": "present", "name": "Present", "timestamp_ns": 40000, "details": {}},
        ],
        "warnings": [],
        "complete": True,
    }
    if events is not None:
        doc["events"] = events
    return doc


class _FakeAndroidController:
    def __init__(self, recorder, *, gpu_error=None, gpu_events=None):
        self.recorder = recorder
        self.gpu_error = gpu_error
        self.gpu_events = gpu_events
        self.calls = []
        self.trigger_calls = []
        self.cancel_calls = []
        self.cleanup_calls = []
        self.trigger_event = threading.Event()

    def detect_api(self, serial=None, package=None):
        return self.recorder.get("detect_result", "")

    def trigger(self, serial=None):
        self.trigger_calls.append(serial)
        self.trigger_event.set()
        return {"ok": True, "action": "trigger", "serial": serial or ""}

    def cancel(self, serial=None):
        self.cancel_calls.append(serial)
        return {"ok": True}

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
        defer_cleanup=False,
    ):
        self.calls.append(
            {
                "serial": serial,
                "package": package,
                "frames": frames,
                "timeout": timeout,
                "post_trigger_timeout": post_trigger_timeout,
                "api": api,
                "wait_trigger": wait_trigger,
                "trigger_delay_ms": trigger_delay_ms,
                "defer_cleanup": defer_cleanup,
            }
        )
        if on_stage is not None:
            on_stage("launched")
        if wait_trigger and trigger_delay_ms < 0:
            while not self.trigger_event.wait(0.01):
                if cancel_event is not None and cancel_event.is_set():
                    self.cleanup(serial, package, force_stop=True)
                    raise AndroidGpuError(
                        "Android GPU capture cancelled",
                        stage="cancel",
                        cleanup={"ok": True, "force_stopped": True, "errors": []},
                    )
                if trigger_event is not None and trigger_event.is_set():
                    break
        if cancel_event is not None and cancel_event.is_set():
            self.cleanup(serial, package, force_stop=True)
            raise AndroidGpuError(
                "Android GPU capture cancelled",
                stage="cancel",
                cleanup={"ok": True, "force_stopped": True, "errors": []},
            )
        if self.gpu_error is not None:
            self.cleanup(serial, package, force_stop=True)
            self.gpu_error.cleanup = {
                "ok": True,
                "force_stopped": True,
                "errors": [],
            }
            raise self.gpu_error
        doc = _gpu_document(api=api or "vulkan", events=self.gpu_events)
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
            cleanup={"ok": True, "deferred": True, "force_stopped": False, "errors": []},
            snapshot={"settings": {}, "properties": {}},
            wait_trigger=True,
            triggered=True,
        )

    def cleanup(
        self,
        serial,
        package,
        snapshot=None,
        *,
        remote_dir=None,
        api=None,
        force_stop=True,
    ):
        self.cleanup_calls.append(
            {"serial": serial, "package": package, "api": api, "force_stop": force_stop}
        )
        return {
            "ok": True,
            "errors": [],
            "force_stopped": bool(force_stop),
            "snapshot": snapshot,
            "verified": {"settings": {}, "props": {}},
        }


def _frame_document():
    return {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "frame_hash": 424242,
        "event_count": 1,
        "detail_count": 1,
        "details_complete": True,
        "events": [
            {
                "index": 0,
                "name": "Draw Mesh",
                "type_name": "Draw",
                "detail": {"type": "draw"},
            }
        ],
    }


class _FakeUnityManager:
    def __init__(self, *, helper=True, frame_document=None, capture_error=None):
        self.helper = helper
        self.frame_document = frame_document or _frame_document()
        self.capture_error = capture_error
        self.calls = []

    def strict_helper_status(self):
        return {
            "available": bool(self.helper),
            "reason": "" if self.helper else "helper control channel is not available",
        }

    def strict_pause(self, timeout=8):
        self.calls.append("pause")
        return True

    def strict_step(self, frames=1, timeout=8):
        self.calls.append(("step", frames))
        return True

    def strict_resume(self, timeout=8):
        self.calls.append("resume")
        return True

    def frame_debugger_capture(self, timeout=10, frames=1, manage_pause=True, prefix=None):
        self.calls.append(
            {
                "capture": prefix,
                "frames": frames,
                "manage_pause": manage_pause,
            }
        )
        if self.capture_error is not None:
            raise self.capture_error
        staging = Path(self.staging_dir)
        staging.mkdir(parents=True, exist_ok=True)
        name = prefix or "frame_debugger_test"
        raw = staging / (name + ".frame-debugger.raw")
        raw.write_bytes(b"raw-frame")
        json_path = staging / (name + ".frame-debugger.json")
        json_path.write_text(json.dumps(self.frame_document), encoding="utf-8")
        return {
            "status": 1,
            "file": str(raw),
            "name": raw.name,
            "size": raw.stat().st_size,
            "json_file": str(json_path),
            "json_name": json_path.name,
            "json_size": json_path.stat().st_size,
            "messages": 1,
            "event_count": 1,
            "detail_count": 1,
            "details_complete": True,
            "assets": [],
        }


def _service(tmp_path, *, unity=None, gpu_error=None, gpu_events=None):
    recorder = {}

    def factory(**kwargs):
        controller = _FakeAndroidController(
            recorder, gpu_error=gpu_error, gpu_events=gpu_events
        )
        recorder["controller"] = controller
        return controller

    unity = unity if unity is not None else _FakeUnityManager()
    if isinstance(unity, _FakeUnityManager):
        unity.staging_dir = str(tmp_path / "unity_staging")
    replay = _FakeReplayController()
    devices = _Devices()
    service = PerfCattleService(
        devices=devices,
        store=_store(tmp_path),
        unity=unity,
        selection_cache=object(),
        gpu_controller=replay,
        android_gpu_controller_factory=factory,
    )
    return service, devices, unity, replay, recorder


def _events(service):
    events = []
    service.subscribe(lambda event: events.append(event))
    return events


def _layer_apk(tmp_path):
    layer_apk = tmp_path / "perfcattle-gpulayer.apk"
    layer_apk.write_bytes(b"apk")
    return layer_apk


def _run_unified(service, tmp_path, *, options=None, timeout=5.0, cancel_event=None):
    result_box = {}
    opts = {"layer_apk": str(_layer_apk(tmp_path))}
    opts.update(options or {})

    def run():
        try:
            result_box["result"] = service.unified_android_frame_capture(
                "Android",
                "Pixel",
                "com.demo.game",
                api="vulkan",
                timeout=timeout,
                options=opts,
                cancel_event=cancel_event,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            result_box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result_box


def _wait_phase(events, phase, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if any(
            event.kind == "capture_progress"
            and event.payload.get("scope") == "unified"
            and event.payload.get("phase") == phase
            for event in events
        ):
            return True
        time.sleep(0.01)
    return False


def test_service_unified_capture_arms_triggers_archives_and_relaunches(tmp_path):
    service, devices, unity, replay, recorder = _service(tmp_path)
    events = _events(service)

    thread, result_box = _run_unified(service, tmp_path)
    try:
        assert _wait_phase(events, "armed"), "service never published armed"
        assert "result" not in result_box
        assert "error" not in result_box
        assert service.unified_trigger_android_capture()["ok"] is True
        thread.join(5.0)
    finally:
        if thread.is_alive():
            service._android_unified_session = None
            thread.join(1.0)

    assert "error" not in result_box, result_box.get("error")
    result = result_box["result"]
    assert result["status"] == 1
    assert result["format"] == "perfcattle-unified-frame"
    assert result["name"].startswith("unified_frame_")
    assert result["sync"]["status"] == "exact"
    assert result["sync"]["unity"]["frame_hash"] == 424242
    assert result["sync"]["gpu"]["frame_index"] == 7

    scene = result["scene"]
    scene_dir = Path(service._report_dir()) / scene
    index_path = scene_dir / "unified" / result["name"]
    assert index_path.is_file()
    index = json.loads(index_path.read_text(encoding="utf-8"))
    assert index["unity"]["raw"] == "unity/unified_frame_{}.frame-debugger.raw".format(
        result["capture_token"]
    )
    assert (scene_dir / index["unity"]["raw"]).is_file()
    assert (scene_dir / index["unity"]["json"]).is_file()
    assert (scene_dir / index["gpu"]["capture_json"]).is_file()
    assert (scene_dir / index["gpu"]["capture_binary"]).is_file()

    assert unity.calls == [
        "pause",
        ("step", 1),
        {
            "capture": "unified_frame_{}".format(result["capture_token"]),
            "frames": 1,
            "manage_pause": False,
        },
        "resume",
    ]
    controller = recorder["controller"]
    assert controller.calls[0]["frames"] == 1
    assert controller.calls[0]["wait_trigger"] is True
    assert controller.calls[0]["trigger_delay_ms"] == -1
    assert controller.calls[0]["defer_cleanup"] is True
    # The overall controller deadline must leave time for the user to enter
    # the scene and click the trigger; the post-trigger timeout stays short.
    assert controller.calls[0]["timeout"] >= 300.0
    assert controller.calls[0]["post_trigger_timeout"] == 10.0
    assert controller.trigger_calls == ["serial-1"]
    assert controller.cleanup_calls and controller.cleanup_calls[0]["force_stop"] is True
    assert devices.launch_calls == [("serial-1", "com.demo.game", Platform.Android)]

    phases = [
        event.payload.get("phase")
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "unified"
    ]
    assert phases[0] == "started"
    assert "armed" in phases
    assert "triggering" in phases
    assert "unity_paused" in phases
    assert "frame_step_confirmed" in phases
    assert "gpu_captured" in phases
    assert "frame_debugger_captured" in phases
    assert "archived" in phases
    assert "relaunched" in phases
    assert service._android_unified_session is None

    # Report integration: load_report lists the unified capture and it loads.
    report = service.load_report(scene)
    unified_entries = [item for item in report.captures if item.get("kind") == "unified"]
    assert [item["name"] for item in unified_entries] == [result["name"]]
    loaded = service.load_unified_capture(scene, result["name"])
    assert loaded["kind"] == "unified"
    assert loaded["data"]["capture_token"] == result["capture_token"]
    listed = service.list_unified_captures()
    assert len(listed) == 1
    assert listed[0]["scene"] == scene


def test_service_unified_capture_falls_back_to_normal_without_helper(tmp_path):
    unity = _FakeUnityManager(helper=False)
    service, devices, unity, replay, recorder = _service(tmp_path, unity=unity)
    events = _events(service)

    thread, result_box = _run_unified(service, tmp_path)
    try:
        assert _wait_phase(events, "armed")
        service.unified_trigger_android_capture()
        thread.join(5.0)
    finally:
        if thread.is_alive():
            service._android_unified_session = None
            thread.join(1.0)

    assert "error" not in result_box, result_box.get("error")
    result = result_box["result"]
    assert result["status"] == 1
    assert result["sync"]["mode"] == "normal_trigger_window"
    assert result["sync"]["status"] == "unverified"
    assert result["sync"]["helper"]["available"] is False
    assert result["sync"]["reason"]
    assert result["mode"] == "normal_trigger_window"

    # Normal mode captures FrameDebugger with its own pause handling.
    assert unity.calls == [
        {
            "capture": "unified_frame_{}".format(result["capture_token"]),
            "frames": 1,
            "manage_pause": True,
        }
    ]
    assert recorder["controller"].trigger_calls == ["serial-1"]
    assert recorder["controller"].cleanup_calls
    assert devices.launch_calls

    report_dir = Path(service._report_dir())
    assert not (report_dir / "unified_failures").exists()
    scene_dir = report_dir / result["scene"]
    index = json.loads(
        (scene_dir / "unified" / result["name"]).read_text(encoding="utf-8")
    )
    assert index["sync"]["mode"] == "normal_trigger_window"
    assert index["sync"]["status"] == "unverified"
    assert index["sync"]["reason"]
    assert service.list_unified_captures()[0]["sync_status"] == "unverified"
    loaded = service.load_unified_capture(result["scene"], result["name"])
    assert loaded["data"]["sync"]["status"] == "unverified"

    phases = [
        event.payload.get("phase")
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "unified"
    ]
    assert "fallback_normal" in phases
    assert "archived" in phases
    assert "failed" not in phases


def test_service_unified_capture_falls_back_when_helper_pause_fails(tmp_path):
    class PauseBrokenUnity(_FakeUnityManager):
        def strict_pause(self, timeout=8):
            self.calls.append("pause")
            raise TimeoutError()

    unity = PauseBrokenUnity(helper=True)
    service, devices, unity, replay, recorder = _service(tmp_path, unity=unity)
    events = _events(service)

    thread, result_box = _run_unified(service, tmp_path)
    try:
        assert _wait_phase(events, "armed")
        service.unified_trigger_android_capture()
        thread.join(5.0)
    finally:
        if thread.is_alive():
            service._android_unified_session = None
            thread.join(1.0)

    assert "error" not in result_box, result_box.get("error")
    result = result_box["result"]
    assert result["sync"]["mode"] == "normal_trigger_window"
    assert result["sync"]["status"] == "unverified"
    assert "pause" in unity.calls
    assert any(
        isinstance(call, dict) and call.get("manage_pause") is True
        for call in unity.calls
    )
    phases = [
        event.payload.get("phase")
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "unified"
    ]
    assert "fallback_normal" in phases


def test_service_unified_capture_strict_failure_still_skips_index(tmp_path):
    unity = _FakeUnityManager(helper=True, capture_error=RuntimeError("protocol dropped"))
    service, devices, unity, replay, recorder = _service(tmp_path, unity=unity)
    events = _events(service)

    thread, result_box = _run_unified(service, tmp_path)
    try:
        assert _wait_phase(events, "armed")
        service.unified_trigger_android_capture()
        thread.join(5.0)
    finally:
        if thread.is_alive():
            service._android_unified_session = None
            thread.join(1.0)

    error = result_box.get("error")
    assert isinstance(error, UnifiedCaptureError)
    assert error.code == "strict_capture_failed"
    report_dir = Path(service._report_dir())
    failures = list((report_dir / "unified_failures").glob("*/failure.json"))
    assert len(failures) == 1
    failure = json.loads(failures[0].read_text(encoding="utf-8"))
    assert failure["code"] == "strict_capture_failed"
    assert failure["message"]
    assert "resume" in unity.calls
    assert service.list_unified_captures() == []


def test_service_unified_capture_rejects_multi_frame_gpu_result(tmp_path):
    two_frames = [
        {"index": 0, "kind": "draw", "name": "Draw", "timestamp_ns": 2000, "details": {}},
        {"index": 1, "kind": "present", "name": "Present", "timestamp_ns": 3000, "details": {}},
        {"index": 2, "kind": "present", "name": "Present", "timestamp_ns": 4000, "details": {}},
    ]
    service, devices, unity, replay, recorder = _service(tmp_path, gpu_events=two_frames)
    events = _events(service)

    thread, result_box = _run_unified(service, tmp_path)
    try:
        assert _wait_phase(events, "armed")
        service.unified_trigger_android_capture()
        thread.join(5.0)
    finally:
        if thread.is_alive():
            service._android_unified_session = None
            thread.join(1.0)

    error = result_box.get("error")
    assert isinstance(error, UnifiedCaptureError)
    assert error.code == "gpu_frame_not_single"
    assert "resume" in unity.calls
    assert service.list_unified_captures() == []


def test_service_unified_capture_rejects_non_android_and_missing_session(tmp_path):
    service, _devices, _unity, _replay, _recorder = _service(tmp_path)
    with pytest.raises(ValueError, match="Android"):
        service.unified_android_frame_capture("iOS", "udid", "com.demo.game")
    with pytest.raises(RuntimeError, match="no armed"):
        service.unified_trigger_android_capture()


def test_service_unified_capture_cancel_during_armed(tmp_path):
    service, devices, unity, replay, recorder = _service(tmp_path)
    events = _events(service)
    cancel_event = threading.Event()

    thread, result_box = _run_unified(
        service, tmp_path, cancel_event=cancel_event
    )
    try:
        assert _wait_phase(events, "armed")
        cancel_event.set()
        thread.join(5.0)
    finally:
        if thread.is_alive():
            service._android_unified_session = None
            thread.join(1.0)

    error = result_box.get("error")
    assert isinstance(error, UnifiedCaptureError)
    assert error.code == "capture_cancelled"
    assert service.list_unified_captures() == []
