# -*- encoding: utf-8 -*-
"""Opt-in real-device end-to-end tests for the Android Vulkan and GLES backends.

Runs only when PERFCATTLE_ANDROID_E2E=1, an adb device is connected, and the
Android artifacts have been built with:

    powershell -ExecutionPolicy Bypass -File native/gpu_engine/android/build_android.ps1

Environment overrides:
    PERFCATTLE_ANDROID_SERIAL   device serial (auto-detect single device if unset)
    PERFCATTLE_ANDROID_APK_DIR  directory containing perfcattle-gpulayer.apk,
                                perfcattle-vulkantest.apk, perfcattle-gleslayer.apk
                                and perfcattle-gltest.apk
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

from perfcattle.gpu.android_controller import (
    ANDROID_CAPTURE_PROPS,
    ANDROID_GLES_DEBUG_SETTINGS,
    ANDROID_GLES_PROPS,
    ANDROID_GPU_DEBUG_SETTINGS,
    AndroidGpuController,
    AndroidGpuError,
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
    reason="set PERFCATTLE_ANDROID_E2E=1 to run real-device Android capture tests",
)


def _apk_dir() -> Path:
    override = os.environ.get("PERFCATTLE_ANDROID_APK_DIR", "").strip()
    return Path(override) if override else DEFAULT_APK_DIR


def _raw_adb(adb: str, serial: str, *args: str) -> str:
    result = subprocess.run(
        [adb, "-s", serial, *args], capture_output=True, timeout=30
    )
    return result.stdout.decode("utf-8", errors="replace").strip()


def _pixel_at(data: bytes, width: int, x: int, y: int) -> tuple[int, int, int, int]:
    offset = (y * width + x) * 4
    return tuple(data[offset : offset + 4])


def _near_color(pixel, expected, tolerance=4) -> bool:
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(pixel, expected))


def _assert_gles_thumbnail(output_dir: Path, document: dict, *, check_clear=True) -> None:
    thumbnail = document.get("thumbnail")
    assert isinstance(thumbnail, dict), document.get("warnings")
    assert thumbnail["file"] == "thumbnail.rgba"
    assert thumbnail["format"] == "rgba8"
    width = thumbnail["width"]
    height = thumbnail["height"]
    assert width > 0 and height > 0
    assert width <= 480, thumbnail
    thumbnail_path = output_dir / thumbnail["file"]
    assert thumbnail_path.is_file()
    pixels = thumbnail_path.read_bytes()
    assert len(pixels) == width * height * 4

    # The center is covered by the triangle (0.2, 0.8, 0.4, 1.0) on every
    # frame (the uniform color is constant).
    center = _pixel_at(pixels, width, width // 2, height // 2)
    triangle = (51, 204, 102, 255)
    if check_clear:
        # First rendered frame: glClearColor(0.1, 0.2, 0.3, 1.0). The top-left
        # corner is outside the triangle and must match the clear color
        # (tolerance accounts for UNORM rounding and driver conversion).
        clear = (26, 51, 77, 255)
        corner = _pixel_at(pixels, width, 0, 0)
        assert _near_color(corner, clear, 4), f"corner={corner}"
        assert _near_color(center, triangle, 10) or _near_color(
            center, clear, 10
        ), f"center={center}"
    else:
        assert _near_color(center, triangle, 10) or _near_color(
            center, (26, 51, 77, 255), 40
        ), f"center={center}"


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
        "debug.perfcattle.wait_trigger": "0",
        "debug.perfcattle.trigger": "0",
        "debug.perfcattle.cancel": "0",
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
        assert result.snapshot_file
        snapshot_saved = json.loads(
            Path(result.snapshot_file).read_text(encoding="utf-8")
        )
        assert snapshot_saved["settings"] == sentinel_settings
        assert snapshot_saved["properties"] == sentinel_props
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

def _assert_device_clean(adb: str, serial: str) -> None:
    for key in tuple(ANDROID_GPU_DEBUG_SETTINGS) + tuple(ANDROID_GLES_DEBUG_SETTINGS):
        value = _raw_adb(adb, serial, "shell", f"settings get global {key}")
        assert value in ("", "null"), f"{key} still set to {value!r}"
    for prop in tuple(ANDROID_CAPTURE_PROPS) + tuple(ANDROID_GLES_PROPS):
        value = _raw_adb(adb, serial, "shell", f"getprop {prop}")
        assert value == "", f"{prop} still set to {value!r}"


@pytest.mark.parametrize(
    ("swap_mode", "expected_swap"),
    [("core", "core"), ("khr", "khr")],
    ids=["core-swap", "khr-swap"],
)
def test_android_gles_capture_end_to_end(tmp_path, swap_mode, expected_swap):
    if shutil.which("adb") is None:
        pytest.skip("adb is not available on PATH")
    apk_dir = _apk_dir()
    layer_apk = apk_dir / "perfcattle-gleslayer.apk"
    app_apk = apk_dir / "perfcattle-gltest.apk"
    if not layer_apk.is_file() or not app_apk.is_file():
        pytest.skip(
            f"Android GLES APKs not built (expected {layer_apk} and {app_apk}); "
            "run native/gpu_engine/android/build_android.ps1"
        )

    serial = os.environ.get("PERFCATTLE_ANDROID_SERIAL", "").strip() or None
    controller = AndroidGpuController(api="gles")
    probe = controller.probe(serial)
    if not probe.get("online"):
        pytest.skip(f"no online Android device: {probe}")
    selected = probe["serial"]
    assert probe["sdk_version"] >= 24
    assert probe["abi"] == "arm64-v8a"

    adb = controller.adb
    # App-only test property selecting the swap path. It is not part of the
    # controller snapshot/restore protocol, so snapshot and restore it here.
    test_swap_prop = "debug.perfcattle.test_swap"
    prior_test_swap = _raw_adb(adb, selected, "shell", f"getprop {test_swap_prop}")

    # Seed pre-existing GLES debug layer state to prove cleanup restores it
    # exactly. The Vulkan gpu_debug_layers key must stay untouched by a GLES
    # capture; record its prior value (normally unset) and verify it unchanged.
    vulkan_layers_before = _raw_adb(
        adb, selected, "shell", "settings get global gpu_debug_layers"
    )
    sentinel_settings = {
        "enable_gpu_debug_layers": "0",
        "gpu_debug_app": "com.perfcattle.e2e.sentinel",
        "gpu_debug_layer_app": "com.perfcattle.e2e.sentinel.layer",
        "gpu_debug_layers_gles": "libGLESLayer_e2e_sentinel.so",
    }
    sentinel_props = {
        "debug.gles.layers": "libGLESLayer_e2e_sentinel.so",
        "debug.perfcattle.capture_dir": "/data/local/tmp/perfcattle_sentinel",
        "debug.perfcattle.frames": "7",
        "debug.perfcattle.wait_trigger": "0",
        "debug.perfcattle.trigger": "0",
        "debug.perfcattle.cancel": "0",
    }
    for key, value in sentinel_settings.items():
        _raw_adb(adb, selected, "shell", f"settings put global {key} {value}")
    for prop, value in sentinel_props.items():
        _raw_adb(adb, selected, "shell", f"setprop {prop} {value}")
    _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} {swap_mode}")

    output_dir = tmp_path / "capture"
    khr_supported = True
    skip_reason = ""
    try:
        result = controller.capture(
            selected,
            "com.perfcattle.gltest",
            layer_apk,
            output_dir,
            app_apk=app_apk,
            frames=1,
            timeout=20.0,
        )

        assert result.complete is True
        assert result.api == "gles"
        assert result.cleanup["ok"] is True, result.cleanup
        assert result.snapshot["settings"] == sentinel_settings
        assert result.snapshot["properties"] == sentinel_props
        assert result.cleanup["snapshot"]["settings"] == sentinel_settings
        assert result.cleanup["snapshot"]["properties"] == sentinel_props
        assert result.snapshot_file
        snapshot_saved = json.loads(
            Path(result.snapshot_file).read_text(encoding="utf-8")
        )
        assert snapshot_saved["settings"] == sentinel_settings
        assert snapshot_saved["properties"] == sentinel_props
        assert (output_dir / "capture.pccap").is_file()
        assert (output_dir / "capture.json").is_file()
        assert (output_dir / "capture.pccap").read_bytes().startswith(b"PCGPUCAP")

        # Independent raw-adb readback: pre-existing GLES state was restored
        # and the Vulkan debug layer key was not modified.
        for key, value in sentinel_settings.items():
            actual = _raw_adb(adb, selected, "shell", f"settings get global {key}")
            assert actual == value, f"{key} was not restored: {actual!r}"
        for prop, value in sentinel_props.items():
            actual = _raw_adb(adb, selected, "shell", f"getprop {prop}")
            assert actual == value, f"{prop} was not restored: {actual!r}"
        assert (
            _raw_adb(adb, selected, "shell", "settings get global gpu_debug_layers")
            == vulkan_layers_before
        )

        document = load_capture_json(output_dir)
        assert validate_capture(document) == []
        presents = [event for event in document["events"] if event.get("kind") == "present"]
        assert presents, "GLES capture has no present event"
        present_details = presents[0].get("details", {})
        swap_kind = present_details.get("swap")
        logcat = _raw_adb(
            adb, selected, "logcat", "-d", "-s", "PerfCattleGlesTest:I"
        )
        swap_lines = [line for line in logcat.splitlines() if "swap path:" in line]

        if expected_swap == "khr" and swap_kind != "khr":
            fallback = (
                "EGL_KHR_swap_buffers_with_damage not advertised" in logcat
                or "eglSwapBuffersWithDamageKHR unavailable" in logcat
            )
            if fallback:
                khr_supported = False
                skip_reason = (
                    "device GLES driver does not expose "
                    "EGL_KHR_swap_buffers_with_damage "
                    f"(swap log: {swap_lines[-1] if swap_lines else 'none'})"
                )
            else:
                assert swap_kind == "khr", (
                    f"expected KHR swap present, got {presents[0]!r}; "
                    f"swap log: {swap_lines[-1] if swap_lines else 'none'}"
                )

        if khr_supported:
            assert present_details.get("swap") == expected_swap, present_details
            assert swap_lines, "test app did not log its selected swap path"
            assert f"swap path: {expected_swap}" in swap_lines[-1].lower(), swap_lines[-1]
            if expected_swap == "khr":
                assert presents[0]["name"] == "eglSwapBuffersWithDamageKHR"
                assert present_details.get("damage_rect_count", 0) >= 1
            else:
                assert presents[0]["name"] == "eglSwapBuffers"

            assert document["api"] == "gles"
            assert document["complete"] is True
            summary = summarize_capture(document)
            assert summary["api"] == "gles"
            assert summary["complete"] is True
            assert summary["frame_duration_ns"] is not None
            assert summary["frame_duration_ns"] > 0
            assert summary["event_counts"].get("clear", 0) >= 1
            assert summary["event_counts"].get("draw", 0) >= 1
            assert summary["event_counts"].get("present", 0) >= 1
            for kind in (
                "egl_display",
                "egl_surface",
                "egl_context",
                "buffer",
                "program",
                "framebuffer",
            ):
                assert summary["resource_counts"].get(kind, 0) >= 1, summary["resource_counts"]
            assert document["adapter"]["description"]
            assert document["adapter"]["vendor_id"] == 0
            assert document["adapter"]["device_id"] == 0
            assert document["frame"]["end_ns"] > document["frame"]["begin_ns"]

            # GLES backbuffer thumbnail: raw RGBA8 file plus metadata and a
            # pixel check against the test app's known clear color.
            _assert_gles_thumbnail(output_dir, document)

            # gpu_replay export accepts GLES captures with an explicit GLES warning.
            if GPU_REPLAY.is_file():
                replay_json = tmp_path / "replay.json"
                replay = subprocess.run(
                    [str(GPU_REPLAY), "--input", str(output_dir), "--json", str(replay_json)],
                    capture_output=True,
                    timeout=30,
                )
                assert replay.returncode == 0, replay.stderr.decode("utf-8", errors="replace")
                exported = json.loads(replay_json.read_text(encoding="utf-8"))
                assert exported["api"] == "gles"
                assert exported["replay"]["summary"]["api"] == "gles"
                assert exported["replay"]["summary"]["event_count"] == summary["event_count"]
                assert any(
                    "GLES GPU command replay" in warning
                    for warning in exported["replay"]["warnings"]
                )
    finally:
        # Restore the app-only swap property and remove the test sentinels so
        # the device is left clean.
        if prior_test_swap:
            _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} {prior_test_swap}")
        else:
            _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} ''")
        for key in sentinel_settings:
            _raw_adb(adb, selected, "shell", f"settings delete global {key}")
        for prop in sentinel_props:
            _raw_adb(adb, selected, "shell", f"setprop {prop} ''")

    _assert_device_clean(adb, selected)
    pid = _raw_adb(adb, selected, "shell", "pidof com.perfcattle.gltest")
    assert pid == "", f"GLES test app still running (pid {pid})"
    assert (
        _raw_adb(adb, selected, "shell", f"getprop {test_swap_prop}") == prior_test_swap
    )
    if not khr_supported:
        pytest.skip(skip_reason)


# ---------------------------------------------- wait-trigger / cancel e2e

TEST_FRAMES_PROP = "debug.perfcattle.test_frames"
VULKAN_SENTINEL_SETTINGS = {
    "enable_gpu_debug_layers": "0",
    "gpu_debug_app": "com.perfcattle.e2e.sentinel",
    "gpu_debug_layers": "VK_LAYER_perfcattle_e2e_sentinel",
    "gpu_debug_layer_app": "com.perfcattle.e2e.sentinel.layer",
}
GLES_SENTINEL_SETTINGS = {
    "enable_gpu_debug_layers": "0",
    "gpu_debug_app": "com.perfcattle.e2e.sentinel",
    "gpu_debug_layer_app": "com.perfcattle.e2e.sentinel.layer",
    "gpu_debug_layers_gles": "libGLESLayer_e2e_sentinel.so",
}
VULKAN_SENTINEL_PROPS = {
    "debug.perfcattle.capture_dir": "/data/local/tmp/perfcattle_sentinel",
    "debug.perfcattle.frames": "7",
    "debug.perfcattle.wait_trigger": "0",
    "debug.perfcattle.trigger": "0",
    "debug.perfcattle.cancel": "0",
}
GLES_SENTINEL_PROPS = {
    "debug.gles.layers": "libGLESLayer_e2e_sentinel.so",
    "debug.perfcattle.capture_dir": "/data/local/tmp/perfcattle_sentinel",
    "debug.perfcattle.frames": "7",
    "debug.perfcattle.wait_trigger": "0",
    "debug.perfcattle.trigger": "0",
    "debug.perfcattle.cancel": "0",
}


def _seed_device_state(adb, serial, settings, props):
    for key, value in settings.items():
        _raw_adb(adb, serial, "shell", f"settings put global {key} {value}")
    for prop, value in props.items():
        _raw_adb(adb, serial, "shell", f"setprop {prop} {value}")


def _clear_device_state(adb, serial, settings, props):
    for key in settings:
        _raw_adb(adb, serial, "shell", f"settings delete global {key}")
    for prop in props:
        _raw_adb(adb, serial, "shell", f"setprop {prop} ''")


def _assert_state_restored(adb, serial, settings, props):
    for key, value in settings.items():
        actual = _raw_adb(adb, serial, "shell", f"settings get global {key}")
        assert actual == value, f"{key} was not restored: {actual!r}"
    for prop, value in props.items():
        actual = _raw_adb(adb, serial, "shell", f"getprop {prop}")
        assert actual == value, f"{prop} was not restored: {actual!r}"


def _assert_remote_capture_dir_empty(adb, serial, package):
    remote_dir = f"/data/user/0/{package}/files/perfcattle"
    files = _raw_adb(adb, serial, "shell", f"run-as {package} ls -1 {remote_dir}")
    assert files == "", f"remote capture dir not empty: {files!r}"


def _wait_for_layer_log_then_cancel(
    adb, serial, package, tag, marker, cancel_event, *, delay=0.15,
    timeout=20.0, seen_event=None,
):
    """Waits for the target process to launch and for `marker` to appear in
    the layer's logcat tag, then sets cancel_event after `delay`.

    Snapshot/install/property setup happen before launch, so the app process
    is awaited first and the log deadline only starts after launch. If the
    marker is never observed this returns without setting cancel_event, so
    capture() reports its own clear timeout instead of a misleading
    cancellation."""
    launch_deadline = time.monotonic() + 10.0
    launched = False
    while time.monotonic() < launch_deadline:
        if cancel_event.is_set():
            return False
        if _raw_adb(adb, serial, "shell", f"pidof {package}"):
            launched = True
            break
        time.sleep(0.05)
    if not launched:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel_event.is_set():
            return False
        log = _raw_adb(adb, serial, "logcat", "-d", "-s", f"{tag}:I")
        if marker in log:
            if seen_event is not None:
                seen_event.set()
            time.sleep(delay)
            cancel_event.set()
            return True
        time.sleep(0.05)
    return False


def _wait_for_layer_waiting_log(
    adb, serial, package, tag, cancel_event, *, delay=0.15, timeout=20.0,
    seen_event=None,
):
    return _wait_for_layer_log_then_cancel(
        adb, serial, package, tag, "waiting for trigger", cancel_event,
        delay=delay, timeout=timeout, seen_event=seen_event,
    )


@pytest.mark.parametrize("api", ["vulkan", "gles"])
def test_android_wait_trigger_capture_end_to_end(tmp_path, api):
    if shutil.which("adb") is None:
        pytest.skip("adb is not available on PATH")
    apk_dir = _apk_dir()
    if api == "vulkan":
        layer_apk = apk_dir / "perfcattle-gpulayer.apk"
        app_apk = apk_dir / "perfcattle-vulkantest.apk"
        package = "com.perfcattle.vulkantest"
        tag = "PerfCattleVkLayer"
        sentinel_settings = VULKAN_SENTINEL_SETTINGS
        sentinel_props = VULKAN_SENTINEL_PROPS
    else:
        layer_apk = apk_dir / "perfcattle-gleslayer.apk"
        app_apk = apk_dir / "perfcattle-gltest.apk"
        package = "com.perfcattle.gltest"
        tag = "PerfCattleGlesLayer"
        sentinel_settings = GLES_SENTINEL_SETTINGS
        sentinel_props = GLES_SENTINEL_PROPS
    if not layer_apk.is_file() or not app_apk.is_file():
        pytest.skip(
            f"Android APKs not built (expected {layer_apk} and {app_apk}); "
            "run native/gpu_engine/android/build_android.ps1"
        )

    serial = os.environ.get("PERFCATTLE_ANDROID_SERIAL", "").strip() or None
    controller = AndroidGpuController(api=api)
    probe = controller.probe(serial)
    if not probe.get("online"):
        pytest.skip(f"no online Android device: {probe}")
    if api == "vulkan" and not probe.get("vulkan_supported"):
        pytest.skip(f"no Vulkan-capable device: {probe}")
    selected = probe["serial"]
    assert probe["sdk_version"] >= 24
    assert probe["abi"] == "arm64-v8a"
    adb = controller.adb

    test_swap_prop = "debug.perfcattle.test_swap"
    prior_test_swap = ""
    prior_test_frames = _raw_adb(
        adb, selected, "shell", f"getprop {TEST_FRAMES_PROP}"
    )
    vulkan_layers_before = ""
    if api == "gles":
        prior_test_swap = _raw_adb(
            adb, selected, "shell", f"getprop {test_swap_prop}"
        )
        vulkan_layers_before = _raw_adb(
            adb, selected, "shell", "settings get global gpu_debug_layers"
        )
    _seed_device_state(adb, selected, sentinel_settings, sentinel_props)
    _raw_adb(adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} 600")
    if api == "gles":
        _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} core")
    _raw_adb(adb, selected, "logcat", "-c")

    output_dir = tmp_path / "capture"
    try:
        result = controller.capture(
            selected,
            package,
            layer_apk,
            output_dir,
            app_apk=app_apk,
            frames=1,
            timeout=35.0,
            wait_trigger=True,
            trigger_delay_ms=200,
        )

        assert result.complete is True
        assert result.api == api
        assert result.wait_trigger is True
        assert result.triggered is True
        assert result.cleanup["ok"] is True, result.cleanup
        assert result.snapshot["settings"] == sentinel_settings
        assert result.snapshot["properties"] == sentinel_props
        assert result.cleanup["snapshot"]["settings"] == sentinel_settings
        assert result.cleanup["snapshot"]["properties"] == sentinel_props
        saved = json.loads(Path(result.snapshot_file).read_text(encoding="utf-8"))
        assert saved["settings"] == sentinel_settings
        assert saved["properties"] == sentinel_props
        _assert_state_restored(adb, selected, sentinel_settings, sentinel_props)
        if api == "gles":
            assert (
                _raw_adb(
                    adb, selected, "shell", "settings get global gpu_debug_layers"
                )
                == vulkan_layers_before
            )

        document = load_capture_json(output_dir)
        assert validate_capture(document) == []
        summary = summarize_capture(document)
        assert summary["api"] == api
        assert summary["complete"] is True
        assert summary["frame_duration_ns"] is not None
        assert summary["frame_duration_ns"] > 0
        assert summary["event_counts"].get("draw", 0) >= 1
        assert summary["event_counts"].get("present", 0) >= 1
        assert document["frame"]["end_ns"] > document["frame"]["begin_ns"]
        assert document["adapter"]["description"]
        if api == "vulkan":
            assert summary["event_counts"].get("acquire", 0) >= 1
            # frames=1 wait-trigger capture must contain exactly one complete
            # frame: no pre-trigger/interleaved presents or acquires leaked.
            assert summary["event_counts"].get("present", 0) == 1
            assert summary["event_counts"].get("acquire", 0) == 1
            for kind in ("swapchain", "image", "buffer", "pipeline"):
                assert summary["resource_counts"].get(kind, 0) >= 1, summary[
                    "resource_counts"
                ]
        else:
            assert summary["event_counts"].get("clear", 0) >= 1
            assert summary["event_counts"].get("present", 0) == 1
            for kind in (
                "egl_display",
                "egl_surface",
                "egl_context",
                "buffer",
                "program",
                "framebuffer",
            ):
                assert summary["resource_counts"].get(kind, 0) >= 1, summary[
                    "resource_counts"
                ]
            _assert_gles_thumbnail(output_dir, document, check_clear=False)
            presents = [
                event
                for event in document["events"]
                if event.get("kind") == "present"
            ]
            assert presents and presents[0]["name"] == "eglSwapBuffers"

        layer_log = _raw_adb(adb, selected, "logcat", "-d", "-s", f"{tag}:I")
        assert "trigger observed" in layer_log, layer_log
        assert "capture started at trigger boundary" in layer_log, layer_log
    finally:
        if prior_test_frames:
            _raw_adb(
                adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} {prior_test_frames}"
            )
        else:
            _raw_adb(adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} ''")
        if api == "gles":
            if prior_test_swap:
                _raw_adb(
                    adb,
                    selected,
                    "shell",
                    f"setprop {test_swap_prop} {prior_test_swap}",
                )
            else:
                _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} ''")
        _clear_device_state(adb, selected, sentinel_settings, sentinel_props)

    _assert_device_clean(adb, selected)
    pid = _raw_adb(adb, selected, "shell", f"pidof {package}")
    assert pid == "", f"test app still running (pid {pid})"
    assert (
        _raw_adb(adb, selected, "shell", f"getprop {TEST_FRAMES_PROP}")
        == prior_test_frames
    )
    if api == "gles":
        assert (
            _raw_adb(adb, selected, "shell", f"getprop {test_swap_prop}")
            == prior_test_swap
        )


@pytest.mark.parametrize("api", ["vulkan", "gles"])
def test_android_wait_trigger_cancel_end_to_end(tmp_path, api):
    if shutil.which("adb") is None:
        pytest.skip("adb is not available on PATH")
    apk_dir = _apk_dir()
    if api == "vulkan":
        layer_apk = apk_dir / "perfcattle-gpulayer.apk"
        app_apk = apk_dir / "perfcattle-vulkantest.apk"
        package = "com.perfcattle.vulkantest"
        tag = "PerfCattleVkLayer"
        sentinel_settings = VULKAN_SENTINEL_SETTINGS
        sentinel_props = VULKAN_SENTINEL_PROPS
    else:
        layer_apk = apk_dir / "perfcattle-gleslayer.apk"
        app_apk = apk_dir / "perfcattle-gltest.apk"
        package = "com.perfcattle.gltest"
        tag = "PerfCattleGlesLayer"
        sentinel_settings = GLES_SENTINEL_SETTINGS
        sentinel_props = GLES_SENTINEL_PROPS
    if not layer_apk.is_file() or not app_apk.is_file():
        pytest.skip(
            f"Android APKs not built (expected {layer_apk} and {app_apk}); "
            "run native/gpu_engine/android/build_android.ps1"
        )

    serial = os.environ.get("PERFCATTLE_ANDROID_SERIAL", "").strip() or None
    controller = AndroidGpuController(api=api)
    probe = controller.probe(serial)
    if not probe.get("online"):
        pytest.skip(f"no online Android device: {probe}")
    if api == "vulkan" and not probe.get("vulkan_supported"):
        pytest.skip(f"no Vulkan-capable device: {probe}")
    selected = probe["serial"]
    assert probe["sdk_version"] >= 24
    assert probe["abi"] == "arm64-v8a"
    adb = controller.adb

    test_swap_prop = "debug.perfcattle.test_swap"
    prior_test_swap = ""
    prior_test_frames = _raw_adb(
        adb, selected, "shell", f"getprop {TEST_FRAMES_PROP}"
    )
    vulkan_layers_before = ""
    if api == "gles":
        prior_test_swap = _raw_adb(
            adb, selected, "shell", f"getprop {test_swap_prop}"
        )
        vulkan_layers_before = _raw_adb(
            adb, selected, "shell", "settings get global gpu_debug_layers"
        )
    _seed_device_state(adb, selected, sentinel_settings, sentinel_props)
    _raw_adb(adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} 600")
    if api == "gles":
        _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} core")
    _raw_adb(adb, selected, "logcat", "-c")

    output_dir = tmp_path / "capture-cancel"
    cancel_event = threading.Event()
    seen_waiting = threading.Event()
    cancel_thread = threading.Thread(
        target=_wait_for_layer_waiting_log,
        args=(adb, selected, package, tag, cancel_event),
        kwargs={"seen_event": seen_waiting},
        daemon=True,
    )
    cancel_thread.start()
    try:
        with pytest.raises(AndroidGpuError, match="cancelled") as excinfo:
            controller.capture(
                selected,
                package,
                layer_apk,
                output_dir,
                app_apk=app_apk,
                frames=1,
                timeout=40.0,
                cancel_event=cancel_event,
                wait_trigger=True,
                trigger_delay_ms=-1,
            )
        exc = excinfo.value
        assert exc.stage == "cancel"
        assert "cancelled" in str(exc).lower()
        assert seen_waiting.is_set(), "layer never logged waiting for trigger"
        assert exc.cleanup["ok"] is True, exc.cleanup
        assert exc.cleanup["snapshot"]["settings"] == sentinel_settings
        assert exc.cleanup["snapshot"]["properties"] == sentinel_props
        assert exc.snapshot_file
        assert Path(exc.snapshot_file).is_file()
        # Cancellation produced no complete capture artifacts.
        assert not (output_dir / "capture.json").exists()
        assert not (output_dir / "capture.pccap").exists()
        # State restored and app force-stopped.
        _assert_state_restored(adb, selected, sentinel_settings, sentinel_props)
        if api == "gles":
            assert (
                _raw_adb(
                    adb, selected, "shell", "settings get global gpu_debug_layers"
                )
                == vulkan_layers_before
            )
        pid = _raw_adb(adb, selected, "shell", f"pidof {package}")
        assert pid == "", f"cancelled test app still running (pid {pid})"
        layer_log = _raw_adb(adb, selected, "logcat", "-d", "-s", f"{tag}:I")
        assert "waiting for trigger" in layer_log, layer_log
        assert "cancel observed" in layer_log, layer_log
        _assert_remote_capture_dir_empty(adb, selected, package)
    finally:
        cancel_event.set()
        cancel_thread.join(timeout=5.0)
        if prior_test_frames:
            _raw_adb(
                adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} {prior_test_frames}"
            )
        else:
            _raw_adb(adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} ''")
        if api == "gles":
            if prior_test_swap:
                _raw_adb(
                    adb,
                    selected,
                    "shell",
                    f"setprop {test_swap_prop} {prior_test_swap}",
                )
            else:
                _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} ''")
        _clear_device_state(adb, selected, sentinel_settings, sentinel_props)

    _assert_device_clean(adb, selected)
    pid = _raw_adb(adb, selected, "shell", f"pidof {package}")
    assert pid == "", f"test app still running (pid {pid})"
    assert (
        _raw_adb(adb, selected, "shell", f"getprop {TEST_FRAMES_PROP}")
        == prior_test_frames
    )
    if api == "gles":
        assert (
            _raw_adb(adb, selected, "shell", f"getprop {test_swap_prop}")
            == prior_test_swap
        )


@pytest.mark.parametrize("api", ["vulkan", "gles"])
def test_android_active_capture_cancel_end_to_end(tmp_path, api):
    """Cancels a capture after it started (active window) and verifies the
    layer finalized it incomplete with the cancel warning and no files remain."""
    if shutil.which("adb") is None:
        pytest.skip("adb is not available on PATH")
    apk_dir = _apk_dir()
    if api == "vulkan":
        layer_apk = apk_dir / "perfcattle-gpulayer.apk"
        app_apk = apk_dir / "perfcattle-vulkantest.apk"
        package = "com.perfcattle.vulkantest"
        tag = "PerfCattleVkLayer"
        sentinel_settings = VULKAN_SENTINEL_SETTINGS
        sentinel_props = VULKAN_SENTINEL_PROPS
    else:
        layer_apk = apk_dir / "perfcattle-gleslayer.apk"
        app_apk = apk_dir / "perfcattle-gltest.apk"
        package = "com.perfcattle.gltest"
        tag = "PerfCattleGlesLayer"
        sentinel_settings = GLES_SENTINEL_SETTINGS
        sentinel_props = GLES_SENTINEL_PROPS
    if not layer_apk.is_file() or not app_apk.is_file():
        pytest.skip(
            f"Android APKs not built (expected {layer_apk} and {app_apk}); "
            "run native/gpu_engine/android/build_android.ps1"
        )

    serial = os.environ.get("PERFCATTLE_ANDROID_SERIAL", "").strip() or None
    controller = AndroidGpuController(api=api)
    probe = controller.probe(serial)
    if not probe.get("online"):
        pytest.skip(f"no online Android device: {probe}")
    if api == "vulkan" and not probe.get("vulkan_supported"):
        pytest.skip(f"no Vulkan-capable device: {probe}")
    selected = probe["serial"]
    assert probe["sdk_version"] >= 24
    assert probe["abi"] == "arm64-v8a"
    adb = controller.adb

    test_swap_prop = "debug.perfcattle.test_swap"
    prior_test_swap = ""
    prior_test_frames = _raw_adb(
        adb, selected, "shell", f"getprop {TEST_FRAMES_PROP}"
    )
    vulkan_layers_before = ""
    if api == "gles":
        prior_test_swap = _raw_adb(
            adb, selected, "shell", f"getprop {test_swap_prop}"
        )
        vulkan_layers_before = _raw_adb(
            adb, selected, "shell", "settings get global gpu_debug_layers"
        )
    _seed_device_state(adb, selected, sentinel_settings, sentinel_props)
    _raw_adb(adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} 600")
    if api == "gles":
        _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} core")
    _raw_adb(adb, selected, "logcat", "-c")

    output_dir = tmp_path / "capture-active-cancel"
    cancel_event = threading.Event()
    seen_started = threading.Event()
    cancel_thread = threading.Thread(
        target=_wait_for_layer_log_then_cancel,
        args=(
            adb,
            selected,
            package,
            tag,
            "capture started at trigger boundary",
            cancel_event,
        ),
        kwargs={"delay": 0.05, "seen_event": seen_started},
        daemon=True,
    )
    cancel_thread.start()
    try:
        with pytest.raises(AndroidGpuError, match="cancelled") as excinfo:
            controller.capture(
                selected,
                package,
                layer_apk,
                output_dir,
                app_apk=app_apk,
                frames=240,
                timeout=40.0,
                cancel_event=cancel_event,
                wait_trigger=True,
                trigger_delay_ms=0,
            )
        exc = excinfo.value
        assert exc.stage == "cancel"
        assert "cancelled" in str(exc).lower()
        assert seen_started.is_set(), "layer never logged capture start"
        assert exc.cleanup["ok"] is True, exc.cleanup
        assert exc.cleanup["snapshot"]["settings"] == sentinel_settings
        assert exc.cleanup["snapshot"]["properties"] == sentinel_props
        assert exc.snapshot_file
        assert Path(exc.snapshot_file).is_file()
        # Cleanup removed the incomplete active-capture artifacts.
        assert not (output_dir / "capture.json").exists()
        assert not (output_dir / "capture.pccap").exists()
        _assert_state_restored(adb, selected, sentinel_settings, sentinel_props)
        if api == "gles":
            assert (
                _raw_adb(
                    adb, selected, "shell", "settings get global gpu_debug_layers"
                )
                == vulkan_layers_before
            )
        pid = _raw_adb(adb, selected, "shell", f"pidof {package}")
        assert pid == "", f"cancelled test app still running (pid {pid})"
        layer_log = _raw_adb(adb, selected, "logcat", "-d", "-s", f"{tag}:I")
        assert "capture started at trigger boundary" in layer_log, layer_log
        assert "cancelled by user (incomplete)" in layer_log, layer_log
        _assert_remote_capture_dir_empty(adb, selected, package)
    finally:
        cancel_event.set()
        cancel_thread.join(timeout=5.0)
        if prior_test_frames:
            _raw_adb(
                adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} {prior_test_frames}"
            )
        else:
            _raw_adb(adb, selected, "shell", f"setprop {TEST_FRAMES_PROP} ''")
        if api == "gles":
            if prior_test_swap:
                _raw_adb(
                    adb,
                    selected,
                    "shell",
                    f"setprop {test_swap_prop} {prior_test_swap}",
                )
            else:
                _raw_adb(adb, selected, "shell", f"setprop {test_swap_prop} ''")
        _clear_device_state(adb, selected, sentinel_settings, sentinel_props)

    _assert_device_clean(adb, selected)
    pid = _raw_adb(adb, selected, "shell", f"pidof {package}")
    assert pid == "", f"test app still running (pid {pid})"
    assert (
        _raw_adb(adb, selected, "shell", f"getprop {TEST_FRAMES_PROP}")
        == prior_test_frames
    )
    if api == "gles":
        assert (
            _raw_adb(adb, selected, "shell", f"getprop {test_swap_prop}")
            == prior_test_swap
        )
