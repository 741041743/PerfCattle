"""Live FPS endpoint contract: structured sample status/error must reach clients."""
import importlib

from flask import Flask

apm_api_module = importlib.import_module("perfcattle.view.apm_api")


def make_client():
    app = Flask(__name__)
    app.register_blueprint(apm_api_module.apm_api)
    return app.test_client()


def test_fps_route_forwards_metric_sample_status_and_error(monkeypatch):
    monkeypatch.setattr(
        apm_api_module.d, "getIdbyDevice", lambda device, platform: "abc123"
    )
    monkeypatch.setattr(
        apm_api_module,
        "sample_fps",
        lambda *args, **kwargs: {
            "fps": None,
            "jank": None,
            "status": "invalid",
            "error": "surface view unavailable",
        },
    )

    response = make_client().get(
        "/apm/fps",
        query_string={
            "platform": "Android",
            "device": "demo",
            "pkgname": "com.example.app",
            "model": "normal",
            "surv": "true",
        },
    )

    payload = response.json
    assert payload["status"] == 1
    assert payload["fps"] is None
    assert payload["jank"] is None
    assert payload["metric_status"] == "invalid"
    assert payload["msg"] == "surface view unavailable"


def test_fps_route_keeps_legacy_tuple_payload(monkeypatch):
    monkeypatch.setattr(
        apm_api_module.d, "getIdbyDevice", lambda device, platform: "abc123"
    )
    monkeypatch.setattr(
        apm_api_module,
        "sample_fps",
        lambda *args, **kwargs: {"fps": 60.0, "jank": 2},
    )

    response = make_client().get(
        "/apm/fps",
        query_string={
            "platform": "Android",
            "device": "demo",
            "pkgname": "com.example.app",
            "model": "normal",
            "surv": "true",
        },
    )

    assert response.json == {"status": 1, "fps": 60.0, "jank": 2}
