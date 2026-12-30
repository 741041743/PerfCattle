"""FrameDebugger capture artifacts: raw payloads and AI-readable JSON."""
import json

import pytest


def test_protocol_backend_frame_debugger_writes_raw_and_json(tmp_path):
    from perfcattle.unity.backends import ProtocolBackend

    class FakeSession(object):
        def capture_frame_debugger(self, path, timeout=10):
            with open(path, "wb") as fp:
                fp.write(b"raw-frames")
            return {
                "path": path,
                "size": 10,
                "messages": 3,
                "protocol_version": 21,
                "frame_hash": 123,
                "draw_call_limit": 2,
                "total_draw_calls": 2,
                "event_count": 2,
                "events": [
                    {
                        "index": 0,
                        "name": "Draw Mesh",
                        "type": 14,
                        "detail": {"frame_event_index": 0, "real_shader_name": "A"},
                    },
                    {
                        "index": 1,
                        "name": "Draw Dynamic",
                        "type": 15,
                        "detail": {"frame_event_index": 1, "real_shader_name": "B"},
                    },
                ],
            }

    backend = ProtocolBackend("device", "com.example.game", "123", str(tmp_path))
    backend.session = FakeSession()
    backend.unity_version = "2022.3"
    backend.product_name = "Game"

    result = backend.frame_debugger("frame_debugger_test")

    raw_path = tmp_path / "frame_debugger_test.frame-debugger.raw"
    json_path = tmp_path / "frame_debugger_test.frame-debugger.json"
    assert raw_path.is_file()
    assert json_path.is_file()
    assert result["name"] == raw_path.name
    assert result["json_name"] == json_path.name
    assert result["event_count"] == 2
    assert result["messages"] == 3
    assert {entry["name"] for entry in backend.files} == {
        raw_path.name,
        json_path.name,
    }
    document = json.loads(json_path.read_text(encoding="utf-8"))
    assert document["format"] == "perfcattle-frame-debugger"
    assert document["protocol_version"] == 21
    assert document["unity_version"] == "2022.3"
    assert document["frame_hash"] == 123
    assert document["event_count"] == 2
    assert document["events"][1]["detail"]["real_shader_name"] == "B"


def test_protocol_backend_frame_debugger_persists_incomplete_details_warning(tmp_path):
    from perfcattle.unity.backends import ProtocolBackend

    class FakeSession(object):
        def capture_frame_debugger(self, path, timeout=10):
            with open(path, "wb") as fp:
                fp.write(b"raw-frames")
            return {
                "path": path,
                "size": 10,
                "messages": 1,
                "protocol_version": 21,
                "frame_hash": 456,
                "draw_call_limit": 1,
                "total_draw_calls": 1,
                "event_count": 1,
                "detail_count": 0,
                "details_complete": False,
                "warning": "FrameDebugger details incomplete (0/1)",
                "events": [
                    {
                        "index": 0,
                        "name": "Draw Mesh",
                        "type": 14,
                        "detail": None,
                    },
                ],
            }

    backend = ProtocolBackend("device", "com.example.game", "123", str(tmp_path))
    backend.session = FakeSession()
    backend.unity_version = "2022.3"
    backend.product_name = "Game"

    result = backend.frame_debugger("frame_debugger_warn")

    assert result["details_complete"] is False
    assert result["detail_count"] == 0
    assert result["warning"] == "FrameDebugger details incomplete (0/1)"
    assert result["frame_hash"] == 456
    assert result["missing_detail_indices"] == [0]
    document = json.loads(
        (tmp_path / "frame_debugger_warn.frame-debugger.json").read_text(
            encoding="utf-8"
        )
    )
    assert document["details_complete"] is False
    assert document["detail_count"] == 0
    assert document["warning"] == "FrameDebugger details incomplete (0/1)"
    assert document["events"][0]["detail"] is None


def test_manager_frame_debugger_registers_raw_and_json_in_report():
    from perfcattle.unity.manager import UnityCapture

    class FakeBackend(object):
        mode = "protocol"

        def __init__(self):
            self.files = []

        def status(self):
            return {}

        def frame_debugger(self, name, timeout=10):
            return {
                "file": name + ".frame-debugger.raw",
                "name": name + ".frame-debugger.raw",
                "size": 100,
                "json_file": name + ".frame-debugger.json",
                "json_name": name + ".frame-debugger.json",
                "json_size": 200,
                "messages": 3,
                "event_count": 5,
            }

    capture = UnityCapture()
    capture._adopt(FakeBackend(), {"unity_version": "2022.3"})

    result = capture.frame_debugger_capture(timeout=4.5)

    assert result["status"] == 1
    assert result["event_count"] == 5
    assert result["messages"] == 3
    assert result["json_name"].endswith(".frame-debugger.json")
    names = {entry["name"] for entry in capture.files}
    assert result["name"] in names
    assert result["json_name"] in names


def test_manager_frame_debugger_rejects_helper_backend():
    from perfcattle.unity.manager import UnityCapture

    class HelperBackend(object):
        mode = "helper"

        def status(self):
            return {}

    capture = UnityCapture()
    capture._adopt(HelperBackend(), {"unity_version": "2022.3"})

    result = capture.frame_debugger_capture()

    assert result["status"] == 0
    assert "protocol backend" in result["msg"]

def test_manager_frame_debugger_captures_multiple_frames():
    from perfcattle.unity.manager import UnityCapture

    class FakeBackend(object):
        mode = "protocol"

        def __init__(self):
            self.files = []
            self.frames = []

        def status(self):
            return {}

        def frame_debugger(self, name, timeout=10):
            self.frames.append((name, timeout))
            return {
                "file": name + ".frame-debugger.raw",
                "name": name + ".frame-debugger.raw",
                "size": 100,
                "json_file": name + ".frame-debugger.json",
                "json_name": name + ".frame-debugger.json",
                "json_size": 200,
                "messages": 2,
                "event_count": 4,
            }

    capture = UnityCapture()
    backend = FakeBackend()
    capture._adopt(backend, {"unity_version": "2022.3"})

    result = capture.frame_debugger_capture(timeout=3.0, frames=3)

    assert result["status"] == 1
    assert result["frames"] == 3
    assert len(result["captures"]) == 3
    assert result["event_count"] == 12
    assert result["messages"] == 6
    assert len(backend.frames) == 3
    assert len({name for name, _ in backend.frames}) == 3
    assert all(timeout == 3.0 for _, timeout in backend.frames)
    names = {entry["name"] for entry in capture.files}
    assert len(names) == 6


def test_manager_frame_debugger_rejects_invalid_frame_count():
    from perfcattle.unity.manager import UnityCapture

    class FakeBackend(object):
        mode = "protocol"

        def status(self):
            return {}

    capture = UnityCapture()
    capture._adopt(FakeBackend(), {"unity_version": "2022.3"})

    for frames in (0, -1, 11, "x"):
        result = capture.frame_debugger_capture(frames=frames)
        assert result["status"] == 0


def test_manager_frame_debugger_pauses_steps_and_resumes():
    from perfcattle.unity.manager import UnityCapture

    class PauseBackend(object):
        mode = "protocol"

        def __init__(self):
            self.files = []
            self.calls = []

        def status(self):
            return {}

        def pause(self, timeout=8):
            self.calls.append("pause")
            return True

        def resume(self, timeout=8):
            self.calls.append("resume")
            return True

        def step(self, frames=1, timeout=8):
            self.calls.append(("step", frames))
            return True

        def frame_debugger(self, name, timeout=10):
            self.calls.append("capture")
            return {
                "file": name + ".raw",
                "name": name + ".raw",
                "size": 10,
                "json_file": name + ".json",
                "json_name": name + ".json",
                "json_size": 20,
                "messages": 1,
                "event_count": 2,
            }

    capture = UnityCapture()
    backend = PauseBackend()
    capture._adopt(backend, {"unity_version": "2022.3"})

    result = capture.frame_debugger_capture(timeout=2.0, frames=3)

    assert result["status"] == 1
    assert result["paused"] is True
    assert backend.calls == [
        "pause",
        "capture",
        ("step", 1),
        "capture",
        ("step", 1),
        "capture",
        "resume",
    ]


def test_manager_frame_debugger_resumes_after_capture_error():
    from perfcattle.unity.manager import UnityCapture

    class FailBackend(object):
        mode = "protocol"

        def __init__(self):
            self.files = []
            self.calls = []
            self.count = 0

        def status(self):
            return {}

        def pause(self, timeout=8):
            self.calls.append("pause")
            return True

        def resume(self, timeout=8):
            self.calls.append("resume")
            return True

        def step(self, frames=1, timeout=8):
            self.calls.append("step")

        def frame_debugger(self, name, timeout=10):
            self.count += 1
            if self.count > 1:
                raise RuntimeError("boom")
            return {
                "file": name + ".raw",
                "name": name + ".raw",
                "size": 10,
                "messages": 1,
                "event_count": 1,
            }

    capture = UnityCapture()
    backend = FailBackend()
    capture._adopt(backend, {"unity_version": "2022.3"})

    result = capture.frame_debugger_capture(frames=2)

    assert result["status"] == 0
    assert result["frames"] == 1
    assert backend.calls == ["pause", "step", "resume"]


def test_protocol_backend_pause_uses_helper_channel():
    from perfcattle.unity.backends import ProtocolBackend

    backend = ProtocolBackend("device", "com.example.game", "1", "/unused")
    commands = []

    def fake_command(command, timeout=8):
        commands.append(command)
        return "ok " + command.split()[0]

    backend._helper_command = fake_command

    assert backend.pause() is True
    assert backend.step(2) is True
    assert backend.resume() is True
    assert commands == ["pause", "step 2", "resume"]

    backend._helper_command = lambda command, timeout=8: "err unknown_command"
    with pytest.raises(RuntimeError, match="unknown_command"):
        backend.pause()


def test_helper_backend_pause_commands():
    from perfcattle.unity.backends import HelperBackend

    backend = HelperBackend(
        "device", "com.example.game", "1",
        "/sdcard/Android/data/com.example.game/files/perfcattle",
        "/tmp",
    )
    commands = []
    backend._ensure_channel = lambda: None
    backend._command = lambda command, timeout=8: (
        commands.append(command) or "ok " + command.split()[0]
    )

    assert backend.pause() is True
    assert backend.step(3) is True
    assert backend.resume() is True
    assert commands == ["pause", "step 3", "resume"]


def test_protocol_backend_frame_debugger_writes_preview_assets(tmp_path):
    from perfcattle.unity.backends import ProtocolBackend
    from perfcattle.unity.frame_assets import encode_png, make_thumbnail_png

    rgba = bytes([10, 20, 30, 255] * 16)  # 4x4
    thumb, tw, th = make_thumbnail_png(rgba, 4, 4, max_width=2)

    class FakeSession(object):
        def capture_frame_debugger(self, path, timeout=10):
            with open(path, "wb") as fp:
                fp.write(b"raw-frames")
            return {
                "path": path,
                "size": 10,
                "messages": 2,
                "protocol_version": 21,
                "frame_hash": 7,
                "draw_call_limit": 1,
                "total_draw_calls": 1,
                "event_count": 1,
                "events": [{
                    "index": 0, "name": "Draw", "type": 14,
                    "detail": {"frame_event_index": 0, "real_shader_name": "S"},
                }],
                "preview": {
                    "event_index": 0, "width": 4, "height": 4, "rgba": rgba,
                },
                "event_previews": [{
                    "index": 0, "width": tw, "height": th, "png": thumb,
                }],
            }

    backend = ProtocolBackend("device", "com.example.game", "123", str(tmp_path))
    backend.session = FakeSession()
    result = backend.frame_debugger("frame_preview")

    screenshot = tmp_path / "frame_preview.screenshot.png"
    event_thumb = tmp_path / "frame_preview.event_0000.png"
    assert screenshot.is_file()
    assert event_thumb.is_file()
    assert screenshot.read_bytes() == encode_png(rgba, 4, 4)
    assert event_thumb.read_bytes() == thumb
    names = {entry["name"] for entry in backend.files}
    assert {"frame_preview.screenshot.png", "frame_preview.event_0000.png"} <= names
    assert {asset["name"] for asset in result["assets"]} == {
        "frame_preview.screenshot.png", "frame_preview.event_0000.png",
    }
    document = json.loads(
        (tmp_path / "frame_preview.frame-debugger.json").read_text(encoding="utf-8")
    )
    assert document["preview"]["file"] == "frame_preview.screenshot.png"
    assert document["preview"]["width"] == 4
    assert document["preview"]["event_index"] == 0
    assert document["events"][0]["preview"]["file"] == "frame_preview.event_0000.png"
    assert document["event_previews"][0]["index"] == 0
    assert document["analysis"]["stats"]["event_count"] == 1


def test_manager_frame_debugger_registers_preview_assets():
    from perfcattle.unity.manager import UnityCapture

    class FakeBackend(object):
        mode = "protocol"

        def __init__(self):
            self.files = []

        def status(self):
            return {}

        def frame_debugger(self, name, timeout=10):
            return {
                "file": name + ".frame-debugger.raw",
                "name": name + ".frame-debugger.raw",
                "size": 100,
                "json_file": name + ".frame-debugger.json",
                "json_name": name + ".frame-debugger.json",
                "json_size": 200,
                "messages": 2,
                "event_count": 2,
                "assets": [
                    {"name": name + ".screenshot.png", "size": 50},
                    {"name": name + ".event_0001.png", "size": 20},
                ],
                "preview": {
                    "file": name + ".screenshot.png",
                    "width": 4, "height": 4, "event_index": 1,
                },
            }

    capture = UnityCapture()
    capture._adopt(FakeBackend(), {"unity_version": "2022.3"})
    result = capture.frame_debugger_capture(timeout=4.5)

    assert result["status"] == 1
    assert result["preview"]["file"].endswith(".screenshot.png")
    names = {entry["name"] for entry in capture.files}
    assert result["name"] in names
    assert result["json_name"] in names
    assert any(name.endswith(".screenshot.png") for name in names)
    assert any(name.endswith(".event_0001.png") for name in names)
    assert len(result["assets"]) == 2


def test_manager_frame_debugger_external_pause_control_and_prefix():
    from perfcattle.unity.manager import UnityCapture

    class Backend(object):
        mode = "protocol"

        def __init__(self):
            self.files = []
            self.calls = []
            self._helper_missing = False

        def status(self):
            return {}

        def pause(self, timeout=8):
            self.calls.append("pause")
            return True

        def resume(self, timeout=8):
            self.calls.append("resume")
            return True

        def step(self, frames=1, timeout=8):
            self.calls.append(("step", frames))
            return True

        def frame_debugger(self, name, timeout=10):
            self.calls.append(("capture", name))
            return {
                "file": name + ".frame-debugger.raw",
                "name": name + ".frame-debugger.raw",
                "size": 10,
                "json_file": name + ".frame-debugger.json",
                "json_name": name + ".frame-debugger.json",
                "json_size": 20,
                "messages": 1,
                "event_count": 2,
                "detail_count": 2,
                "details_complete": True,
            }

    capture = UnityCapture()
    backend = Backend()
    capture._adopt(backend, {"unity_version": "2022.3"})

    result = capture.frame_debugger_capture(
        timeout=2.0, frames=1, manage_pause=False, prefix="unified_frame_token1"
    )

    assert result["status"] == 1
    assert result["json_name"] == "unified_frame_token1.frame-debugger.json"
    assert backend.calls == [("capture", "unified_frame_token1")]
    assert result["details_complete"] is True


def test_manager_strict_helper_status_requires_protocol_and_helper_channel():
    from perfcattle.unity.manager import UnityCapture

    class Backend(object):
        mode = "protocol"

        def __init__(self, helper_ok=True):
            self.files = []
            self._helper_ok = helper_ok
            self._helper_missing = False

        def status(self):
            return {}

        def pause(self, timeout=8):
            return True

        def resume(self, timeout=8):
            return True

        def step(self, frames=1, timeout=8):
            return True

        def _helper_open_channel(self):
            return self._helper_ok

    capture = UnityCapture()
    assert capture.strict_helper_status()["available"] is False

    backend = Backend(helper_ok=True)
    capture._adopt(backend, {"unity_version": "2022.3"})
    assert capture.strict_helper_status()["available"] is True

    backend._helper_ok = False
    status = capture.strict_helper_status()
    assert status["available"] is False
    assert "helper" in status["reason"].lower()

    helper_capture = UnityCapture()
    helper_backend = Backend()
    helper_backend.mode = "helper"
    helper_capture._adopt(helper_backend, {"unity_version": "2022.3"})
    status = helper_capture.strict_helper_status()
    assert status["available"] is False
    assert "protocol" in status["reason"].lower()
