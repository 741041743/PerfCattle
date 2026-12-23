"""FrameDebugger capture artifacts: raw payloads and AI-readable JSON."""
import json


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
