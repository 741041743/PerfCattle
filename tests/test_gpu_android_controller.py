# -*- encoding: utf-8 -*-
"""Tests for the Android Vulkan capture controller (no device required)."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from perfcattle.gpu.android_controller import (
    ANDROID_CAPTURE_PROPS,
    ANDROID_GLES_DEBUG_SETTINGS,
    ANDROID_GLES_PROPS,
    ANDROID_GPU_DEBUG_SETTINGS,
    AndroidGpuCapture,
    AndroidGpuController,
    AndroidGpuError,
    CAPTURE_CANCELLED_WARNING,
    GPU_ANDROID_GLES_LAYER_NAME,
    GPU_ANDROID_GLES_LAYER_PACKAGE,
    GPU_ANDROID_LAYER_NAME,
    GPU_ANDROID_LAYER_PACKAGE,
    SNAPSHOT_BACKUP_FILENAME,
)
from perfcattle.gpu.schema import load_capture_json, validate_capture
from tests.gpu_capture_helpers import encode_capture_binary

SERIAL = "R5CX21L23NE"
PACKAGE = "com.perfcattle.vulkantest"
REMOTE_DIR = "/data/user/0/com.perfcattle.vulkantest/files/perfcattle"


@dataclass
class Result:
    returncode: int
    stdout: bytes | str = b""
    stderr: bytes | str = b""


def _document(**overrides):
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "vulkan",
        "adapter": {
            "vendor_id": 20803,
            "device_id": 1124406273,
            "description": "Adreno (TM) 750",
        },
        "frame": {"index": 0, "begin_ns": 1000, "end_ns": 250000},
        "resources": [
            {"id": 1, "kind": "swapchain", "name": "swapchain", "width": 2340, "height": 1080},
            {"id": 2, "kind": "image", "name": "swapchain_image_0", "width": 2340, "height": 1080},
            {"id": 3, "kind": "buffer", "name": "buffer", "length": 24},
            {"id": 4, "kind": "pipeline", "name": "graphics_pipeline"},
        ],
        "events": [
            {"index": 0, "kind": "acquire", "name": "AcquireNextImageKHR", "timestamp_ns": 1000, "details": {}},
            {"index": 1, "kind": "render_pass", "name": "BeginRenderPass", "timestamp_ns": 2000, "details": {}},
            {"index": 2, "kind": "draw", "name": "Draw", "timestamp_ns": 3000, "details": {"vertex_count": 3}},
            {"index": 3, "kind": "present", "name": "QueuePresentKHR", "timestamp_ns": 4000, "details": {}},
        ],
        "warnings": [],
        "complete": True,
    }
    doc.update(overrides)
    return doc


PCCAP_BYTES = encode_capture_binary(_document())


_DEFAULT = object()


class FakeAdb:
    """Stateful fake adb backend that records every invocation."""

    def __init__(
        self,
        serial=SERIAL,
        *,
        devices=None,
        sdk="36",
        abi="arm64-v8a",
        model="SM-S9260",
        release="16",
        vkjson=_DEFAULT,
        capture_document=_DEFAULT,
        pccap=PCCAP_BYTES,
        json_ready_after=1,
        fail=None,
        install_output="Success",
        install_rc=0,
        install_failures=None,
        uninstall_rc=0,
        uninstall_output="Success",
        setting_delete_ignores=(),
        setting_put_ignores=(),
        prop_clear_ignores=(),
        extra_files=None,
    ):
        self.serial = serial
        self.devices = devices if devices is not None else [serial]
        self.props = {
            "ro.build.version.sdk": sdk,
            "ro.product.cpu.abi": abi,
            "ro.product.model": model,
            "ro.build.version.release": release,
        }
        self.vkjson = vkjson if vkjson is not _DEFAULT else json.dumps({
            "devices": [{
                "properties": {
                    "deviceName": "Adreno (TM) 750",
                    "vendorID": 20803.0,
                    "deviceID": 1124406273.0,
                }
            }]
        })
        self.capture_document = capture_document if capture_document is not _DEFAULT else _document()
        self.pccap = pccap
        self.extra_files = dict(extra_files or {})
        self.json_ready_after = json_ready_after
        self.json_poll_count = 0
        self.fail = fail or (lambda args, command: None)
        self.install_output = install_output
        self.install_rc = install_rc
        self.install_failures = list(install_failures or [])
        self.running_pid = ""
        self.process_maps = ""
        self.uninstall_rc = uninstall_rc
        self.uninstall_output = uninstall_output
        self.uninstalled = []
        self.setting_delete_ignores = set(setting_delete_ignores)
        self.setting_put_ignores = set(setting_put_ignores)
        self.prop_clear_ignores = set(prop_clear_ignores)
        self.settings = {}
        self.custom_props = {}
        self.calls = []
        self.force_stops = []
        self.started = []
        self.installed = []
        self.mkdirs = []
        self.removed = []
        self.pulled_capture_dir = None
        self.timeouts = []

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _decode(value):
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value)

    def _device_output(self):
        lines = ["List of devices attached"]
        for item in self.devices:
            if isinstance(item, tuple):
                serial, state = item
            else:
                serial, state = item, "device"
            lines.append(f"{serial}\t{state}")
        return "\n".join(lines) + "\n"

    def _files(self):
        files = {
            f"{REMOTE_DIR}/capture.json": json.dumps(self.capture_document).encode(),
            f"{REMOTE_DIR}/capture.pccap": self.pccap,
        }
        for name, data in self.extra_files.items():
            files[f"{REMOTE_DIR}/{name}"] = data
        return files

    def __call__(self, args, timeout=None):
        args = list(args)
        self.calls.append(args)
        self.timeouts.append(timeout)
        text = " ".join(args)
        forced = self.fail(args, text)
        if forced is not None:
            return forced
        if args[0] != "adb":
            return Result(127, "", f"not adb: {args}")
        rest = args[1:]
        if not rest:
            return Result(1, "", "no args")
        if rest[0] == "devices":
            return Result(0, self._device_output(), "")
        serial = None
        if rest[0] == "-s":
            if len(rest) < 2:
                return Result(1, "", "missing serial")
            serial = rest[1]
            rest = rest[2:]
        if serial is not None and serial not in self.devices and not any(
            isinstance(item, tuple) and item[0] == serial for item in self.devices
        ):
            return Result(1, "", f"device '{serial}' not found")
        if not rest:
            return Result(1, "", "no command")
        verb = rest[0]
        if verb == "install":
            path = rest[-1]
            self.installed.append(path)
            if self.install_failures:
                rc, out, err = self.install_failures.pop(0)
                return Result(rc, out, err)
            if self.install_rc != 0:
                return Result(self.install_rc, "", "Failure [INSTALL_FAILED_INVALID_APK]")
            return Result(0, self.install_output, "")
        if verb == "uninstall":
            package = rest[1] if len(rest) > 1 else ""
            self.uninstalled.append(package)
            if self.uninstall_rc != 0:
                return Result(self.uninstall_rc, "", "Failure [DELETE_FAILED_INTERNAL_ERROR]")
            return Result(0, self.uninstall_output, "")
        if verb == "exec-out":
            command = rest[1] if len(rest) > 1 else ""
            if "run-as" in command and "cat" in command:
                if "capture.pccap" in command:
                    return Result(0, self.pccap, "")
                if "capture.json" in command:
                    return Result(0, json.dumps(self.capture_document).encode(), "")
                for name, data in self.extra_files.items():
                    if command.endswith("/" + name):
                        return Result(0, data, "")
            return Result(1, b"", b"unsupported exec-out")
        if verb == "shell":
            command = rest[1] if len(rest) > 1 else " ".join(rest[1:])
            return self._shell(command)
        return Result(1, "", f"unsupported adb verb: {verb}")

    def _shell(self, command):
        parts = command.split()
        if not parts:
            return Result(1, "", "empty shell command")
        if parts[0] == "pidof":
            return Result(0, (self.running_pid + "\n") if self.running_pid else "", "")
        if parts[0] == "getprop":
            name = parts[1] if len(parts) > 1 else ""
            if name in self.custom_props:
                return Result(0, self.custom_props[name] + "\n", "")
            return Result(0, self.props.get(name, "") + "\n", "")
        if parts[0] == "setprop":
            name = parts[1] if len(parts) > 1 else ""
            raw = parts[2] if len(parts) > 2 else ""
            value = "" if raw in ("''", '""') else " ".join(parts[2:])
            if name in self.prop_clear_ignores and value == "":
                continue_val = self.custom_props.get(name, "stale")
                self.custom_props[name] = continue_val
                return Result(0, "", "")
            self.custom_props[name] = value
            return Result(0, "", "")
        if parts[0] == "settings":
            if len(parts) >= 4 and parts[1] == "put" and parts[2] == "global":
                if parts[3] not in self.setting_put_ignores:
                    self.settings[parts[3]] = " ".join(parts[4:])
                return Result(0, "", "")
            if len(parts) >= 4 and parts[1] == "delete" and parts[2] == "global":
                key = parts[3]
                if key not in self.setting_delete_ignores:
                    self.settings.pop(key, None)
                return Result(0, "", "")
            if len(parts) >= 4 and parts[1] == "get" and parts[2] == "global":
                return Result(0, self.settings.get(parts[3], "null") + "\n", "")
            return Result(1, "", f"bad settings command: {command}")
        if parts[0] == "cmd" and len(parts) > 2 and parts[1] == "gpu" and parts[2] == "vkjson":
            if self.vkjson is None:
                return Result(1, "", "gpu service unavailable")
            return Result(0, self.vkjson, "")
        if parts[0] == "run-as":
            pkg = parts[1] if len(parts) > 1 else ""
            remainder = parts[2:]
            if not remainder:
                return Result(1, "", "missing run-as command")
            sub = remainder[0]
            if sub == "mkdir":
                target = remainder[-1]
                self.mkdirs.append((pkg, target))
                return Result(0, "", "")
            if sub == "rm":
                self.removed.append((pkg, remainder[1:]))
                return Result(0, "", "")
            if sub == "cat":
                target = remainder[1] if len(remainder) > 1 else ""
                if target.startswith("/proc/") and target.endswith("/maps"):
                    return Result(0, self.process_maps, "")
                if target.endswith("capture.json"):
                    self.json_poll_count += 1
                    if self.json_poll_count < self.json_ready_after:
                        return Result(1, b"", b"cat: capture.json: No such file or directory")
                    return Result(0, json.dumps(self.capture_document).encode(), "")
                if target.endswith("capture.pccap"):
                    return Result(0, self.pccap, "")
                for name, data in self.extra_files.items():
                    if target.endswith(name):
                        return Result(0, data, "")
                return Result(1, b"", b"No such file")
            return Result(1, "", f"unsupported run-as command: {command}")
        if parts[0] == "am":
            if len(parts) > 1 and parts[1] == "force-stop":
                self.force_stops.append(parts[2] if len(parts) > 2 else "")
                return Result(0, "", "")
            if len(parts) > 1 and parts[1] == "start":
                self.started.append(command)
                return Result(0, "Starting: Intent { cmp=com.perfcattle.vulkantest/android.app.NativeActivity }", "")
        return Result(1, "", f"unsupported shell command: {command}")


@pytest.fixture
def apks(tmp_path):
    layer = tmp_path / "perfcattle-gpulayer.apk"
    app = tmp_path / "perfcattle-vulkantest.apk"
    layer.write_bytes(b"layer-apk")
    app.write_bytes(b"app-apk")
    return layer, app


def make_controller(fake, **kwargs):
    kwargs.setdefault("sleep", lambda _s: None)
    return AndroidGpuController(runner=fake, **kwargs)


def _assert_cleanup_ran(fake, *, expect_force_stop=True):
    for key in ANDROID_GPU_DEBUG_SETTINGS:
        assert key not in fake.settings, key
    for prop in ANDROID_CAPTURE_PROPS:
        assert fake.custom_props.get(prop, "") == "", prop
    if expect_force_stop:
        assert PACKAGE in fake.force_stops
    else:
        assert PACKAGE not in fake.force_stops


# --------------------------------------------------------------- probe


def test_probe_parses_device_and_vulkan_info():
    fake = FakeAdb()
    controller = make_controller(fake)
    info = controller.probe()

    assert info["serial"] == SERIAL
    assert info["online"] is True
    assert info["sdk_version"] == 36
    assert info["android_version"] == "16"
    assert info["abi"] == "arm64-v8a"
    assert info["model"] == "SM-S9260"
    assert info["vulkan_supported"] is True
    assert info["vulkan_device"] == "Adreno (TM) 750"
    assert info["vendor_id"] == 20803
    assert info["device_id"] == 1124406273
    joined = [" ".join(call) for call in fake.calls]
    assert any("devices" in call for call in joined)
    assert any("getprop ro.build.version.sdk" in call for call in joined)
    assert any("cmd gpu vkjson" in call for call in joined)


def test_probe_reports_vulkan_unavailable_without_failing():
    fake = FakeAdb(vkjson=None)
    info = make_controller(fake).probe(SERIAL)
    assert info["online"] is True
    assert info["vulkan_supported"] is False
    assert info["vulkan_device"] == ""


def test_probe_errors_for_no_device_multiple_devices_and_offline():
    with pytest.raises(AndroidGpuError, match="no Android device"):
        make_controller(FakeAdb(devices=[])).probe()

    with pytest.raises(AndroidGpuError, match="multiple Android devices"):
        make_controller(FakeAdb(devices=["A", "B"])).probe()

    offline = FakeAdb(devices=[(SERIAL, "offline")])
    with pytest.raises(AndroidGpuError, match="offline|not available|online"):
        make_controller(offline).probe()

    with pytest.raises(AndroidGpuError, match="not connected|online"):
        make_controller(FakeAdb(devices=["OTHER"])).probe(SERIAL)


def test_probe_wraps_missing_adb_executable():
    def boom(args, timeout=None):
        raise FileNotFoundError("adb not found")

    controller = AndroidGpuController(runner=boom, sleep=lambda _s: None)
    with pytest.raises(AndroidGpuError, match="adb"):
        controller.probe()


# --------------------------------------------------------------- deploy


def test_deploy_layer_installs_and_checks_success(tmp_path):
    fake = FakeAdb()
    layer = tmp_path / "perfcattle-gpulayer.apk"
    layer.write_bytes(b"apk")
    result = make_controller(fake).deploy_layer(SERIAL, layer)
    assert result["installed"] is True
    assert [
        "adb", "-s", SERIAL, "install", "-r", "-t", "--force-queryable", str(layer)
    ] in fake.calls


def test_deploy_layer_rejects_missing_file_and_install_failure(tmp_path):
    fake = FakeAdb()
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="not found"):
        controller.deploy_layer(SERIAL, tmp_path / "missing.apk")

    layer = tmp_path / "layer.apk"
    layer.write_bytes(b"apk")
    failing = FakeAdb(install_rc=1)
    with pytest.raises(AndroidGpuError, match="install failed"):
        make_controller(failing).deploy_layer(SERIAL, layer)

    bad_output = FakeAdb(install_output="Failure [INSTALL_FAILED_TEST_ONLY]")
    bad_output.install_rc = 0
    with pytest.raises(AndroidGpuError, match="install failed"):
        make_controller(bad_output).deploy_layer(SERIAL, layer)


# --------------------------------------------------------------- capture


def test_deploy_layer_and_app_install_flags(tmp_path):
    layer = tmp_path / "perfcattle-gpulayer.apk"
    app = tmp_path / "perfcattle-vulkantest.apk"
    layer.write_bytes(b"layer-apk")
    app.write_bytes(b"app-apk")
    fake = FakeAdb()
    controller = make_controller(fake)
    controller.deploy_layer(SERIAL, layer)
    controller.install_app(SERIAL, app)
    installs = [call for call in fake.calls if "install" in call]
    assert installs[0][3:8] == ["install", "-r", "-t", "--force-queryable", str(layer)]
    assert installs[1][3:7] == ["install", "-r", "-t", str(app)]
    assert "--force-queryable" not in installs[1]


def test_deploy_layer_falls_back_when_adb_rejects_force_queryable(tmp_path):
    layer = tmp_path / "perfcattle-gpulayer.apk"
    layer.write_bytes(b"layer-apk")
    fake = FakeAdb(
        install_failures=[(1, "", "adb: unknown option --force-queryable")]
    )
    result = make_controller(fake).deploy_layer(SERIAL, layer)
    assert result["installed"] is True
    installs = [call for call in fake.calls if "install" in call]
    assert len(installs) == 2
    assert "--force-queryable" in installs[0]
    assert "--force-queryable" not in installs[1]


def test_detect_api_from_running_process_maps(tmp_path):
    fake = FakeAdb()
    fake.running_pid = "4321"
    fake.process_maps = "\n".join(
        [
            "/data/app/com.demo/lib/arm64/libunity.so",
            "/vendor/lib64/egl/libGLESv2_adreno.so",
            "/system/lib64/libEGL.so",
        ]
    )
    controller = make_controller(fake)
    assert controller.detect_api(SERIAL, PACKAGE) == "gles"

    fake.process_maps = "\n".join(
        [
            "/data/app/com.demo/lib/arm64/libunity.so",
            "/system/lib64/libvulkan.so",
        ]
    )
    assert controller.detect_api(SERIAL, PACKAGE) == "vulkan"

    fake.process_maps = "/data/app/com.demo/lib/arm64/libunity.so\n"
    assert controller.detect_api(SERIAL, PACKAGE) == ""
    fake.running_pid = ""
    assert controller.detect_api(SERIAL, PACKAGE) == ""
    with pytest.raises(ValueError, match="package"):
        controller.detect_api(SERIAL, "bad package; rm")


def test_capture_replaces_layer_apk_on_debug_signature_mismatch(tmp_path, apks):
    layer, _app = apks
    failure = (
        1,
        "",
        "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: Existing package "
        "com.perfcattle.gpulayer signatures do not match newer version; ignoring!]",
    )
    fake = FakeAdb(install_failures=[failure])
    result = make_controller(fake).capture(
        SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0
    )
    assert result.complete is True
    assert fake.uninstalled == ["com.perfcattle.gpulayer"]
    install_indices = [
        i for i, call in enumerate(fake.calls) if "install" in call
    ]
    uninstall_index = next(
        i for i, call in enumerate(fake.calls) if "uninstall" in call
    )
    assert len(install_indices) == 2
    assert install_indices[0] < uninstall_index < install_indices[1]
    assert result.cleanup["force_stopped"] is True


def test_capture_deploy_failure_leaves_running_app_untouched(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb(install_rc=1)
    with pytest.raises(AndroidGpuError, match="install failed") as excinfo:
        make_controller(fake).capture(
            SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0
        )
    assert fake.force_stops == []
    assert excinfo.value.cleanup["force_stopped"] is False
    # Settings/properties were never changed and remain clean.
    for key in ANDROID_GPU_DEBUG_SETTINGS:
        assert key not in fake.settings
    for prop in ANDROID_CAPTURE_PROPS:
        assert fake.custom_props.get(prop, "") == ""


def test_capture_end_to_end_builds_commands_validates_and_cleans_up(tmp_path, apks):
    layer, app = apks
    fake = FakeAdb(json_ready_after=2)
    out = tmp_path / "out"
    controller = make_controller(fake)

    result = controller.capture(
        SERIAL, PACKAGE, layer, out, app_apk=app, frames=2, timeout=5.0
    )

    assert isinstance(result, AndroidGpuCapture)
    assert result.complete is True
    assert result.api == "vulkan"
    assert result.summary["draw_count"] == 1
    assert result.summary["event_counts"]["present"] == 1
    assert result.summary["resource_counts"]["swapchain"] == 1
    assert result.capture_dir == str(out)
    assert result.json_path == str(out / "capture.json")
    assert (out / "capture.pccap").read_bytes() == PCCAP_BYTES
    loaded = load_capture_json(out / "capture.json")
    assert validate_capture(loaded) == []
    assert result.cleanup["ok"] is True
    assert result.warnings == []

    joined = [" ".join(call) for call in fake.calls]
    has = lambda needle: any(needle in call for call in joined)
    assert any("install -r -t" in call and str(layer) in call for call in joined)
    assert any("install -r -t" in call and str(app) in call for call in joined)
    assert has(f"shell run-as {PACKAGE} mkdir -p files/perfcattle")
    assert has(f"shell run-as {PACKAGE} rm -f")
    assert has("settings put global enable_gpu_debug_layers 1")
    assert has(f"settings put global gpu_debug_app {PACKAGE}")
    assert has(f"settings put global gpu_debug_layers {GPU_ANDROID_LAYER_NAME}")
    assert has(f"settings put global gpu_debug_layer_app {GPU_ANDROID_LAYER_PACKAGE}")
    assert has(f"setprop debug.perfcattle.capture_dir {REMOTE_DIR}")
    assert has("setprop debug.perfcattle.frames 2")
    assert has("setprop debug.perfcattle.wait_trigger 0")
    assert has("setprop debug.perfcattle.trigger ''")
    assert has("setprop debug.perfcattle.cancel ''")
    assert has(f"am force-stop {PACKAGE}")
    assert has(f"am start -n {PACKAGE}/android.app.NativeActivity")
    assert any("exec-out run-as" in call and "capture.pccap" in call for call in joined)
    assert any("run-as" in call and f"cat {REMOTE_DIR}/capture.json" in call for call in joined)
    _assert_cleanup_ran(fake)
    # Cleanup verified by reading back settings/props.
    assert any(f"settings get global {key}" in call for call in joined for key in ANDROID_GPU_DEBUG_SETTINGS)
    assert any("getprop debug.perfcattle.capture_dir" in call for call in joined)
    assert any("getprop debug.perfcattle.frames" in call for call in joined)
    # Binary pull uses exec-out and is not decoded.
    exec_out = [c for c in fake.calls if len(c) > 3 and c[3] == "exec-out"]
    assert exec_out


def test_capture_auto_detects_single_device_and_validates_frames(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    controller = make_controller(fake)
    result = controller.capture(None, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert result.complete is True
    for bad in (0, -1, True, "1", 1.5, None):
        with pytest.raises((ValueError, AndroidGpuError)):
            controller.capture(SERIAL, PACKAGE, layer, tmp_path / "bad", frames=bad)
    with pytest.raises((ValueError, AndroidGpuError)):
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "bad", timeout=0)


def test_capture_post_trigger_timeout_fails_fast_after_manual_trigger(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb(json_ready_after=10_000)
    fake.fail = lambda args, text: (
        Result(1, b"", b"No such file or directory")
        if "capture.json" in text
        else None
    )
    trigger_event = threading.Event()
    trigger_event.set()
    controller = AndroidGpuController(
        runner=fake, sleep=lambda _s: None, poll_interval=0.005
    )
    with pytest.raises(AndroidGpuError, match="after trigger") as excinfo:
        controller.capture(
            SERIAL, PACKAGE, layer, tmp_path / "out",
            timeout=5.0, wait_trigger=True, trigger_delay_ms=-1,
            trigger_event=trigger_event, post_trigger_timeout=0.05,
        )
    assert excinfo.value.stage == "capture"
    _assert_cleanup_ran(fake)


def test_capture_timeout_raises_and_cleans_up(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb(json_ready_after=10_000)
    fake.fail = lambda args, text: (
        Result(1, b"", b"No such file or directory")
        if "cat files/perfcattle/capture.json" in text
        else None
    )
    # Use a stepping clock so the poll loop times out after a few iterations.
    ticks = iter([0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 10.0])

    def clock():
        return next(ticks, 10.0)

    controller = AndroidGpuController(runner=fake, sleep=lambda _s: None, clock=clock)
    with pytest.raises(AndroidGpuError, match="timed out") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=0.05)

    assert excinfo.value.stage == "capture"
    assert excinfo.value.cleanup["ok"] is True
    _assert_cleanup_ran(fake)


def test_capture_cancel_event_raises_and_cleans_up(tmp_path, apks):
    layer, _app = apks
    cancel = threading.Event()
    fake = FakeAdb(json_ready_after=10_000)
    fake.fail = lambda args, text: (
        Result(1, b"", b"No such file or directory")
        if "cat files/perfcattle/capture.json" in text
        else None
    )
    controller = make_controller(fake, clock=lambda: 0.0)
    controller.sleep = lambda _s: cancel.set()
    cancel.set()
    with pytest.raises(AndroidGpuError, match="cancelled|canceled") as excinfo:
        controller.capture(
            SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0, cancel_event=cancel
        )
    assert excinfo.value.cleanup["ok"] is True
    _assert_cleanup_ran(fake)


def test_capture_adb_failure_cleans_up_partial_settings(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    fake.fail = lambda args, text: (
        Result(1, "", "settings provider unavailable")
        if "settings put global gpu_debug_layers " in text
        else None
    )
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="settings provider unavailable") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert excinfo.value.stage == "settings"
    assert excinfo.value.cleanup["ok"] is True
    # Settings set before the failure are restored, but the running app was
    # never stopped by the failed capture and must be left untouched.
    _assert_cleanup_ran(fake, expect_force_stop=False)
    assert "enable_gpu_debug_layers" not in fake.settings
    assert "gpu_debug_app" not in fake.settings


def test_capture_invalid_complete_sidecar_fails_fast_with_cleanup(tmp_path, apks):
    layer, _app = apks
    bad = _document(format="wrong-format")
    fake = FakeAdb(capture_document=bad)
    ticks = iter([0.0, 0.02, 0.04, 0.06, 10.0])
    controller = AndroidGpuController(
        runner=fake, sleep=lambda _s: None, clock=lambda: next(ticks, 10.0)
    )
    with pytest.raises(AndroidGpuError, match="invalid capture") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=0.05)
    assert excinfo.value.stage == "validate"
    assert fake.json_poll_count == 1
    assert excinfo.value.cleanup["ok"] is True
    assert not (tmp_path / "out" / "capture.pccap").exists()
    _assert_cleanup_ran(fake)


def test_capture_invalid_pccap_magic_raises_and_cleans_up(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb(pccap=b"NOT-A-CAPTURE")
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="invalid capture") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert excinfo.value.cleanup["ok"] is True
    _assert_cleanup_ran(fake)


def test_capture_invalid_schema_fails_fast_and_cleans_up(tmp_path, apks):
    layer, _app = apks
    bad = _document(events="not-a-list")
    fake = FakeAdb(capture_document=bad)
    ticks = iter([0.0, 0.02, 0.04, 0.06, 10.0])
    controller = AndroidGpuController(
        runner=fake, sleep=lambda _s: None, clock=lambda: next(ticks, 10.0)
    )
    with pytest.raises(AndroidGpuError, match="invalid capture") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=0.05)
    assert excinfo.value.stage == "validate"
    assert fake.json_poll_count == 1
    assert excinfo.value.cleanup["ok"] is True
    assert not (tmp_path / "out" / "capture.pccap").exists()
    _assert_cleanup_ran(fake)


def test_capture_cleanup_failure_is_reported_without_hiding_success_or_error(
    tmp_path, apks
):
    layer, _app = apks
    sticky = FakeAdb(setting_delete_ignores={"gpu_debug_app"})
    controller = make_controller(sticky)
    result = controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert result.complete is True
    assert result.cleanup["ok"] is False
    assert any("gpu_debug_app" in err for err in result.cleanup["errors"])
    assert any("cleanup" in warning for warning in result.warnings)

    sticky_timeout = FakeAdb(
        json_ready_after=10_000, setting_delete_ignores={"gpu_debug_layers"}
    )
    sticky_timeout.fail = lambda args, text: (
        Result(1, b"", b"No such file or directory")
        if "cat files/perfcattle/capture.json" in text
        else None
    )
    ticks = iter([0.0, 0.02, 0.04, 0.06, 10.0])
    failing = AndroidGpuController(
        runner=sticky_timeout, sleep=lambda _s: None, clock=lambda: next(ticks, 10.0)
    )
    with pytest.raises(AndroidGpuError, match="timed out") as excinfo:
        failing.capture(SERIAL, PACKAGE, layer, tmp_path / "out2", timeout=0.05)
    assert "timed out" in str(excinfo.value)
    assert excinfo.value.cleanup["ok"] is False
    assert any("cleanup" in str(excinfo.value) for _ in [0])
    assert any("gpu_debug_layers" in err for err in excinfo.value.cleanup["errors"])


def test_capture_missing_apks_and_unsafe_package(tmp_path):
    fake = FakeAdb()
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="not found"):
        controller.capture(SERIAL, PACKAGE, tmp_path / "missing.apk", tmp_path / "out")
    with pytest.raises((ValueError, AndroidGpuError), match="package|invalid"):
        controller.capture(SERIAL, "bad pkg; rm -rf /", tmp_path / "x.apk", tmp_path / "out")


PRIOR_SETTINGS = {
    "enable_gpu_debug_layers": "0",
    "gpu_debug_app": "com.old.app",
    "gpu_debug_layers": "VK_LAYER_OLD",
    "gpu_debug_layer_app": "com.old.layer",
}
PRIOR_PROPS = {
    "debug.perfcattle.capture_dir": "/data/local/tmp/old",
    "debug.perfcattle.frames": "9",
    "debug.perfcattle.wait_trigger": "0",
    "debug.perfcattle.trigger": "0",
    "debug.perfcattle.cancel": "0",
}


def _seed_prior_state(fake):
    fake.settings.update(PRIOR_SETTINGS)
    fake.custom_props.update(PRIOR_PROPS)


def _assert_prior_state_restored(fake):
    assert {k: fake.settings.get(k) for k in ANDROID_GPU_DEBUG_SETTINGS} == PRIOR_SETTINGS
    assert {p: fake.custom_props.get(p) for p in ANDROID_CAPTURE_PROPS} == PRIOR_PROPS


def test_capture_snapshots_and_restores_preexisting_state_on_success(tmp_path, apks):
    layer, app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    out = tmp_path / "out"
    result = make_controller(fake).capture(
        SERIAL, PACKAGE, layer, out, app_apk=app, frames=2, timeout=5.0
    )

    assert result.complete is True
    assert result.cleanup["ok"] is True, result.cleanup
    assert result.snapshot["settings"] == PRIOR_SETTINGS
    assert result.snapshot["properties"] == PRIOR_PROPS
    assert result.cleanup["snapshot"]["settings"] == PRIOR_SETTINGS
    assert result.cleanup["snapshot"]["properties"] == PRIOR_PROPS
    _assert_prior_state_restored(fake)
    joined = [" ".join(call) for call in fake.calls]
    assert any("settings get global gpu_debug_layers" in c for c in joined)
    assert any("getprop debug.perfcattle.capture_dir" in c for c in joined)
    assert any(f"settings put global gpu_debug_layers {GPU_ANDROID_LAYER_NAME}" in c for c in joined)
    assert any("settings put global gpu_debug_layers VK_LAYER_OLD" in c for c in joined)
    assert any("setprop debug.perfcattle.frames 9" in c for c in joined)


def test_capture_restores_preexisting_state_on_settings_failure(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    fake.fail = lambda args, text: (
        Result(1, "", "settings provider unavailable")
        if "settings put global gpu_debug_layers VK_LAYER_perfcattle_capture" in text
        else None
    )
    with pytest.raises(AndroidGpuError, match="settings provider unavailable") as excinfo:
        make_controller(fake).capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert excinfo.value.cleanup["ok"] is True, excinfo.value.cleanup
    _assert_prior_state_restored(fake)


def test_capture_writes_snapshot_backup_before_any_mutation(tmp_path, apks):
    layer, app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    out = tmp_path / "out"
    snapshot_path = out / SNAPSHOT_BACKUP_FILENAME
    observed = {}

    def observe(args, text):
        if (
            "settings put global enable_gpu_debug_layers" in text
            and "exists" not in observed
        ):
            observed["exists"] = snapshot_path.is_file()
            if snapshot_path.is_file():
                data = json.loads(snapshot_path.read_text(encoding="utf-8"))
                observed["settings"] = data.get("settings")
                observed["properties"] = data.get("properties")
                observed["format"] = data.get("format")
                observed["api"] = data.get("api")
                observed["serial"] = data.get("serial")
        return None

    fake.fail = observe
    result = make_controller(fake).capture(
        SERIAL, PACKAGE, layer, out, app_apk=app, timeout=5.0
    )

    assert result.complete is True
    assert result.snapshot_file == str(snapshot_path)
    assert result.cleanup["snapshot_file"] == str(snapshot_path)
    # The backup file existed with exact prior values *before* the first
    # settings mutation command reached adb.
    assert observed["exists"] is True
    assert observed["settings"] == PRIOR_SETTINGS
    assert observed["properties"] == PRIOR_PROPS
    assert observed["format"] == "perfcattle-device-state-snapshot"
    assert observed["api"] == "vulkan"
    assert observed["serial"] == SERIAL
    saved = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert saved["settings"] == PRIOR_SETTINGS
    assert saved["properties"] == PRIOR_PROPS
    assert not list(out.glob("*.tmp"))


def test_capture_snapshot_backup_retained_on_failure_timeout_and_cancel(
    tmp_path, apks
):
    layer, _app = apks

    # Settings failure: snapshot retained with exact prior values.
    fake = FakeAdb()
    _seed_prior_state(fake)
    fake.fail = lambda args, text: (
        Result(1, "", "settings provider unavailable")
        if "settings put global gpu_debug_layers VK_LAYER_perfcattle_capture" in text
        else None
    )
    out_fail = tmp_path / "out-fail"
    snap_fail = out_fail / SNAPSHOT_BACKUP_FILENAME
    with pytest.raises(AndroidGpuError, match="settings provider unavailable") as excinfo:
        make_controller(fake).capture(SERIAL, PACKAGE, layer, out_fail, timeout=5.0)
    assert excinfo.value.snapshot_file == str(snap_fail)
    assert excinfo.value.cleanup["snapshot_file"] == str(snap_fail)
    assert snap_fail.is_file()
    saved = json.loads(snap_fail.read_text(encoding="utf-8"))
    assert saved["settings"] == PRIOR_SETTINGS
    assert saved["properties"] == PRIOR_PROPS

    # Timeout: snapshot retained.
    timeout_fake = FakeAdb(json_ready_after=10_000)
    _seed_prior_state(timeout_fake)
    ticks = iter([0.0, 0.02, 0.04, 0.06, 10.0])
    timeout_controller = AndroidGpuController(
        runner=timeout_fake,
        sleep=lambda _s: None,
        clock=lambda: next(ticks, 10.0),
    )
    out_timeout = tmp_path / "out-timeout"
    snap_timeout = out_timeout / SNAPSHOT_BACKUP_FILENAME
    with pytest.raises(AndroidGpuError, match="timed out") as excinfo:
        timeout_controller.capture(
            SERIAL, PACKAGE, layer, out_timeout, timeout=0.05
        )
    assert excinfo.value.snapshot_file == str(snap_timeout)
    assert snap_timeout.is_file()
    saved = json.loads(snap_timeout.read_text(encoding="utf-8"))
    assert saved["settings"] == PRIOR_SETTINGS
    assert saved["properties"] == PRIOR_PROPS

    # Cancel: snapshot retained.
    cancel = threading.Event()
    cancel_fake = FakeAdb(json_ready_after=10_000)
    _seed_prior_state(cancel_fake)
    cancel_controller = make_controller(cancel_fake)
    cancel_controller.sleep = lambda _s: cancel.set()
    cancel.set()
    out_cancel = tmp_path / "out-cancel"
    snap_cancel = out_cancel / SNAPSHOT_BACKUP_FILENAME
    with pytest.raises(AndroidGpuError, match="cancelled|canceled") as excinfo:
        cancel_controller.capture(
            SERIAL,
            PACKAGE,
            layer,
            out_cancel,
            timeout=5.0,
            cancel_event=cancel,
        )
    assert excinfo.value.snapshot_file == str(snap_cancel)
    assert snap_cancel.is_file()
    saved = json.loads(snap_cancel.read_text(encoding="utf-8"))
    assert saved["settings"] == PRIOR_SETTINGS
    assert saved["properties"] == PRIOR_PROPS


def test_capture_snapshot_backup_failure_aborts_before_mutation(
    tmp_path, apks, monkeypatch
):
    layer, _app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    controller = make_controller(fake)

    def fail_backup(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(controller, "_write_snapshot_backup", fail_backup)
    out = tmp_path / "out"
    with pytest.raises(AndroidGpuError, match="persist device state snapshot") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, out, timeout=5.0)
    assert excinfo.value.stage == "snapshot"
    joined = [" ".join(call) for call in fake.calls]
    assert not any("settings put global" in call for call in joined)
    assert not any("setprop debug.perfcattle" in call for call in joined)
    assert not (out / SNAPSHOT_BACKUP_FILENAME).exists()


def test_capture_snapshot_backup_file_restores_prior_state(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    out = tmp_path / "out"
    result = make_controller(fake).capture(SERIAL, PACKAGE, layer, out, timeout=5.0)
    assert result.complete is True
    saved = json.loads(Path(result.snapshot_file).read_text(encoding="utf-8"))

    # Simulate a later interrupted capture leaving the keys at layer values.
    dirty = FakeAdb()
    dirty.settings.update(
        {
            "enable_gpu_debug_layers": "1",
            "gpu_debug_app": PACKAGE,
            "gpu_debug_layers": GPU_ANDROID_LAYER_NAME,
            "gpu_debug_layer_app": GPU_ANDROID_LAYER_PACKAGE,
        }
    )
    dirty.custom_props.update(
        {
            "debug.perfcattle.capture_dir": REMOTE_DIR,
            "debug.perfcattle.frames": "1",
        }
    )
    cleanup = make_controller(dirty).cleanup(
        SERIAL, PACKAGE, snapshot=saved, api="vulkan"
    )
    assert cleanup["ok"] is True, cleanup
    assert {k: dirty.settings.get(k) for k in ANDROID_GPU_DEBUG_SETTINGS} == PRIOR_SETTINGS
    assert {p: dirty.custom_props.get(p) for p in ANDROID_CAPTURE_PROPS} == PRIOR_PROPS


def test_capture_restores_preexisting_state_on_timeout(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb(json_ready_after=10_000)
    _seed_prior_state(fake)
    ticks = iter([0.0, 0.02, 0.04, 0.06, 10.0])
    controller = AndroidGpuController(
        runner=fake, sleep=lambda _s: None, clock=lambda: next(ticks, 10.0)
    )
    with pytest.raises(AndroidGpuError, match="timed out") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=0.05)
    assert excinfo.value.cleanup["ok"] is True, excinfo.value.cleanup
    _assert_prior_state_restored(fake)


def test_capture_restores_preexisting_state_on_cancel(tmp_path, apks):
    layer, _app = apks
    cancel = threading.Event()
    fake = FakeAdb(json_ready_after=10_000)
    _seed_prior_state(fake)
    controller = make_controller(fake)
    controller.sleep = lambda _s: cancel.set()
    cancel.set()
    with pytest.raises(AndroidGpuError, match="cancelled|canceled") as excinfo:
        controller.capture(
            SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0, cancel_event=cancel
        )
    assert excinfo.value.cleanup["ok"] is True, excinfo.value.cleanup
    _assert_prior_state_restored(fake)


def test_capture_restores_preexisting_state_on_adb_failure(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    fake.fail = lambda args, text: (
        Result(1, "", "setprop failed")
        if "setprop debug.perfcattle.frames 1" in text
        else None
    )
    with pytest.raises(AndroidGpuError, match="setprop failed") as excinfo:
        make_controller(fake).capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert excinfo.value.cleanup["ok"] is True, excinfo.value.cleanup
    _assert_prior_state_restored(fake)


def test_capture_cleanup_reports_unrestored_prior_setting(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    fake.fail = lambda args, text: (
        Result(0, "", "")
        if "settings put global gpu_debug_layers VK_LAYER_OLD" in text
        else None
    )
    result = make_controller(fake).capture(
        SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0
    )
    assert result.complete is True
    assert result.cleanup["ok"] is False
    assert any("gpu_debug_layers" in err for err in result.cleanup["errors"])
    assert fake.settings["gpu_debug_layers"] == GPU_ANDROID_LAYER_NAME


def test_capture_snapshot_failure_aborts_without_modifying_state(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    fake.fail = lambda args, text: (
        Result(1, "", "settings get failed")
        if "settings get global gpu_debug_layer_app" in text
        else None
    )
    with pytest.raises(AndroidGpuError, match="settings get failed") as excinfo:
        make_controller(fake).capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert excinfo.value.stage == "snapshot"
    joined = [" ".join(call) for call in fake.calls]
    assert not any("settings put global" in c for c in joined)
    assert not any("setprop debug.perfcattle" in c for c in joined)
    _assert_prior_state_restored(fake)


def test_capture_rejects_frames_above_maximum(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    controller = make_controller(fake)
    with pytest.raises(ValueError, match="frames"):
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", frames=1001)
    assert fake.calls == []


def test_capture_custom_remote_dir_derives_run_as_paths(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    custom = "/data/local/tmp/perfcap"
    result = make_controller(fake).capture(
        SERIAL, PACKAGE, layer, tmp_path / "out", remote_dir=custom, timeout=5.0
    )
    assert result.complete is True
    joined = [" ".join(call) for call in fake.calls]
    assert any(f"run-as {PACKAGE} mkdir -p {custom}" in call for call in joined)
    assert any(
        f"run-as {PACKAGE} rm -f {custom}/capture.pccap {custom}/capture.json" in call
        for call in joined
    )
    assert any(f"setprop debug.perfcattle.capture_dir {custom}" in call for call in joined)


def test_cleanup_invalid_serial_or_package_returns_error_dict():
    fake = FakeAdb()
    controller = make_controller(fake)
    for bad_serial in ("bad serial!", "OTHER", ""):
        result = controller.cleanup(bad_serial, PACKAGE)
        assert result["ok"] is False
        assert result["errors"]
    for bad_package in ("bad pkg; rm -rf /", ""):
        result = controller.cleanup(SERIAL, bad_package)
        assert result["ok"] is False
        assert result["errors"]
    assert fake.settings == {}
    assert fake.force_stops == []


def test_cleanup_is_idempotent_and_tolerates_adb_failures():
    fake = FakeAdb()
    fake.settings = {k: "value" for k in ANDROID_GPU_DEBUG_SETTINGS}
    fake.custom_props = {p: "value" for p in ANDROID_CAPTURE_PROPS}
    controller = make_controller(fake)

    first = controller.cleanup(SERIAL, PACKAGE)
    second = controller.cleanup(SERIAL, PACKAGE)
    assert first["ok"] is True
    assert second["ok"] is True
    assert first["verified"]["settings"] == {k: "null" for k in ANDROID_GPU_DEBUG_SETTINGS}
    assert first["verified"]["props"] == {p: "" for p in ANDROID_CAPTURE_PROPS}
    _assert_cleanup_ran(fake)

    def fail_all(args, timeout=None):
        raise OSError("adb disappeared")

    broken = AndroidGpuController(runner=fail_all, sleep=lambda _s: None)
    result = broken.cleanup(SERIAL, PACKAGE)
    assert result["ok"] is False
    assert result["errors"]

# --------------------------------------------------------------- GLES API

GLES_PACKAGE = "com.perfcattle.gltest"
GLES_REMOTE_DIR = "/data/user/0/com.perfcattle.gltest/files/perfcattle"
def _gles_document(**overrides):
    doc = _document(
        api="gles",
        adapter={
            "vendor_id": 0,
            "device_id": 0,
            "description": "Qualcomm | Adreno (TM) 750 | OpenGL ES 3.2",
        },
        resources=[
            {"id": 1, "kind": "egl_display", "name": "egl_display"},
            {"id": 2, "kind": "egl_surface", "name": "egl_surface", "width": 2340, "height": 1080},
            {"id": 3, "kind": "egl_context", "name": "egl_context"},
            {"id": 4, "kind": "buffer", "name": "buffer_1"},
            {"id": 5, "kind": "program", "name": "program_3"},
        ],
        events=[
            {"index": 0, "kind": "clear", "name": "glClear", "timestamp_ns": 1000, "details": {"mask": 16384}},
            {"index": 1, "kind": "draw", "name": "glDrawArrays", "timestamp_ns": 2000, "details": {"count": 3}},
            {"index": 2, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 3000, "details": {}},
        ],
    )
    doc.update(overrides)
    return doc


GLES_PCCAP_BYTES = encode_capture_binary(_gles_document())


@pytest.fixture
def gles_apks(tmp_path):
    layer = tmp_path / "perfcattle-gleslayer.apk"
    app = tmp_path / "perfcattle-gltest.apk"
    layer.write_bytes(b"gles-layer-apk")
    app.write_bytes(b"gles-app-apk")
    return layer, app


def _assert_gles_cleanup_ran(fake):
    for key in ANDROID_GLES_DEBUG_SETTINGS:
        assert key not in fake.settings, key
    for prop in ANDROID_GLES_PROPS:
        assert fake.custom_props.get(prop, "") == "", prop
    assert GLES_PACKAGE in fake.force_stops


def test_controller_rejects_unknown_api(tmp_path, apks):
    with pytest.raises(ValueError, match="unsupported Android GPU API"):
        AndroidGpuController(api="metal")
    with pytest.raises(ValueError, match="unsupported Android GPU API"):
        AndroidGpuController(api="")

    layer, _app = apks
    fake = FakeAdb()
    controller = make_controller(fake)
    with pytest.raises(ValueError, match="unsupported Android GPU API"):
        controller.capture(
            SERIAL, PACKAGE, layer, tmp_path / "out", api="metal"
        )
    assert fake.calls == []
    with pytest.raises(ValueError, match="unsupported Android GPU API"):
        controller.cleanup(SERIAL, PACKAGE, api="metal")


def test_gles_capture_end_to_end_builds_commands_validates_and_cleans_up(
    tmp_path, gles_apks
):
    layer, app = gles_apks
    fake = FakeAdb(
        capture_document=_gles_document(), pccap=GLES_PCCAP_BYTES
    )
    out = tmp_path / "out"
    controller = AndroidGpuController(
        api="gles", runner=fake, sleep=lambda _s: None
    )

    result = controller.capture(
        SERIAL, GLES_PACKAGE, layer, out, app_apk=app, frames=2, timeout=5.0
    )

    assert isinstance(result, AndroidGpuCapture)
    assert result.complete is True
    assert result.api == "gles"
    assert result.device["api"] == "gles"
    assert result.summary["api"] == "gles"
    assert result.summary["event_counts"]["draw"] == 1
    assert result.summary["event_counts"]["clear"] == 1
    assert result.summary["event_counts"]["present"] == 1
    assert result.summary["resource_counts"]["egl_surface"] == 1
    assert (out / "capture.pccap").read_bytes() == GLES_PCCAP_BYTES
    assert validate_capture(load_capture_json(out / "capture.json")) == []
    assert result.cleanup["ok"] is True
    assert result.cleanup["snapshot"]["settings"] == {
        key: None for key in ANDROID_GLES_DEBUG_SETTINGS
    }
    assert result.cleanup["snapshot"]["properties"] == {
        prop: None for prop in ANDROID_GLES_PROPS
    }
    assert result.warnings == []

    joined = [" ".join(call) for call in fake.calls]

    def has(needle):
        return any(needle in call for call in joined)

    assert any("install -r -t" in call and str(layer) in call for call in joined)
    assert any("install -r -t" in call and str(app) in call for call in joined)
    assert has(f"shell run-as {GLES_PACKAGE} mkdir -p files/perfcattle")
    assert has("settings put global enable_gpu_debug_layers 1")
    assert has(f"settings put global gpu_debug_app {GLES_PACKAGE}")
    assert has(f"settings put global gpu_debug_layer_app {GPU_ANDROID_GLES_LAYER_PACKAGE}")
    assert has(f"settings put global gpu_debug_layers_gles {GPU_ANDROID_GLES_LAYER_NAME}")
    assert has(f"setprop debug.gles.layers {GPU_ANDROID_GLES_LAYER_NAME}")
    assert has(f"setprop debug.perfcattle.capture_dir {GLES_REMOTE_DIR}")
    assert has("setprop debug.perfcattle.frames 2")
    assert has("setprop debug.perfcattle.wait_trigger 0")
    assert has("setprop debug.perfcattle.trigger ''")
    assert has("setprop debug.perfcattle.cancel ''")
    # A GLES capture must not configure the Vulkan debug layer keys.
    assert not has("settings put global gpu_debug_layers ")
    assert not has("settings get global gpu_debug_layers ")
    assert not has("settings delete global gpu_debug_layers ")
    assert not has("com.perfcattle.gpulayer")
    assert not has(GPU_ANDROID_LAYER_NAME)
    _assert_gles_cleanup_ran(fake)
    assert any(
        f"settings get global {key}" in call
        for call in joined
        for key in ANDROID_GLES_DEBUG_SETTINGS
    )
    assert has("getprop debug.gles.layers")
    assert has(f"am start -n {GLES_PACKAGE}/android.app.NativeActivity")


GLES_PRIOR_SETTINGS = {
    "enable_gpu_debug_layers": "0",
    "gpu_debug_app": "com.old.glesapp",
    "gpu_debug_layer_app": "com.old.gleslayer",
    "gpu_debug_layers_gles": "libGLESLayer_old_sentinel.so",
}
GLES_PRIOR_PROPS = {
    "debug.gles.layers": "libGLESLayer_old_sentinel.so",
    "debug.perfcattle.capture_dir": "/data/local/tmp/gles_sentinel",
    "debug.perfcattle.frames": "9",
    "debug.perfcattle.wait_trigger": "0",
    "debug.perfcattle.trigger": "0",
    "debug.perfcattle.cancel": "0",
    "debug.perfcattle.gpu_timing": "0",
}


def test_gles_capture_restores_sentinels_and_keeps_vulkan_key(tmp_path, gles_apks):
    layer, _app = gles_apks
    fake = FakeAdb(
        capture_document=_gles_document(), pccap=GLES_PCCAP_BYTES
    )
    fake.settings.update(GLES_PRIOR_SETTINGS)
    fake.settings["gpu_debug_layers"] = "VK_LAYER_perfcattle_untouched_sentinel"
    fake.custom_props.update(GLES_PRIOR_PROPS)
    out = tmp_path / "out"
    controller = AndroidGpuController(
        api="gles", runner=fake, sleep=lambda _s: None
    )

    result = controller.capture(
        SERIAL, GLES_PACKAGE, layer, out, timeout=5.0
    )

    assert result.complete is True
    assert result.cleanup["ok"] is True, result.cleanup
    assert result.snapshot["settings"] == GLES_PRIOR_SETTINGS
    assert result.snapshot["properties"] == GLES_PRIOR_PROPS
    assert result.cleanup["snapshot"]["settings"] == GLES_PRIOR_SETTINGS
    assert result.cleanup["snapshot"]["properties"] == GLES_PRIOR_PROPS
    for key, value in GLES_PRIOR_SETTINGS.items():
        assert fake.settings.get(key) == value, key
    for prop, value in GLES_PRIOR_PROPS.items():
        assert fake.custom_props.get(prop) == value, prop
    assert (
        fake.settings.get("gpu_debug_layers")
        == "VK_LAYER_perfcattle_untouched_sentinel"
    )
    joined = [" ".join(call) for call in fake.calls]
    assert any(
        f"settings put global gpu_debug_layers_gles {GPU_ANDROID_GLES_LAYER_NAME}"
        in call
        for call in joined
    )
    assert any(
        "settings put global gpu_debug_layers_gles libGLESLayer_old_sentinel.so"
        in call
        for call in joined
    )
    assert any("setprop debug.gles.layers libGLESLayer_old_sentinel.so" in call for call in joined)
    assert not any("settings put global gpu_debug_layers " in call for call in joined)
    assert not any(
        "settings put global gpu_debug_layers VK_LAYER_perfcattle_untouched_sentinel"
        in call
        for call in joined
    )


def test_gles_capture_restores_sentinels_on_failure_and_timeout(tmp_path, gles_apks):
    layer, _app = gles_apks
    fake = FakeAdb(
        capture_document=_gles_document(), pccap=GLES_PCCAP_BYTES
    )
    fake.settings.update(GLES_PRIOR_SETTINGS)
    fake.settings["gpu_debug_layers"] = "VK_LAYER_perfcattle_untouched_sentinel"
    fake.custom_props.update(GLES_PRIOR_PROPS)
    fake.fail = lambda args, text: (
        Result(1, "", "setprop failed")
        if "setprop debug.perfcattle.frames 1" in text
        else None
    )
    controller = AndroidGpuController(
        api="gles", runner=fake, sleep=lambda _s: None
    )
    with pytest.raises(AndroidGpuError, match="setprop failed") as excinfo:
        controller.capture(
            SERIAL, GLES_PACKAGE, layer, tmp_path / "out", timeout=5.0
        )
    assert excinfo.value.cleanup["ok"] is True
    for key, value in GLES_PRIOR_SETTINGS.items():
        assert fake.settings.get(key) == value, key
    for prop, value in GLES_PRIOR_PROPS.items():
        assert fake.custom_props.get(prop) == value, prop
    assert (
        fake.settings.get("gpu_debug_layers")
        == "VK_LAYER_perfcattle_untouched_sentinel"
    )

    # Timeout path with previously-unset GLES state leaves it cleared.
    timeout_fake = FakeAdb(json_ready_after=10_000)
    timeout_fake.fail = lambda args, text: (
        Result(1, b"", b"No such file or directory")
        if "cat files/perfcattle/capture.json" in text
        else None
    )
    ticks = iter([0.0, 0.02, 0.04, 0.06, 10.0])
    timeout_controller = AndroidGpuController(
        api="gles",
        runner=timeout_fake,
        sleep=lambda _s: None,
        clock=lambda: next(ticks, 10.0),
    )
    with pytest.raises(AndroidGpuError, match="timed out") as excinfo:
        timeout_controller.capture(
            SERIAL, GLES_PACKAGE, layer, tmp_path / "out2", timeout=0.05
        )
    assert excinfo.value.cleanup["ok"] is True
    _assert_gles_cleanup_ran(timeout_fake)
    assert timeout_fake.settings.get("gpu_debug_layers") is None


def test_gles_cleanup_clears_unset_keys_and_infers_gles_snapshot(tmp_path):
    fake = FakeAdb()
    fake.settings = {
        key: "old" for key in ANDROID_GLES_DEBUG_SETTINGS
    }
    fake.settings["gpu_debug_layers"] = "VK_LAYER_untouched"
    fake.custom_props = {prop: "old" for prop in ANDROID_GLES_PROPS}
    controller = AndroidGpuController(
        api="gles", runner=fake, sleep=lambda _s: None
    )
    result = controller.cleanup(SERIAL, GLES_PACKAGE, remote_dir=GLES_REMOTE_DIR)
    assert result["ok"] is True, result
    assert result["verified"]["settings"] == {
        key: "null" for key in ANDROID_GLES_DEBUG_SETTINGS
    }
    assert result["verified"]["props"] == {
        prop: "" for prop in ANDROID_GLES_PROPS
    }
    _assert_gles_cleanup_ran(fake)
    assert fake.settings.get("gpu_debug_layers") == "VK_LAYER_untouched"

    # A cleanup on a default (Vulkan) controller infers GLES from a GLES
    # snapshot and restores it exactly.
    infer_fake = FakeAdb()
    infer_fake.settings.update(GLES_PRIOR_SETTINGS)
    infer_fake.settings["gpu_debug_layers"] = "VK_LAYER_untouched"
    infer_fake.custom_props.update(GLES_PRIOR_PROPS)
    snapshot = {
        "settings": dict(GLES_PRIOR_SETTINGS),
        "properties": dict(GLES_PRIOR_PROPS),
    }
    infer_fake.settings = {
        key: "mutated" for key in ANDROID_GLES_DEBUG_SETTINGS
    }
    infer_fake.settings["gpu_debug_layers"] = "VK_LAYER_untouched"
    infer_fake.custom_props = {prop: "mutated" for prop in ANDROID_GLES_PROPS}
    inferred = make_controller(infer_fake).cleanup(
        SERIAL, GLES_PACKAGE, snapshot=snapshot
    )
    assert inferred["ok"] is True, inferred
    for key, value in GLES_PRIOR_SETTINGS.items():
        assert infer_fake.settings.get(key) == value, key
    for prop, value in GLES_PRIOR_PROPS.items():
        assert infer_fake.custom_props.get(prop) == value, prop
    assert infer_fake.settings.get("gpu_debug_layers") == "VK_LAYER_untouched"


def test_gles_capture_rejects_wrong_api_sidecar_and_cleans_up(tmp_path, gles_apks):
    layer, _app = gles_apks
    fake = FakeAdb(
        capture_document=_document(api="vulkan"), pccap=GLES_PCCAP_BYTES
    )
    fake.settings.update(GLES_PRIOR_SETTINGS)
    fake.custom_props.update(GLES_PRIOR_PROPS)
    controller = AndroidGpuController(
        api="gles", runner=fake, sleep=lambda _s: None
    )
    with pytest.raises(AndroidGpuError, match="expected api 'gles'") as excinfo:
        controller.capture(
            SERIAL, GLES_PACKAGE, layer, tmp_path / "out", timeout=5.0
        )
    assert excinfo.value.stage == "validate"
    assert excinfo.value.cleanup["ok"] is True
    assert not (tmp_path / "out" / "capture.pccap").exists()
    for key, value in GLES_PRIOR_SETTINGS.items():
        assert fake.settings.get(key) == value, key
    for prop, value in GLES_PRIOR_PROPS.items():
        assert fake.custom_props.get(prop) == value, prop


def test_capture_rejects_truncated_pccap_even_with_complete_sidecar(tmp_path, apks):
    layer, _app = apks
    doc = _document()
    fake = FakeAdb(
        capture_document=doc,
        pccap=encode_capture_binary(doc, truncate=12),
    )
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="invalid capture") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert excinfo.value.stage == "validate"
    assert not (tmp_path / "out" / "capture.pccap").exists()
    assert excinfo.value.cleanup["ok"] is True
    _assert_cleanup_ran(fake)


def test_capture_rejects_stale_complete_sidecar_with_incomplete_binary(tmp_path, apks):
    layer, _app = apks
    doc = _document()
    fake = FakeAdb(
        capture_document=doc,
        pccap=encode_capture_binary({**doc, "complete": False}, end_complete=False),
    )
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="invalid capture") as excinfo:
        controller.capture(SERIAL, PACKAGE, layer, tmp_path / "out", timeout=5.0)
    assert excinfo.value.stage == "validate"
    assert not (tmp_path / "out" / "capture.pccap").exists()
    assert excinfo.value.cleanup["ok"] is True


def test_remote_dir_validation_rejects_unsafe_values(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    controller = make_controller(fake)
    for bad in (
        "relative/path",
        "/data/user/0/com.x/../escape",
        "/data/user/0/com.x//double",
        "/data/user/0/com.x/;rm -rf /",
        "/data/user/0/com.x/a b",
        "",
    ):
        with pytest.raises(ValueError, match="remote capture directory"):
            controller.capture(
                SERIAL, PACKAGE, layer, tmp_path / "out", remote_dir=bad
            )
    assert fake.calls == []


def test_gles_capture_pulls_thumbnail_and_rejects_traversal(tmp_path, gles_apks):
    layer, app = gles_apks
    rgba = bytes(
        [10, 20, 30, 255, 40, 50, 60, 255, 70, 80, 90, 255, 100, 110, 120, 255]
    )
    doc = _gles_document(
        thumbnail={
            "file": "thumbnail.rgba",
            "width": 2,
            "height": 2,
            "format": "rgba8",
        }
    )
    pccap = encode_capture_binary(doc)
    fake = FakeAdb(
        capture_document=doc,
        pccap=pccap,
        extra_files={"thumbnail.rgba": rgba},
    )
    out = tmp_path / "out"
    controller = AndroidGpuController(
        api="gles", runner=fake, sleep=lambda _s: None
    )
    result = controller.capture(
        SERIAL, GLES_PACKAGE, layer, out, app_apk=app, frames=1, timeout=5.0
    )
    assert result.complete is True
    assert (out / "thumbnail.rgba").read_bytes() == rgba
    joined = [" ".join(call) for call in fake.calls]
    assert any(
        "rm -f" in call and "thumbnail.rgba" in call and "thumbnail.png" in call
        for call in joined
    )

    # PNG thumbnail path.
    png_doc = _gles_document(
        thumbnail={
            "file": "thumbnail.png",
            "width": 2,
            "height": 2,
            "format": "png",
        }
    )
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    fake_png = FakeAdb(
        capture_document=png_doc,
        pccap=encode_capture_binary(png_doc),
        extra_files={"thumbnail.png": png_bytes},
    )
    out_png = tmp_path / "out_png"
    controller_png = AndroidGpuController(
        api="gles", runner=fake_png, sleep=lambda _s: None
    )
    result_png = controller_png.capture(
        SERIAL,
        GLES_PACKAGE,
        layer,
        out_png,
        app_apk=app,
        frames=1,
        timeout=5.0,
    )
    assert result_png.complete is True
    assert (out_png / "thumbnail.png").read_bytes() == png_bytes

    # A traversal name in thumbnail metadata is never pulled or written.
    traversal_doc = _gles_document(
        thumbnail={
            "file": "../evil.png",
            "width": 2,
            "height": 2,
            "format": "png",
        }
    )
    fake_bad = FakeAdb(
        capture_document=traversal_doc,
        pccap=encode_capture_binary(traversal_doc),
        extra_files={"evil.png": b"evil"},
    )
    out_bad = tmp_path / "bad" / "out"
    controller_bad = AndroidGpuController(
        api="gles", runner=fake_bad, sleep=lambda _s: None
    )
    result_bad = controller_bad.capture(
        SERIAL,
        GLES_PACKAGE,
        layer,
        out_bad,
        app_apk=app,
        frames=1,
        timeout=5.0,
    )
    assert result_bad.complete is True
    assert not (tmp_path / "bad" / "evil.png").exists()
    assert not (out_bad / "evil.png").exists()
    assert all("evil.png" not in " ".join(call) for call in fake_bad.calls)


@pytest.mark.parametrize("failure", ["write", "replace"])
def test_gles_thumbnail_write_failure_is_non_fatal(
    tmp_path, gles_apks, monkeypatch, failure
):
    layer, app = gles_apks
    rgba = bytes(
        [10, 20, 30, 255, 40, 50, 60, 255, 70, 80, 90, 255, 100, 110, 120, 255]
    )
    doc = _gles_document(
        thumbnail={
            "file": "thumbnail.rgba",
            "width": 2,
            "height": 2,
            "format": "rgba8",
        }
    )
    fake = FakeAdb(
        capture_document=doc,
        pccap=encode_capture_binary(doc),
        extra_files={"thumbnail.rgba": rgba},
    )
    out = tmp_path / ("out_" + failure)
    if failure == "write":
        original_write_bytes = Path.write_bytes

        def failing_write_bytes(self, data, *args, **kwargs):
            if self.name.startswith("thumbnail"):
                raise OSError("No space left on device")
            return original_write_bytes(self, data, *args, **kwargs)

        monkeypatch.setattr(Path, "write_bytes", failing_write_bytes)
    else:
        original_replace = os.replace

        def failing_replace(src, dst, *args, **kwargs):
            if Path(dst).name.startswith("thumbnail."):
                raise OSError("No space left on device")
            return original_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", failing_replace)

    controller = AndroidGpuController(
        api="gles", runner=fake, sleep=lambda _s: None
    )
    result = controller.capture(
        SERIAL, GLES_PACKAGE, layer, out, app_apk=app, frames=1, timeout=5.0
    )
    assert result.complete is True
    assert (out / "capture.pccap").is_file()
    assert (out / "capture.json").is_file()
    assert not (out / "thumbnail.rgba").exists()
    assert not (out / "thumbnail.rgba.tmp").exists()


# ------------------------------------------------------- trigger / cancel


def test_trigger_and_cancel_methods_validate_device_and_set_props():
    fake = FakeAdb()
    controller = make_controller(fake)

    triggered = controller.trigger(SERIAL)
    assert triggered == {
        "ok": True,
        "action": "trigger",
        "serial": SERIAL,
        "property": "debug.perfcattle.trigger",
        "value": "1",
        "error": "",
    }
    assert fake.custom_props["debug.perfcattle.trigger"] == "1"
    assert [
        "adb",
        "-s",
        SERIAL,
        "shell",
        "setprop debug.perfcattle.trigger 1",
    ] in fake.calls

    cancelled = controller.cancel()
    assert cancelled["ok"] is True
    assert cancelled["action"] == "cancel"
    assert cancelled["serial"] == SERIAL
    assert cancelled["property"] == "debug.perfcattle.cancel"
    assert cancelled["error"] == ""
    assert fake.custom_props["debug.perfcattle.cancel"] == "1"

    with pytest.raises(ValueError, match="invalid Android device serial"):
        controller.trigger("bad serial!")
    with pytest.raises(AndroidGpuError, match="not connected|online"):
        controller.cancel("OTHER")

    fake.fail = lambda args, text: (
        Result(1, "", "permission denied")
        if "setprop debug.perfcattle.trigger 1" in text
        else None
    )
    with pytest.raises(AndroidGpuError, match="permission denied") as excinfo:
        controller.trigger(SERIAL)
    assert excinfo.value.stage == "trigger"


def test_capture_wait_trigger_auto_triggers_after_delay_and_cleans_up(
    tmp_path, apks
):
    layer, app = apks
    fake = FakeAdb()
    sleeps = []
    controller = make_controller(fake, sleep=lambda seconds: sleeps.append(seconds))
    out = tmp_path / "out"

    result = controller.capture(
        SERIAL,
        PACKAGE,
        layer,
        out,
        app_apk=app,
        frames=1,
        timeout=5.0,
        wait_trigger=True,
        trigger_delay_ms=250,
    )

    assert isinstance(result, AndroidGpuCapture)
    assert result.complete is True
    assert result.wait_trigger is True
    assert result.triggered is True
    assert result.device["wait_trigger"] is True
    assert result.device["trigger_delay_ms"] == 250
    assert sleeps == [0.25]
    assert result.cleanup["ok"] is True

    joined = [" ".join(call) for call in fake.calls]
    assert any("setprop debug.perfcattle.wait_trigger 1" in c for c in joined)
    assert any("setprop debug.perfcattle.trigger ''" in c for c in joined)
    assert any("setprop debug.perfcattle.cancel ''" in c for c in joined)
    start_index = next(
        i
        for i, call in enumerate(joined)
        if f"am start -n {PACKAGE}/android.app.NativeActivity" in call
    )
    wait_index = next(
        i for i, call in enumerate(joined) if "setprop debug.perfcattle.wait_trigger 1" in call
    )
    trigger_index = next(
        i for i, call in enumerate(joined) if "setprop debug.perfcattle.trigger 1" in call
    )
    assert wait_index < start_index < trigger_index
    # Cleanup restores the (unset) prior values for all properties including
    # the new control properties.
    _assert_cleanup_ran(fake)


def test_capture_wait_trigger_restores_sentinels_and_manual_mode(tmp_path, apks):
    layer, app = apks
    fake = FakeAdb()
    _seed_prior_state(fake)
    sleeps = []
    controller = make_controller(fake, sleep=lambda seconds: sleeps.append(seconds))
    out = tmp_path / "out"

    result = controller.capture(
        SERIAL,
        PACKAGE,
        layer,
        out,
        app_apk=app,
        timeout=5.0,
        wait_trigger=True,
        trigger_delay_ms=0,
    )
    assert result.complete is True
    assert result.triggered is True
    assert sleeps == [0.0]
    assert result.snapshot["properties"] == PRIOR_PROPS
    assert result.cleanup["ok"] is True
    _assert_prior_state_restored(fake)

    # Negative delay leaves triggering to the caller: no trigger prop write.
    manual_fake = FakeAdb()
    manual_controller = make_controller(manual_fake)
    manual_result = manual_controller.capture(
        SERIAL,
        PACKAGE,
        layer,
        tmp_path / "out-manual",
        app_apk=app,
        timeout=5.0,
        wait_trigger=True,
        trigger_delay_ms=-1,
    )
    assert manual_result.complete is True
    assert manual_result.wait_trigger is True
    assert manual_result.triggered is False
    joined = [" ".join(call) for call in manual_fake.calls]
    assert any("setprop debug.perfcattle.wait_trigger 1" in c for c in joined)
    assert not any("setprop debug.perfcattle.trigger 1" in c for c in joined)


def test_capture_validates_wait_trigger_arguments(tmp_path, apks):
    layer, _app = apks
    fake = FakeAdb()
    controller = make_controller(fake)
    with pytest.raises(ValueError, match="wait_trigger"):
        controller.capture(
            SERIAL, PACKAGE, layer, tmp_path / "out", wait_trigger="yes"
        )
    for bad in (True, "10", 1.5, None):
        with pytest.raises(ValueError, match="trigger_delay_ms"):
            controller.capture(
                SERIAL,
                PACKAGE,
                layer,
                tmp_path / "out",
                wait_trigger=True,
                trigger_delay_ms=bad,
            )
    assert fake.calls == []


def test_capture_cancel_event_sets_cancel_prop_and_surfaces_warning(
    tmp_path, apks
):
    layer, _app = apks
    cancel = threading.Event()
    cancel.set()
    warning_doc = _document(complete=False, warnings=[CAPTURE_CANCELLED_WARNING])
    fake = FakeAdb(capture_document=warning_doc)
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="cancelled") as excinfo:
        controller.capture(
            SERIAL,
            PACKAGE,
            layer,
            tmp_path / "out",
            timeout=5.0,
            cancel_event=cancel,
        )
    assert excinfo.value.stage == "cancel"
    assert CAPTURE_CANCELLED_WARNING in str(excinfo.value)
    assert excinfo.value.cleanup["ok"] is True
    joined = [" ".join(call) for call in fake.calls]
    assert any("setprop debug.perfcattle.cancel 1" in c for c in joined)
    _assert_cleanup_ran(fake)


def test_capture_cancel_event_interrupts_trigger_delay(tmp_path, apks):
    layer, _app = apks
    cancel = threading.Event()
    cancel.set()
    fake = FakeAdb()
    controller = make_controller(fake)
    with pytest.raises(AndroidGpuError, match="cancelled") as excinfo:
        controller.capture(
            SERIAL,
            PACKAGE,
            layer,
            tmp_path / "out",
            timeout=5.0,
            cancel_event=cancel,
            wait_trigger=True,
            trigger_delay_ms=1000,
        )
    assert excinfo.value.stage == "cancel"
    assert excinfo.value.cleanup["ok"] is True
    joined = [" ".join(call) for call in fake.calls]
    assert any("setprop debug.perfcattle.wait_trigger 1" in c for c in joined)
    assert any("setprop debug.perfcattle.cancel 1" in c for c in joined)
    assert not any("setprop debug.perfcattle.trigger 1" in c for c in joined)
    _assert_cleanup_ran(fake)


def test_capture_surfaces_cancel_warning_and_incomplete_sidecar_fast(
    tmp_path, apks
):
    layer, _app = apks

    # A sidecar with the deterministic cancel warning surfaces as cancelled.
    cancelled_fake = FakeAdb(
        capture_document=_document(
            complete=False, warnings=["capture cancelled by user"]
        )
    )
    controller = make_controller(cancelled_fake)
    with pytest.raises(AndroidGpuError, match="cancelled") as excinfo:
        controller.capture(
            SERIAL, PACKAGE, layer, tmp_path / "out-cancelled", timeout=5.0
        )
    assert excinfo.value.stage == "cancel"
    assert CAPTURE_CANCELLED_WARNING in str(excinfo.value)
    assert excinfo.value.cleanup["ok"] is True
    _assert_cleanup_ran(cancelled_fake)

    # Any finalized complete=false sidecar fails fast as incomplete (it is
    # only written on finish and will never become complete).
    incomplete_fake = FakeAdb(
        capture_document=_document(
            complete=False,
            warnings=["capture stopped before all requested frames completed"],
        )
    )
    controller = make_controller(incomplete_fake)
    with pytest.raises(AndroidGpuError, match="incomplete") as excinfo:
        controller.capture(
            SERIAL, PACKAGE, layer, tmp_path / "out-incomplete", timeout=5.0
        )
    assert excinfo.value.stage == "validate"
    assert "capture stopped" in str(excinfo.value)
    assert excinfo.value.cleanup["ok"] is True
    _assert_cleanup_ran(incomplete_fake)


def test_capture_defer_cleanup_keeps_device_state_until_caller_cleanup(
    tmp_path, apks
):
    layer, _app = apks
    fake = FakeAdb(capture_document=_document(), pccap=PCCAP_BYTES)
    out = tmp_path / "out"
    controller = make_controller(fake)

    result = controller.capture(
        SERIAL, PACKAGE, layer, out, frames=1, defer_cleanup=True
    )

    assert result.complete is True
    assert result.cleanup["deferred"] is True
    assert result.cleanup["force_stopped"] is False
    for key in ANDROID_GPU_DEBUG_SETTINGS:
        assert key in fake.settings, key
    for prop in (
        "debug.perfcattle.capture_dir",
        "debug.perfcattle.frames",
        "debug.perfcattle.wait_trigger",
    ):
        assert fake.custom_props.get(prop, "") != "", prop
    # Only the launch force-stop happened; cleanup has not force-stopped yet.
    assert fake.force_stops.count(PACKAGE) == 1

    cleanup = controller.cleanup(
        SERIAL,
        PACKAGE,
        snapshot=result.snapshot,
        api=result.api,
        force_stop=True,
    )
    assert cleanup["ok"] is True
    _assert_cleanup_ran(fake)
