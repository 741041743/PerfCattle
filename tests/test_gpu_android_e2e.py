# -*- encoding: utf-8 -*-
"""Opt-in real-device end-to-end test for the Android Vulkan capture backend.

Runs only when PERFCATTLE_ANDROID_E2E=1, an adb device is connected, and the
Android artifacts have been built with:

    powershell -ExecutionPolicy Bypass -File native/gpu_engine/android/build_android.ps1

Environment overrides:
    PERFCATTLE_ANDROID_SERIAL   device serial (auto-detect single device if unset)
    PERFCATTLE_ANDROID_APK_DIR  directory containing perfcattle-gpulayer.apk and
                                perfcattle-vulkantest.apk
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from perfcattle.gpu.android_controller import (
    ANDROID_CAPTURE_PROPS,
    ANDROID_GPU_DEBUG_SETTINGS,
    AndroidGpuController,
)
from perfcattle.gpu.schema import load_capture_json, summarize_capture, validate_capture

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_APK_DIR = REPO_ROOT / "native" / "build" / "android"
GPU_REPLAY = REPO_ROOT / "native" / "build" / "gpu_replay.exe"


def _android_e2e_enabled() -> bool:
    return os.environ.get("PERFCATTLE_ANDROID_E2E", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


pytestmark = pytest.mark.skipif(
    not _android_e2e_enabled(),
    reason="set PERFCATTLE_ANDROID_E2E=1 to run real-device Android Vulkan capture test",
)


def _apk_dir() -> Path:
    override = os.environ.get("PERFCATTLE_ANDROID_APK_DIR", "").strip()
    return Path(override) if override else DEFAULT_APK_DIR


def _raw_adb(adb: str, serial: str, *args: str) -> str:
    result = subprocess.run(
        [adb, "-s", serial, *args], capture_output=True, timeout=30
    )
    return result.stdout.decode("utf-8", errors="replace").strip()


def test_android_vulkan_capture_end_to_end(tmp_path):
    if shutil.which("adb") is None:
        pytest.skip("adb is not available on PATH")
    apk_dir = _apk_dir()
    layer_apk = apk_dir / "perfcattle-gpulayer.apk"
    app_apk = apk_dir / "perfcattle-vulkantest.apk"
    if not layer_apk.is_file() or not app_apk.is_file():
        pytest.skip(
            f"Android APKs not built (expected {layer_apk} and {app_apk}); run "
            "native/gpu_engine/android/build_android.ps1"
        )

    serial = os.environ.get("PERFCATTLE_ANDROID_SERIAL", "").strip() or None
    controller = AndroidGpuController()
    probe = controller.probe(serial)
    if not probe.get("online") or not probe.get("vulkan_supported"):
        pytest.skip(f"no online Vulkan-capable device: {probe}")
    selected = probe["serial"]
    assert probe["sdk_version"] >= 24
    assert probe["abi"] == "arm64-v8a"

    adb = controller.adb
    # Seed pre-existing GPU debug state to prove cleanup restores it exactly.
    sentinel_settings = {
        "enable_gpu_debug_layers": "0",
        "gpu_debug_app": "com.perfcattle.e2e.sentinel",
        "gpu_debug_layers": "VK_LAYER_perfcattle_e2e_sentinel",
        "gpu_debug_layer_app": "com.perfcattle.e2e.sentinel.layer",
    }
    sentinel_props = {
        "debug.perfcattle.capture_dir": "/data/local/tmp/perfcattle_sentinel",
        "debug.perfcattle.frames": "7",
    }
    for key, value in sentinel_settings.items():
        _raw_adb(adb, selected, "shell", f"settings put global {key} {value}")
    for prop, value in sentinel_props.items():
        _raw_adb(adb, selected, "shell", f"setprop {prop} {value}")

    output_dir = tmp_path / "capture"
    try:
        result = controller.capture(
            selected,
            "com.perfcattle.vulkantest",
            layer_apk,
            output_dir,
            app_apk=app_apk,
            frames=1,
            timeout=20.0,
        )

        assert result.complete is True
        assert result.api == "vulkan"
        assert result.cleanup["ok"] is True, result.cleanup
        assert result.snapshot["settings"] == sentinel_settings
        assert result.snapshot["properties"] == sentinel_props
        assert result.cleanup["snapshot"]["settings"] == sentinel_settings
        assert result.cleanup["snapshot"]["properties"] == sentinel_props
        assert (output_dir / "capture.pccap").is_file()
        assert (output_dir / "capture.json").is_file()
        assert (output_dir / "capture.pccap").read_bytes().startswith(b"PCGPUCAP")

        # Independent raw-adb readback: pre-existing state was restored.
        for key, value in sentinel_settings.items():
            actual = _raw_adb(adb, selected, "shell", f"settings get global {key}")
            assert actual == value, f"{key} was not restored: {actual!r}"
        for prop, value in sentinel_props.items():
            actual = _raw_adb(adb, selected, "shell", f"getprop {prop}")
            assert actual == value, f"{prop} was not restored: {actual!r}"

        document = load_capture_json(output_dir)
        assert validate_capture(document) == []
        summary = summarize_capture(document)
        assert summary["api"] == "vulkan"
        assert summary["complete"] is True
        assert summary["frame_duration_ns"] is not None
        assert summary["frame_duration_ns"] > 0
        assert summary["event_counts"].get("draw", 0) >= 1
        assert summary["event_counts"].get("present", 0) >= 1
        for kind in ("swapchain", "image", "buffer", "pipeline"):
            assert summary["resource_counts"].get(kind, 0) >= 1, summary["resource_counts"]
        assert document["adapter"]["description"]
        assert document["frame"]["end_ns"] > document["frame"]["begin_ns"]

        # gpu_replay export accepts Vulkan captures without restricting to D3D11.
        if GPU_REPLAY.is_file():
            replay_json = tmp_path / "replay.json"
            replay = subprocess.run(
                [str(GPU_REPLAY), "--input", str(output_dir), "--json", str(replay_json)],
                capture_output=True,
                timeout=30,
            )
            assert replay.returncode == 0, replay.stderr.decode("utf-8", errors="replace")
            exported = json.loads(replay_json.read_text(encoding="utf-8"))
            assert exported["api"] == "vulkan"
            assert exported["replay"]["summary"]["api"] == "vulkan"
            assert exported["replay"]["summary"]["event_count"] == summary["event_count"]
    finally:
        # Remove the test sentinels so the device is left clean.
        for key in sentinel_settings:
            _raw_adb(adb, selected, "shell", f"settings delete global {key}")
        for prop in sentinel_props:
            _raw_adb(adb, selected, "shell", f"setprop {prop} ''")

    # Independent cleanup verification through raw adb.
    for key in ANDROID_GPU_DEBUG_SETTINGS:
        value = _raw_adb(adb, selected, "shell", f"settings get global {key}")
        assert value in ("", "null"), f"{key} still set to {value!r}"
    for prop in ANDROID_CAPTURE_PROPS:
        value = _raw_adb(adb, selected, "shell", f"getprop {prop}")
        assert value == "", f"{prop} still set to {value!r}"
    pid = _raw_adb(adb, selected, "shell", "pidof com.perfcattle.vulkantest")
    assert pid == "", f"test app still running (pid {pid})"
