"""Unity arm/wait/disarm HTTP endpoints."""
from unittest.mock import patch

from flask import Flask

from perfcattle.view import unity_api as unity_api_module
from perfcattle.view.unity_api import unity_api
from tests.snapshot_fixture import build_snapshot


def make_client():
    app = Flask(__name__)
    app.register_blueprint(unity_api)
    return app.test_client()


def test_frame_debugger_capture_endpoint_passes_timeout():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.unity_capture.frame_debugger_capture",
        return_value={"status": 1, "name": "frame_debugger.raw", "size": 17},
    ) as capture:
        response = client.get(
            "/apm/unity/frame-debugger/capture", query_string={"timeout": "4.5"}
        )

    assert response.json["status"] == 1
    capture.assert_called_once_with(timeout=4.5)


def test_frame_debugger_capture_endpoint_passes_frames():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.unity_capture.frame_debugger_capture",
        return_value={"status": 1, "frames": 3, "captures": []},
    ) as capture:
        response = client.get(
            "/apm/unity/frame-debugger/capture",
            query_string={"timeout": "4.5", "frames": "3"},
        )

    assert response.json["frames"] == 3
    capture.assert_called_once_with(timeout=4.5, frames=3)


def test_frame_debugger_capture_endpoint_rejects_invalid_frames():
    client = make_client()

    response = client.get(
        "/apm/unity/frame-debugger/capture", query_string={"frames": "many"}
    )

    assert response.json["status"] == 0
    assert "integer" in response.json["msg"]


def test_snapshot_summary_endpoint_parses_new_format_snap(tmp_path):
    scene_dir = tmp_path / "apm_scene" / "unity"
    scene_dir.mkdir(parents=True)
    build_snapshot(str(scene_dir / "memory_1.snap"))
    client = make_client()

    with patch.object(unity_api_module.f, "report_dir", str(tmp_path)):
        response = client.get(
            "/apm/unity/snapshot/summary",
            query_string={"scene": "apm_scene", "file": "memory_1.snap", "top_n": "5"},
        )
        missing = client.get(
            "/apm/unity/snapshot/summary",
            query_string={"scene": "apm_scene", "file": "missing.snap"},
        )
        legacy = client.get(
            "/apm/unity/snapshot/summary",
            query_string={"scene": "apm_scene", "file": "memory_1.snapshot"},
        )

    assert response.status_code == 200
    assert response.json["status"] == 1
    assert response.json["format"] == "perfcattle-unity-memory-snapshot"
    assert response.json["native_allocations"]["count"] == 4
    assert response.json["options"]["top_n"] == 5
    assert missing.status_code == 404
    assert legacy.json["status"] == 0


def test_snapshot_endpoint_passes_optional_flags():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.unity_capture.snapshot",
        return_value={"status": 1, "name": "memory.snap", "format": "new"},
    ) as capture:
        response = client.get(
            "/apm/unity/snapshot", query_string={"flags": "12"}
        )

    assert response.json["format"] == "new"
    capture.assert_called_once_with(flags="12")

    with patch(
        "perfcattle.view.unity_api.unity_capture.snapshot",
        return_value={"status": 1, "name": "memory.snap", "format": "new"},
    ) as capture:
        client.get("/apm/unity/snapshot")
    capture.assert_called_once_with()


def test_wait_endpoint_arms_then_waits():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.d.getIdbyDevice", return_value="device-id"
    ), patch(
        "perfcattle.view.unity_api.unity_capture.arm",
        return_value={"status": 1, "available": False, "arming": True},
    ) as arm, patch(
        "perfcattle.view.unity_api.unity_capture.wait_connected",
        return_value={"status": 1, "available": True},
    ) as wait:
        response = client.get(
            "/apm/unity/wait",
            query_string={
                "platform": "Android",
                "device": "Pixel",
                "pkgname": "com.example.game",
                "process": "123:game",
                "deep_profiling": "1",
                "timeout": "3",
            },
        )

    assert response.json["available"] is True
    arm.assert_called_once_with(
        deviceId="device-id",
        pkgName="com.example.game",
        pid="123",
        deep_profiling=True,
        areas=None,
        record=False,
        fresh=False,
    )
    wait.assert_called_once_with(3.0)


def test_arm_endpoint_rejects_ios():
    client = make_client()

    response = client.get("/apm/unity/arm", query_string={"platform": "iOS"})

    assert response.json["available"] is False
    assert "android" in response.json["msg"]


def test_start_endpoint_records_by_default():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.d.getIdbyDevice", return_value="device-id"
    ), patch(
        "perfcattle.view.unity_api.unity_capture.start",
        return_value={"status": 1, "available": True},
    ) as start:
        response = client.get(
            "/apm/unity/start",
            query_string={
                "platform": "Android",
                "device": "Pixel",
                "pkgname": "com.example.game",
            },
        )

    assert response.json["available"] is True
    assert start.call_args.kwargs["record"] is True


def test_arm_endpoint_can_start_recording_mid_run():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.d.getIdbyDevice", return_value="device-id"
    ), patch(
        "perfcattle.view.unity_api.unity_capture.arm",
        return_value={"status": 1, "available": True, "recording": True},
    ) as arm:
        response = client.get(
            "/apm/unity/arm",
            query_string={
                "platform": "Android",
                "device": "Pixel",
                "pkgname": "com.example.game",
                "record": "1",
            },
        )

    assert response.json["recording"] is True
    assert arm.call_args.kwargs["record"] is True


def test_arm_endpoint_requires_device_and_app():
    client = make_client()

    response = client.get(
        "/apm/unity/arm",
        query_string={"platform": "Android", "device": "", "pkgname": ""},
    )

    assert response.json["available"] is False
    assert "device and app" in response.json["msg"]


def test_arm_endpoint_keeps_serial_when_device_disconnected():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.d.getIdbyDevice",
        side_effect=Exception("no device found"),
    ), patch(
        "perfcattle.view.unity_api.unity_capture.arm",
        return_value={"status": 1, "available": False, "arming": True},
    ) as arm:
        response = client.get(
            "/apm/unity/arm",
            query_string={
                "platform": "Android",
                "device": "R5CX21L23NE(Pixel 8)",
                "pkgname": "com.example.game",
            },
        )

    assert response.json["arming"] is True
    assert arm.call_args.kwargs["deviceId"] == "R5CX21L23NE"


def test_disarm_endpoint_forwards_stop_and_discard():
    client = make_client()

    with patch(
        "perfcattle.view.unity_api.unity_capture.disarm",
        return_value={"status": 1, "available": False},
    ) as disarm:
        response = client.get(
            "/apm/unity/disarm", query_string={"stop": "1", "discard": "1"}
        )

    assert response.json["status"] == 1
    disarm.assert_called_once_with(stop=True, discard=True, idle_only=False)
