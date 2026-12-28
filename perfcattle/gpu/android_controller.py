# -*- encoding: utf-8 -*-
"""Android Vulkan / GLES capture controllers over adb.

Drives the PerfCattle Android capture layers end-to-end. The backend is
selected explicitly with ``api="vulkan"`` (default) or ``api="gles"`` (on the
controller, ``capture``, or ``cleanup``); unknown APIs raise a
``ValueError`` and never fall back silently.

1. ``probe`` verifies the adb device is online and reports Android/Vulkan info.
2. ``capture`` deploys the layer APK (and optional target APK), creates a
   capture directory inside the target app's private files dir, configures the
   Android GPU debug layer settings and PerfCattle system properties for the
   selected API, launches the target, polls for ``capture.json``, pulls
   ``capture.pccap`` + ``capture.json`` (binary-safe via ``adb exec-out``),
   validates the capture with :mod:`perfcattle.gpu.schema` (including the
   expected ``api``), and always restores device state.
   * Vulkan touches ``enable_gpu_debug_layers``, ``gpu_debug_app``,
     ``gpu_debug_layers``, ``gpu_debug_layer_app`` plus
     ``debug.perfcattle.capture_dir``/``frames``/``wait_trigger``/
     ``trigger``/``cancel``.
   * GLES touches ``enable_gpu_debug_layers``, ``gpu_debug_app``,
     ``gpu_debug_layer_app``, ``gpu_debug_layers_gles`` plus
     ``debug.gles.layers`` and ``debug.perfcattle.capture_dir``/``frames``/
     ``wait_trigger``/``trigger``/``cancel``; the Vulkan
     ``gpu_debug_layers`` key is deliberately left untouched.

   Remote control: ``capture(wait_trigger=True)`` sets
   ``debug.perfcattle.wait_trigger=1`` before launch and sets
   ``debug.perfcattle.trigger=1`` after ``trigger_delay_ms`` (>= 0; a negative
   delay leaves triggering to a manual :meth:`trigger` call). A
   ``cancel_event`` sets ``debug.perfcattle.cancel=1`` (with a short grace for
   the layer to finalize) and raises ``AndroidGpuError`` with stage ``cancel``;
   methods :meth:`trigger` and :meth:`cancel` set those properties directly.
   Cancelling an active capture yields an incomplete capture with warning
   ``capture cancelled by user``; the polling loop surfaces that warning (and
   any finalized ``complete=false`` sidecar) immediately instead of waiting for
   the timeout.
3. Before changing device state, ``capture`` snapshots the API's debug
   settings and properties. ``cleanup`` restores the exact prior values
   (deleting/clearing values that were previously unset), removes the
   on-device capture files, force-stops the target, and verifies the restored
   state. Calling ``cleanup`` directly without a snapshot performs an explicit
   destructive cleanup (clears those keys) for dedicated test devices.

   The snapshot is also written atomically to
   ``<output_dir>/device-state-snapshot.json`` *before* any device mutation is
   attempted. The file is retained on success, failure, timeout, and
   cancellation (never deleted), and its path is reported in
   ``AndroidGpuCapture.snapshot_file`` and ``cleanup["snapshot_file"]``. If a
   capture is interrupted before cleanup can restore state, restore the exact
   prior values manually with::

       gpu_android cleanup --package <package> \\
           --snapshot <output_dir>/device-state-snapshot.json

   or (in Python) by loading that JSON and passing it as ``snapshot=`` to
   :meth:`AndroidGpuController.cleanup`.

All adb invocations go through an injectable runner so tests never need a
device. Commands are executed without a shell on the host, with timeouts.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from perfcattle.core.subprocess_utils import run_hidden
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from logzero import logger

from perfcattle.gpu.schema import (
    CAPTURE_BINARY_FILENAME,
    CAPTURE_SIDECAR_FILENAME,
    CaptureSchemaError,
    THUMBNAIL_FILENAMES,
    THUMBNAIL_PNG_FILENAME,
    THUMBNAIL_RGBA_FILENAME,
    capture_thumbnail_info,
    load_capture_json,
    parse_capture_binary,
    summarize_capture,
    validate_capture,
    validate_capture_pair,
)

SUPPORTED_ANDROID_APIS = ("vulkan", "gles")
DEFAULT_ANDROID_API = "vulkan"

GPU_ANDROID_LAYER_NAME = "VK_LAYER_perfcattle_capture"
GPU_ANDROID_LAYER_PACKAGE = "com.perfcattle.gpulayer"
GPU_ANDROID_GLES_LAYER_NAME = "libGLESLayer_perfcattle_capture.so"
GPU_ANDROID_GLES_LAYER_PACKAGE = "com.perfcattle.gleslayer"
GPU_ANDROID_DEFAULT_ACTIVITY = "android.app.NativeActivity"
ANDROID_LAYER_APK_FILENAMES = {
    "vulkan": "perfcattle-gpulayer.apk",
    "gles": "perfcattle-gleslayer.apk",
}
_ENV_ANDROID_GPU_DIR = "PERFCATTLE_ANDROID_GPU_DIR"

# Vulkan debug layer settings/properties (kept as the default API).
ANDROID_GPU_DEBUG_SETTINGS = (
    "enable_gpu_debug_layers",
    "gpu_debug_app",
    "gpu_debug_layers",
    "gpu_debug_layer_app",
)
ANDROID_CAPTURE_PROPS = (
    "debug.perfcattle.capture_dir",
    "debug.perfcattle.frames",
    "debug.perfcattle.wait_trigger",
    "debug.perfcattle.trigger",
    "debug.perfcattle.cancel",
)
# GLES debug layer settings/properties. GLES captures deliberately do not touch
# the Vulkan gpu_debug_layers key, so both backends stay independent.
ANDROID_GLES_DEBUG_SETTINGS = (
    "enable_gpu_debug_layers",
    "gpu_debug_app",
    "gpu_debug_layer_app",
    "gpu_debug_layers_gles",
)
ANDROID_GLES_PROPS = (
    "debug.gles.layers",
    "debug.perfcattle.capture_dir",
    "debug.perfcattle.frames",
    "debug.perfcattle.wait_trigger",
    "debug.perfcattle.trigger",
    "debug.perfcattle.cancel",
    "debug.perfcattle.gpu_timing",
)
ANDROID_API_SETTINGS = {
    "vulkan": ANDROID_GPU_DEBUG_SETTINGS,
    "gles": ANDROID_GLES_DEBUG_SETTINGS,
}
ANDROID_API_PROPS = {
    "vulkan": ANDROID_CAPTURE_PROPS,
    "gles": ANDROID_GLES_PROPS,
}
GPU_ANDROID_MAX_FRAMES = 1000
SNAPSHOT_BACKUP_FILENAME = "device-state-snapshot.json"
# Deterministic warning the layers write into capture.json when a capture is
# cancelled while active. Controllers detect it to surface cancellation
# promptly (and treat a finalized complete=false sidecar as incomplete).
CAPTURE_CANCELLED_WARNING = "capture cancelled by user"

_PCCAP_MAGIC = b"PCGPUCAP"
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_SAFE_SHELL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_./:@%+=,-]+$")
_REMOTE_DIR_RE = re.compile(r"^/[A-Za-z0-9_./@%+=,-]+$")

_REJECT_JSON_CONSTANTS = object()


class AndroidGpuError(RuntimeError):
    """Raised when an Android GPU capture operation fails."""

    def __init__(
        self, message, *, stage="", cleanup=None, returncode=None, snapshot_file=""
    ):
        super().__init__(message)
        self.stage = stage
        self.cleanup = dict(cleanup or {})
        self.returncode = returncode
        self.snapshot_file = snapshot_file


@dataclass
class AndroidGpuCapture:
    """Result of one Android Vulkan/GLES capture."""

    complete: bool = False
    api: str = ""
    capture_dir: str = ""
    json_path: str = ""
    summary: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    resources: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    cleanup: dict = field(default_factory=dict)
    snapshot: dict = field(default_factory=dict)
    snapshot_file: str = ""
    device: dict = field(default_factory=dict)
    error: str = ""
    wait_trigger: bool = False
    triggered: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def _reject_json_constant(value):
    raise ValueError(f"non-standard JSON constant not allowed: {value}")


def _decode(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _to_bytes(value) -> bytes:
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return str(value).encode("utf-8")


def _shell_quote(value) -> str:
    """Quotes a shell-bound value only when it is not a safe literal."""
    text = "" if value is None else str(value)
    if _SAFE_SHELL_TOKEN_RE.match(text):
        return text
    return "'" + text.replace("'", "'\\''") + "'"


def _normalize_setting(value):
    text = _decode(value).strip()
    return None if text in ("", "null") else text


def _normalize_prop(value):
    text = _decode(value).strip()
    return None if text in ("", "null") else text


def _validate_api(api) -> str:
    if api is None:
        return DEFAULT_ANDROID_API
    text = str(api)
    if text not in SUPPORTED_ANDROID_APIS:
        raise ValueError(
            f"unsupported Android GPU API {api!r} "
            f"(supported: {', '.join(SUPPORTED_ANDROID_APIS)})"
        )
    return text


def _android_layer_candidate_dirs():
    """Return directories that may contain the packaged Android layer APKs."""
    dirs = []
    env_dir = os.environ.get(_ENV_ANDROID_GPU_DIR)
    if env_dir:
        dirs.append(Path(os.path.expanduser(env_dir)))
    package_dir = Path(__file__).resolve().parent
    repo_root = package_dir.parents[1]
    meipass = getattr(sys, "_MEIPASS", None)
    frozen = getattr(sys, "frozen", False)
    if meipass:
        base = Path(meipass)
        dirs.extend(
            [
                base / "assets" / "android" / "gpu",
                base / "perfcattle" / "assets" / "android" / "gpu",
                base / "native" / "gpu_engine" / "android",
            ]
        )
    if frozen:
        exe_dir = Path(sys.executable).resolve().parent
        dirs.extend(
            [
                exe_dir / "_internal" / "assets" / "android" / "gpu",
                exe_dir / "_internal" / "perfcattle" / "assets" / "android" / "gpu",
                exe_dir / "_internal" / "native" / "gpu_engine" / "android",
                exe_dir / "assets" / "android" / "gpu",
            ]
        )
    dirs.extend(
        [
            repo_root / "native" / "build" / "android",
            repo_root / "dist" / "android",
            package_dir.parent / "assets" / "android" / "gpu",
            Path.cwd() / "native" / "build" / "android",
            Path.cwd() / "dist" / "android",
        ]
    )
    unique = []
    seen = set()
    for directory in dirs:
        try:
            key = os.path.normcase(os.path.abspath(str(directory)))
        except OSError:
            key = str(directory)
        if key in seen:
            continue
        seen.add(key)
        unique.append(directory)
    return unique


def android_layer_apk_path(api="vulkan", explicit=None):
    """Locate the Android capture layer APK for ``api`` (vulkan/gles).

    ``explicit`` wins when supplied. Otherwise packaged assets, the repository
    native build output and ``PERFCATTLE_ANDROID_GPU_DIR`` are searched.
    Raises :class:`FileNotFoundError` with the searched locations when missing.
    """
    api_value = _validate_api(api)
    if explicit is not None and str(explicit).strip():
        path = Path(os.path.expanduser(str(explicit)))
        if not path.is_file():
            raise FileNotFoundError(
                "Android GPU layer APK not found: {}".format(path)
            )
        return str(path)
    filename = ANDROID_LAYER_APK_FILENAMES[api_value]
    searched = []
    for directory in _android_layer_candidate_dirs():
        candidate = directory / filename
        searched.append(str(candidate))
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    raise FileNotFoundError(
        "Android GPU layer APK '{}' not found; searched: {}".format(
            filename, ", ".join(searched)
        )
    )


def _api_settings(api: str) -> tuple:
    return ANDROID_API_SETTINGS[_validate_api(api)]


def _api_props(api: str) -> tuple:
    return ANDROID_API_PROPS[_validate_api(api)]


def _unset_snapshot(api: str = DEFAULT_ANDROID_API) -> dict:
    return {
        "settings": {key: None for key in _api_settings(api)},
        "properties": {prop: None for prop in _api_props(api)},
    }


def _normalize_snapshot(snapshot, api: str = DEFAULT_ANDROID_API) -> dict:
    api_value = _validate_api(api)
    normalized = _unset_snapshot(api_value)
    if snapshot is None:
        return normalized
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a mapping with settings/properties")
    settings = snapshot.get("settings") or {}
    properties = snapshot.get("properties") or {}
    if not isinstance(settings, dict) or not isinstance(properties, dict):
        raise ValueError("snapshot settings/properties must be mappings")
    for key in _api_settings(api_value):
        if key in settings:
            value = settings[key]
            normalized["settings"][key] = (
                None if value is None else _normalize_setting(value)
            )
    for prop in _api_props(api_value):
        if prop in properties:
            value = properties[prop]
            normalized["properties"][prop] = (
                None if value is None else _normalize_prop(value)
            )
    return normalized


def _infer_api_from_snapshot(snapshot, fallback: str = DEFAULT_ANDROID_API) -> str:
    if not isinstance(snapshot, dict):
        return fallback
    settings = snapshot.get("settings") or {}
    properties = snapshot.get("properties") or {}
    if not isinstance(settings, dict) or not isinstance(properties, dict):
        return fallback
    has_gles = "gpu_debug_layers_gles" in settings or "debug.gles.layers" in properties
    has_vulkan = "gpu_debug_layers" in settings
    if has_gles and not has_vulkan:
        return "gles"
    if has_vulkan and not has_gles:
        return "vulkan"
    return fallback


def _capture_settings(api: str, package: str) -> dict:
    if api == "gles":
        return {
            "enable_gpu_debug_layers": "1",
            "gpu_debug_app": package,
            "gpu_debug_layer_app": GPU_ANDROID_GLES_LAYER_PACKAGE,
            "gpu_debug_layers_gles": GPU_ANDROID_GLES_LAYER_NAME,
        }
    return {
        "enable_gpu_debug_layers": "1",
        "gpu_debug_app": package,
        "gpu_debug_layers": GPU_ANDROID_LAYER_NAME,
        "gpu_debug_layer_app": GPU_ANDROID_LAYER_PACKAGE,
    }


def _capture_properties(api: str, remote_dir: str, frames: int,
                        wait_trigger=False, gpu_timing=False) -> list:
    """Properties set before launch.

    wait_trigger is always written ("1" for wait mode, "0" for the legacy
    immediate-start behavior); trigger and cancel are cleared so a stale value
    from an earlier run can never affect this capture.
    """
    if api == "gles":
        properties = [
            ("debug.gles.layers", GPU_ANDROID_GLES_LAYER_NAME),
            ("debug.perfcattle.capture_dir", remote_dir),
            ("debug.perfcattle.frames", frames),
            ("debug.perfcattle.gpu_timing", "1" if gpu_timing else ""),
        ]
    else:
        properties = [
            ("debug.perfcattle.capture_dir", remote_dir),
            ("debug.perfcattle.frames", frames),
        ]
    properties.extend(
        [
            ("debug.perfcattle.wait_trigger", "1" if wait_trigger else "0"),
            ("debug.perfcattle.trigger", ""),
            ("debug.perfcattle.cancel", ""),
        ]
    )
    return properties


def _run_as_relative_dir(package: str, remote_dir: str) -> str:
    prefix = f"/data/user/0/{package}/"
    if remote_dir.startswith(prefix) and len(remote_dir) > len(prefix):
        return remote_dir[len(prefix):]
    return remote_dir


class AndroidGpuController:
    """Probe/deploy/capture/cleanup driver for Android Vulkan/GLES captures."""

    DEFAULT_POLL_INTERVAL = 0.2
    DEFAULT_COMMAND_TIMEOUT = 30.0

    def __init__(
        self,
        adb="adb",
        *,
        api=DEFAULT_ANDROID_API,
        runner=None,
        sleep=time.sleep,
        clock=time.monotonic,
        poll_interval=DEFAULT_POLL_INTERVAL,
        command_timeout=DEFAULT_COMMAND_TIMEOUT,
    ):
        self.adb = str(adb)
        self.api = _validate_api(api)
        self._runner = runner if runner is not None else self._subprocess_runner
        self._sleep = sleep
        self._clock = clock
        self.poll_interval = max(0.005, float(poll_interval))
        self.command_timeout = max(0.1, float(command_timeout))

    # ------------------------------------------------------------ plumbing

    @staticmethod
    def _subprocess_runner(args, timeout=None):
        return run_hidden(
            list(args), capture_output=True, timeout=timeout, shell=False
        )

    def _adb_args(self, serial, *args):
        prefix = [self.adb]
        if serial:
            prefix.extend(["-s", str(serial)])
        prefix.extend(str(item) for item in args)
        return prefix

    def _run(self, args, *, timeout=None, stage="", allow_failure=False):
        try:
            result = self._runner(args, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise AndroidGpuError(
                f"adb command timed out after {timeout}s: {' '.join(args)}",
                stage=stage,
            ) from exc
        except OSError as exc:
            raise AndroidGpuError(
                f"failed to run adb executable '{self.adb}': {exc}", stage=stage
            ) from exc
        returncode = int(getattr(result, "returncode", 1))
        if returncode != 0 and not allow_failure:
            stderr = _decode(getattr(result, "stderr", b"")).strip()
            stdout = _decode(getattr(result, "stdout", b"")).strip()
            detail = stderr or stdout or f"exit code {returncode}"
            raise AndroidGpuError(
                f"adb command failed: {' '.join(args)}: {detail}",
                stage=stage,
                returncode=returncode,
            )
        return result

    def _shell(self, serial, command, *, timeout=None, stage="", allow_failure=False):
        return self._run(
            self._adb_args(serial, "shell", command),
            timeout=timeout or self.command_timeout,
            stage=stage,
            allow_failure=allow_failure,
        )

    def _getprop(self, serial, name, stage="probe") -> str:
        result = self._shell(
            serial, f"getprop {name}", timeout=self.command_timeout, stage=stage
        )
        return _decode(result.stdout).strip()

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _validate_package(package) -> str:
        text = "" if package is None else str(package)
        if not _PACKAGE_RE.match(text):
            raise ValueError(f"invalid Android package name: {package!r}")
        return text

    @staticmethod
    def _validate_serial(serial) -> str:
        text = "" if serial is None else str(serial)
        if not text or not _SERIAL_RE.match(text):
            raise ValueError(f"invalid Android device serial: {serial!r}")
        return text

    @staticmethod
    def _validate_frames(frames) -> int:
        if (
            isinstance(frames, bool)
            or not isinstance(frames, int)
            or frames <= 0
            or frames > GPU_ANDROID_MAX_FRAMES
        ):
            raise ValueError(
                f"frames must be an integer between 1 and {GPU_ANDROID_MAX_FRAMES}"
            )
        return frames

    @staticmethod
    def _validate_remote_dir(remote_dir) -> str:
        text = "" if remote_dir is None else str(remote_dir)
        if (
            not text
            or not _REMOTE_DIR_RE.match(text)
            or "//" in text
            or any(part in (".", "..") for part in text.split("/"))
        ):
            raise ValueError(f"invalid remote capture directory: {remote_dir!r}")
        return text

    @staticmethod
    def _validate_activity(activity) -> str:
        text = "" if activity is None else str(activity)
        if not text or any(ch.isspace() or ch in (";", "&", "|", "`", "$") for ch in text):
            raise ValueError(f"invalid Android activity name: {activity!r}")
        return text

    @staticmethod
    def _validate_timeout(timeout) -> float:
        try:
            value = float(timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be a number") from None
        if not value > 0:
            raise ValueError("timeout must be a positive number")
        return value

    def _list_devices(self) -> list[tuple[str, str]]:
        result = self._run(
            self._adb_args(None, "devices"),
            timeout=self.command_timeout,
            stage="devices",
        )
        devices = []
        for raw_line in _decode(result.stdout).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("List of devices attached") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                devices.append((parts[0], parts[1]))
        return devices

    def _select_serial(self, serial=None) -> str:
        devices = self._list_devices()
        online = [dev_serial for dev_serial, state in devices if state == "device"]
        if serial is not None:
            wanted = self._validate_serial(serial)
            if wanted in online:
                return wanted
            if any(dev_serial == wanted for dev_serial, _state in devices):
                raise AndroidGpuError(
                    f"Android device {wanted} is not online (adb state is not 'device')",
                    stage="devices",
                )
            raise AndroidGpuError(
                f"Android device {wanted} is not connected or online",
                stage="devices",
            )
        if not online:
            if devices:
                raise AndroidGpuError(
                    "no Android device is online (found: "
                    + ", ".join(f"{s}={st}" for s, st in devices)
                    + ")",
                    stage="devices",
                )
            raise AndroidGpuError("no Android device connected", stage="devices")
        if len(online) > 1:
            raise AndroidGpuError(
                "multiple Android devices connected ("
                + ", ".join(online)
                + "); pass serial explicitly",
                stage="devices",
            )
        return online[0]

    # --------------------------------------------------------------- probe

    def probe(self, serial=None) -> dict:
        selected = self._select_serial(serial)
        sdk_text = self._getprop(selected, "ro.build.version.sdk")
        release = self._getprop(selected, "ro.build.version.release")
        abi = self._getprop(selected, "ro.product.cpu.abi")
        model = self._getprop(selected, "ro.product.model")
        try:
            sdk_version = int(sdk_text)
        except (TypeError, ValueError):
            sdk_version = None

        vulkan_supported = False
        vulkan_device = ""
        vendor_id = None
        device_id = None
        vulkan_result = self._shell(
            selected,
            "cmd gpu vkjson",
            timeout=self.command_timeout,
            stage="probe",
            allow_failure=True,
        )
        vkjson_text = _decode(getattr(vulkan_result, "stdout", b"")).strip()
        if int(getattr(vulkan_result, "returncode", 1)) == 0 and vkjson_text:
            try:
                parsed = json.loads(vkjson_text)
            except ValueError:
                parsed = None
            devices = None
            if isinstance(parsed, dict):
                devices = parsed.get("devices")
            if isinstance(devices, list) and devices:
                vulkan_supported = True
                first = devices[0] if isinstance(devices[0], dict) else {}
                properties = first.get("properties") if isinstance(first, dict) else None
                if isinstance(properties, dict):
                    vulkan_device = str(properties.get("deviceName") or "")
                    try:
                        if "vendorID" in properties:
                            vendor_id = int(properties["vendorID"])
                    except (TypeError, ValueError):
                        vendor_id = None
                    try:
                        if "deviceID" in properties:
                            device_id = int(properties["deviceID"])
                    except (TypeError, ValueError):
                        device_id = None
                else:
                    vulkan_device = "Vulkan device"
            elif '"deviceName"' in vkjson_text:
                vulkan_supported = True
                vulkan_device = "Vulkan device"
        return {
            "serial": selected,
            "online": True,
            "sdk_version": sdk_version,
            "android_version": release,
            "abi": abi,
            "model": model,
            "vulkan_supported": vulkan_supported,
            "vulkan_device": vulkan_device,
            "vendor_id": vendor_id,
            "device_id": device_id,
        }

    # ------------------------------------------------------------ API detect

    def detect_api(self, serial=None, package=None) -> str:
        """Detect whether a running debuggable app is currently using GLES or Vulkan.

        Reads the target process's memory maps via ``run-as`` (the target must be
        debuggable). Vendor GLES libraries are checked first so an app that maps
        both EGL and Vulkan (for example framework UI) is still classified by its
        actual graphics path. Returns ``"gles"``, ``"vulkan"`` or ``""`` when the
        app is not running or its maps cannot be read.
        """
        package_text = self._validate_package(package)
        selected = self._select_serial(serial)
        pid_result = self._run(
            self._adb_args(selected, "shell", f"pidof {package_text}"),
            timeout=min(self.command_timeout, 10.0),
            stage="detect",
            allow_failure=True,
        )
        pids = _decode(getattr(pid_result, "stdout", b"")).split()
        pid = next((item for item in pids if item.isdigit()), "")
        if not pid:
            return ""
        maps_result = self._run(
            self._adb_args(
                selected,
                "shell",
                f"run-as {package_text} cat /proc/{pid}/maps",
            ),
            timeout=min(self.command_timeout, 10.0),
            stage="detect",
            allow_failure=True,
        )
        if int(getattr(maps_result, "returncode", 1)) != 0:
            return ""
        maps_text = _decode(getattr(maps_result, "stdout", b"")).lower()
        if not maps_text:
            return ""
        if any(
            token in maps_text
            for token in ("libglesv2", "libglesv3", "libegl_adreno")
        ):
            return "gles"
        if "libvulkan" in maps_text:
            return "vulkan"
        if "libegl" in maps_text:
            return "gles"
        return ""

    # -------------------------------------------------------------- deploy

    @staticmethod
    def _install_succeeded(result) -> bool:
        return (
            int(getattr(result, "returncode", 1)) == 0
            and "Success" in _decode(getattr(result, "stdout", b""))
        )

    @staticmethod
    def _layer_package_for_apk(apk_path, api):
        name = Path(apk_path).name.lower()
        if "gles" in name:
            return GPU_ANDROID_GLES_LAYER_PACKAGE
        if "gpulayer" in name or "vklayer" in name or "vulkan" in name:
            return GPU_ANDROID_LAYER_PACKAGE
        return (
            GPU_ANDROID_GLES_LAYER_PACKAGE
            if api == "gles"
            else GPU_ANDROID_LAYER_PACKAGE
        )

    @staticmethod
    def _install_client_rejected_flag(result) -> bool:
        detail = (
            _decode(getattr(result, "stderr", b""))
            + " "
            + _decode(getattr(result, "stdout", b""))
        ).lower()
        return "unknown option" in detail or "unrecognized option" in detail

    def _run_install(self, serial, path, argv, *, stage="deploy"):
        return self._run(
            self._adb_args(serial, *argv),
            timeout=max(self.command_timeout, 60.0),
            stage=stage,
            allow_failure=True,
        )

    def _install_apk(self, serial, apk_path, label) -> dict:
        path = Path(apk_path)
        if not path.is_file():
            raise AndroidGpuError(f"{label} APK not found: {path}", stage="deploy")
        force_queryable = label == "layer"
        install_argv = ["install", "-r", "-t"]
        if force_queryable:
            # Android 11+ package visibility hides a separately installed layer
            # package from the target unless the target declares <queries> or the
            # install grants --force-queryable. The override lives in package
            # settings and survives later reinstalls.
            install_argv.append("--force-queryable")
        install_argv.append(str(path))
        result = self._run_install(serial, path, install_argv)
        if (
            force_queryable
            and not self._install_succeeded(result)
            and self._install_client_rejected_flag(result)
        ):
            install_argv = ["install", "-r", "-t", str(path)]
            result = self._run_install(serial, path, install_argv)
        if self._install_succeeded(result):
            return {
                "installed": True,
                "apk": str(path),
                "output": _decode(getattr(result, "stdout", b"")).strip(),
            }
        returncode = int(getattr(result, "returncode", 1))
        output = _decode(getattr(result, "stdout", b"")).strip()
        error = _decode(getattr(result, "stderr", b"")).strip()
        detail = error or output or f"exit code {returncode}"

        # Rebuilding the layer with a different local debug keystore leaves an
        # older debug-signed com.perfcattle.* package on the device. Android
        # refuses to update across mismatched signatures; only our own layer
        # package is safe to uninstall and reinstall here.
        if label == "layer" and (
            "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in detail
            or "signatures do not match" in detail
        ):
            layer_package = self._layer_package_for_apk(path, self.api)
            uninstall = self._run(
                self._adb_args(serial, "uninstall", layer_package),
                timeout=max(self.command_timeout, 30.0),
                stage="deploy",
                allow_failure=True,
            )
            uninstall_text = (
                _decode(getattr(uninstall, "stdout", b"")).strip()
                + " "
                + _decode(getattr(uninstall, "stderr", b"")).strip()
            ).strip()
            if int(getattr(uninstall, "returncode", 1)) == 0:
                retry = self._run_install(serial, path, install_argv)
                if (
                    force_queryable
                    and not self._install_succeeded(retry)
                    and self._install_client_rejected_flag(retry)
                ):
                    install_argv = ["install", "-r", "-t", str(path)]
                    retry = self._run_install(serial, path, install_argv)
                if self._install_succeeded(retry):
                    logger.info(
                        "replaced Android GPU layer %s after signature mismatch",
                        layer_package,
                    )
                    return {
                        "installed": True,
                        "apk": str(path),
                        "output": _decode(getattr(retry, "stdout", b"")).strip(),
                        "replaced": layer_package,
                    }
                retry_text = (
                    _decode(getattr(retry, "stdout", b"")).strip()
                    or _decode(getattr(retry, "stderr", b"")).strip()
                    or f"exit code {getattr(retry, 'returncode', 1)}"
                )
                detail = (
                    f"{detail}; uninstalled {layer_package}, retry failed: "
                    f"{retry_text}"
                )
            else:
                detail = (
                    f"{detail}; failed to uninstall {layer_package}: "
                    f"{uninstall_text or 'unknown error'}"
                )
        raise AndroidGpuError(
            f"{label} APK install failed for {path}: {detail}",
            stage="deploy",
            returncode=returncode,
        )

    def deploy_layer(self, serial, layer_apk) -> dict:
        selected = self._select_serial(serial)
        return self._install_apk(selected, layer_apk, "layer")

    def install_app(self, serial, app_apk) -> dict:
        selected = self._select_serial(serial)
        return self._install_apk(selected, app_apk, "app")

    # ---------------------------------------------------- remote control

    def _set_control_property(self, serial, action, prop) -> dict:
        selected = self._select_serial(serial)
        self._shell(
            selected,
            f"setprop {prop} 1",
            timeout=self.command_timeout,
            stage=action,
        )
        return {
            "ok": True,
            "action": action,
            "serial": selected,
            "property": prop,
            "value": "1",
            # Same key set as the C++ CLI trigger/cancel JSON (empty on
            # success); failures raise AndroidGpuError with stage=action.
            "error": "",
        }

    def trigger(self, serial=None) -> dict:
        """Sets ``debug.perfcattle.trigger=1`` on the selected device.

        Used for manual triggering when ``capture(wait_trigger=True,
        trigger_delay_ms=-1)`` is waiting for a trigger.
        """
        return self._set_control_property(
            serial, "trigger", "debug.perfcattle.trigger"
        )

    def cancel(self, serial=None) -> dict:
        """Sets ``debug.perfcattle.cancel=1`` on the selected device.

        Cancels an active capture (the layer finalizes it incomplete with the
        warning ``capture cancelled by user``) or aborts wait-trigger mode.
        """
        return self._set_control_property(
            serial, "cancel", "debug.perfcattle.cancel"
        )

    # ------------------------------------------------------------- cleanup

    @staticmethod
    def _empty_cleanup(serial, package, message, snapshot=None):
        return {
            "ok": False,
            "errors": [message],
            "serial": serial or "",
            "package": package or "",
            "snapshot": snapshot,
            "verified": {"settings": {}, "props": {}},
            "force_stopped": False,
        }

    def _snapshot_device(self, serial, api=DEFAULT_ANDROID_API) -> dict:
        api_value = _validate_api(api)
        snapshot = _unset_snapshot(api_value)
        for key in _api_settings(api_value):
            result = self._shell(
                serial,
                f"settings get global {key}",
                timeout=self.command_timeout,
                stage="snapshot",
            )
            snapshot["settings"][key] = _normalize_setting(
                getattr(result, "stdout", b"")
            )
        for prop in _api_props(api_value):
            result = self._shell(
                serial,
                f"getprop {prop}",
                timeout=self.command_timeout,
                stage="snapshot",
            )
            snapshot["properties"][prop] = _normalize_prop(
                getattr(result, "stdout", b"")
            )
        return snapshot

    def _write_snapshot_backup(
        self, output_root: Path, snapshot: dict, *, serial: str, package: str, api: str
    ) -> str:
        """Atomically persist the pre-mutation device state snapshot.

        The file lives at ``<output_dir>/device-state-snapshot.json`` (never
        colliding with ``capture.pccap`` / ``capture.json``) and is written
        via a sibling temp file + ``os.replace``.
        """
        output_root.mkdir(parents=True, exist_ok=True)
        path = output_root / SNAPSHOT_BACKUP_FILENAME
        document = {
            "format": "perfcattle-device-state-snapshot",
            "format_version": 1,
            "api": api,
            "serial": serial,
            "package": package,
            "settings": dict(snapshot.get("settings") or {}),
            "properties": dict(snapshot.get("properties") or {}),
        }
        temp = path.with_name(path.name + ".tmp")
        try:
            temp.write_text(
                json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(temp, path)
        except Exception:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass
            raise
        return str(path)

    def cleanup(
        self,
        serial,
        package,
        snapshot=None,
        *,
        remote_dir=None,
        api=None,
        force_stop=True,
    ) -> dict:
        """Restores device state.

        When ``snapshot`` is supplied (as ``capture`` always does), the exact
        prior values of the API's GPU debug settings/properties are restored:
        values that were previously unset are deleted or cleared, and
        previously set values are written back. Without a snapshot, this
        explicitly clears those keys (destructive cleanup for dedicated test
        devices). ``api`` selects ``vulkan`` or ``gles`` (inferred from a
        GLES snapshot when omitted). ``force_stop=False`` keeps a running
        target app untouched (used when deployment fails before launch).
        """
        if api is not None:
            api_value = _validate_api(api)
        elif snapshot is not None:
            api_value = _infer_api_from_snapshot(snapshot, self.api)
        else:
            api_value = self.api
        errors = []
        package_text = "" if package is None else str(package)
        raw_snapshot = (
            snapshot if snapshot is not None else _unset_snapshot(api_value)
        )
        try:
            normalized_snapshot = _normalize_snapshot(raw_snapshot, api_value)
            package_text = self._validate_package(package)
            target_remote = self._validate_remote_dir(
                remote_dir
                if remote_dir is not None
                else f"/data/user/0/{package_text}/files/perfcattle"
            )
        except ValueError as exc:
            return self._empty_cleanup(
                serial, package_text, str(exc), snapshot=raw_snapshot
            )
        try:
            selected = self._select_serial(serial)
        except (AndroidGpuError, ValueError) as exc:
            return self._empty_cleanup(
                serial,
                package_text,
                f"cannot resolve device for cleanup: {exc}",
                snapshot=raw_snapshot,
            )

        def run_soft(args, label):
            try:
                result = self._runner(args, timeout=self.command_timeout)
            except Exception as exc:  # cleanup must always continue
                errors.append(f"{label}: {exc}")
                return None
            returncode = int(getattr(result, "returncode", 1))
            if returncode != 0:
                detail = (
                    _decode(getattr(result, "stderr", b"")).strip()
                    or _decode(getattr(result, "stdout", b"")).strip()
                    or f"exit code {returncode}"
                )
                errors.append(f"{label}: {detail}")
            return result

        def run_silent(args):
            try:
                self._runner(args, timeout=self.command_timeout)
            except Exception:
                pass

        for key in _api_settings(api_value):
            old = normalized_snapshot["settings"].get(key)
            if old is None:
                command = f"settings delete global {key}"
                label = f"restore setting {key}"
            else:
                command = f"settings put global {key} {_shell_quote(old)}"
                label = f"restore setting {key}={old!r}"
            run_soft(self._adb_args(selected, "shell", command), label)
        for prop in _api_props(api_value):
            old = normalized_snapshot["properties"].get(prop)
            if old is None:
                command = f"setprop {prop} ''"
                label = f"restore property {prop}"
            else:
                command = f"setprop {prop} {_shell_quote(old)}"
                label = f"restore property {prop}={old!r}"
            run_soft(self._adb_args(selected, "shell", command), label)
        if force_stop:
            run_soft(
                self._adb_args(selected, "shell", f"am force-stop {package_text}"),
                f"force-stop {package_text}",
            )
        relative_dir = _run_as_relative_dir(package_text, target_remote)
        run_silent(
            self._adb_args(
                selected,
                "shell",
                f"run-as {package_text} rm -f "
                f"{_shell_quote(relative_dir + '/capture.pccap')} "
                f"{_shell_quote(relative_dir + '/capture.json')}",
            )
        )
        run_silent(
            self._adb_args(
                selected,
                "shell",
                f"run-as {package_text} rm -f "
                f"{_shell_quote(relative_dir + '/' + THUMBNAIL_RGBA_FILENAME)} "
                f"{_shell_quote(relative_dir + '/' + THUMBNAIL_PNG_FILENAME)}",
            )
        )

        verified_settings = {}
        verified_props = {}
        for key in _api_settings(api_value):
            result = run_soft(
                self._adb_args(selected, "shell", f"settings get global {key}"),
                f"verify setting {key}",
            )
            if result is not None and int(getattr(result, "returncode", 1)) == 0:
                value = _decode(getattr(result, "stdout", b"")).strip()
                verified_settings[key] = value
                expected = normalized_snapshot["settings"].get(key)
                if expected is None:
                    if value not in ("", "null"):
                        errors.append(f"setting {key} is still set: {value}")
                elif value != expected:
                    errors.append(
                        f"setting {key} was not restored: expected {expected!r}, "
                        f"got {value!r}"
                    )
        for prop in _api_props(api_value):
            result = run_soft(
                self._adb_args(selected, "shell", f"getprop {prop}"),
                f"verify property {prop}",
            )
            if result is not None and int(getattr(result, "returncode", 1)) == 0:
                value = _decode(getattr(result, "stdout", b"")).strip()
                verified_props[prop] = value
                expected = normalized_snapshot["properties"].get(prop)
                if expected is None:
                    if value not in ("", "null"):
                        errors.append(f"property {prop} is still set: {value}")
                elif value != expected:
                    errors.append(
                        f"property {prop} was not restored: expected {expected!r}, "
                        f"got {value!r}"
                    )
        return {
            "ok": not errors,
            "errors": errors,
            "serial": selected,
            "package": package_text,
            "snapshot": normalized_snapshot,
            "verified": {"settings": verified_settings, "props": verified_props},
            "force_stopped": bool(force_stop),
        }

    # ------------------------------------------------------------- capture

    def _cancel_capture_on_device(self, serial, package, remote_dir):
        """Best-effort remote cancel: set cancel prop, allow a short grace for
        the layer to finalize, and read capture.json for the cancel warning.

        Returns the detected cancel warning (or ""). Never raises.
        """
        try:
            self._shell(
                serial,
                "setprop debug.perfcattle.cancel 1",
                timeout=self.command_timeout,
                stage="cancel",
                allow_failure=True,
            )
        except AndroidGpuError:
            logger.warning("failed to set cancel property", exc_info=True)
        try:
            self._sleep(0.2)
        except Exception:
            pass
        try:
            result = self._shell(
                serial,
                f"run-as {package} cat "
                f"{_shell_quote(remote_dir + '/' + CAPTURE_SIDECAR_FILENAME)}",
                timeout=min(self.command_timeout, 5.0),
                stage="cancel",
                allow_failure=True,
            )
            if int(getattr(result, "returncode", 1)) == 0:
                text = _decode(getattr(result, "stdout", b"")).strip()
                if text:
                    try:
                        document = json.loads(
                            text, parse_constant=_reject_json_constant
                        )
                    except ValueError:
                        document = None
                    if isinstance(document, dict):
                        warnings = document.get("warnings")
                        if isinstance(warnings, list):
                            for warning in warnings:
                                if CAPTURE_CANCELLED_WARNING in str(warning):
                                    return str(warning)
        except Exception:
            pass
        return ""

    def _make_cancel_error(self, serial, package, remote_dir):
        detail = self._cancel_capture_on_device(serial, package, remote_dir)
        message = "Android GPU capture cancelled"
        if detail:
            message += ": " + detail
        return AndroidGpuError(message, stage="cancel")

    def _poll_for_sidecar(
        self,
        serial,
        package,
        remote_dir,
        *,
        timeout,
        cancel_event,
        poll_interval,
        expected_api=None,
        trigger_event=None,
        post_trigger_timeout=None,
    ):
        sidecar = f"{remote_dir}/{CAPTURE_SIDECAR_FILENAME}"
        deadline = self._clock() + timeout
        post_trigger_deadline = None
        interval = self.poll_interval if poll_interval is None else max(0.005, float(poll_interval))
        last_status = "capture.json not found"
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise self._make_cancel_error(serial, package, remote_dir)
            if (
                trigger_event is not None
                and trigger_event.is_set()
                and post_trigger_timeout is not None
                and post_trigger_deadline is None
            ):
                post_trigger_deadline = self._clock() + max(
                    0.1, float(post_trigger_timeout)
                )
            result = self._shell(
                serial,
                f"run-as {package} cat {_shell_quote(sidecar)}",
                timeout=min(self.command_timeout, max(1.0, timeout)),
                stage="capture",
                allow_failure=True,
            )
            if int(getattr(result, "returncode", 1)) == 0:
                text = _decode(getattr(result, "stdout", b"")).strip()
                if not text:
                    last_status = "capture.json is empty"
                else:
                    try:
                        document = json.loads(text, parse_constant=_reject_json_constant)
                    except ValueError as exc:
                        last_status = f"invalid capture.json: {exc}"
                    else:
                        if not isinstance(document, dict):
                            last_status = "capture.json is not a JSON object"
                        else:
                            warnings = document.get("warnings")
                            warning_texts = (
                                [str(w) for w in warnings]
                                if isinstance(warnings, list)
                                else []
                            )
                            if any(
                                CAPTURE_CANCELLED_WARNING in warning
                                for warning in warning_texts
                            ):
                                raise AndroidGpuError(
                                    "Android GPU capture cancelled: "
                                    + CAPTURE_CANCELLED_WARNING,
                                    stage="cancel",
                                )
                            if document.get("complete") is True:
                                errors = validate_capture(document)
                                if errors:
                                    raise AndroidGpuError(
                                        "invalid capture: capture.json is complete but "
                                        "invalid: " + "; ".join(errors),
                                        stage="validate",
                                    )
                                if (
                                    expected_api is not None
                                    and document.get("api") != expected_api
                                ):
                                    raise AndroidGpuError(
                                        f"invalid capture: expected api "
                                        f"'{expected_api}', got {document.get('api')!r}",
                                        stage="validate",
                                    )
                                return document
                            if document.get("complete") is False:
                                # The writer only emits capture.json on finish, so a
                                # finalized complete=false sidecar will never become
                                # complete; fail fast instead of waiting for timeout.
                                detail = "; ".join(warning_texts)
                                raise AndroidGpuError(
                                    "Android GPU capture incomplete: capture.json "
                                    "reports complete=false"
                                    + (f" ({detail})" if detail else ""),
                                    stage="validate",
                                )
                            last_status = "capture.json reports complete=false"
            else:
                last_status = "capture.json not found"
            remaining = deadline - self._clock()
            if post_trigger_deadline is not None:
                post_remaining = post_trigger_deadline - self._clock()
                if post_remaining <= 0:
                    raise AndroidGpuError(
                        f"timed out after {float(post_trigger_timeout):g}s after "
                        f"trigger waiting for capture from {package}: {last_status}. "
                        "Check that the selected graphics API matches the app and "
                        "that the app is a debuggable build",
                        stage="capture",
                    )
                remaining = min(remaining, post_remaining)
            if remaining <= 0:
                raise AndroidGpuError(
                    f"timed out after {timeout:g}s waiting for capture from "
                    f"{package}: {last_status}",
                    stage="capture",
                )
            wait_for = min(interval, remaining)
            if cancel_event is not None:
                if cancel_event.wait(wait_for):
                    raise self._make_cancel_error(serial, package, remote_dir)
            else:
                self._sleep(wait_for)

    def _pull_capture_files(
        self,
        serial,
        package,
        remote_dir,
        output_dir: Path,
        expected_api=DEFAULT_ANDROID_API,
    ) -> tuple[dict, bytes]:
        # Pull the binary first, binary-safe through exec-out.
        remote_binary = (
            f"run-as {package} cat "
            f"{_shell_quote(remote_dir + '/' + CAPTURE_BINARY_FILENAME)}"
        )
        binary_result = self._run(
            self._adb_args(serial, "exec-out", remote_binary),
            timeout=max(self.command_timeout, 30.0),
            stage="pull",
            allow_failure=True,
        )
        if int(getattr(binary_result, "returncode", 1)) != 0:
            detail = (
                _decode(getattr(binary_result, "stderr", b"")).strip()
                or _decode(getattr(binary_result, "stdout", b"")).strip()
            )
            raise AndroidGpuError(
                f"failed to pull {CAPTURE_BINARY_FILENAME}: {detail}",
                stage="pull",
            )
        binary = _to_bytes(getattr(binary_result, "stdout", b""))
        binary_info = parse_capture_binary(binary)
        if not binary_info["valid"]:
            raise AndroidGpuError(
                "invalid capture: capture.pccap is invalid: "
                + "; ".join(binary_info["errors"]),
                stage="validate",
            )

        remote_sidecar = (
            f"run-as {package} cat "
            f"{_shell_quote(remote_dir + '/' + CAPTURE_SIDECAR_FILENAME)}"
        )
        sidecar_result = self._run(
            self._adb_args(serial, "exec-out", remote_sidecar),
            timeout=max(self.command_timeout, 30.0),
            stage="pull",
            allow_failure=True,
        )
        if int(getattr(sidecar_result, "returncode", 1)) != 0:
            detail = (
                _decode(getattr(sidecar_result, "stderr", b"")).strip()
                or _decode(getattr(sidecar_result, "stdout", b"")).strip()
            )
            raise AndroidGpuError(
                f"failed to pull {CAPTURE_SIDECAR_FILENAME}: {detail}",
                stage="pull",
            )
        sidecar_bytes = _to_bytes(getattr(sidecar_result, "stdout", b""))

        # Validate the pulled sidecar before writing anything to output_dir so
        # a bad capture never leaves partial/invalid files behind.
        try:
            sidecar_text = sidecar_bytes.decode("utf-8-sig")
            document = json.loads(sidecar_text, parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise AndroidGpuError(
                f"invalid capture: capture.json is not valid JSON: {exc}",
                stage="validate",
            ) from exc
        if not isinstance(document, dict):
            raise AndroidGpuError(
                f"invalid capture: capture.json must be a JSON object, got "
                f"{type(document).__name__}",
                stage="validate",
            )
        errors = validate_capture(document)
        if errors:
            raise AndroidGpuError(
                "invalid capture: " + "; ".join(errors), stage="validate"
            )
        if document.get("api") != expected_api:
            raise AndroidGpuError(
                f"invalid capture: expected api '{expected_api}', "
                f"got {document.get('api')!r}",
                stage="validate",
            )
        if document.get("complete") is not True:
            raise AndroidGpuError(
                "invalid capture: capture.json is not complete", stage="validate"
            )
        pair_errors = validate_capture_pair(
            binary_info, document, expected_api=expected_api
        )
        if pair_errors:
            raise AndroidGpuError(
                "invalid capture: " + "; ".join(pair_errors), stage="validate"
            )
        if not binary_info["complete"]:
            raise AndroidGpuError(
                "invalid capture: capture.pccap does not contain a complete "
                "end record",
                stage="validate",
            )

        output_dir.mkdir(parents=True, exist_ok=True)
        binary_path = output_dir / CAPTURE_BINARY_FILENAME
        sidecar_path = output_dir / CAPTURE_SIDECAR_FILENAME
        temp_binary = binary_path.with_name(binary_path.name + ".tmp")
        temp_sidecar = sidecar_path.with_name(sidecar_path.name + ".tmp")
        temp_binary.write_bytes(binary)
        temp_sidecar.write_bytes(sidecar_bytes)
        os.replace(temp_binary, binary_path)
        os.replace(temp_sidecar, sidecar_path)
        try:
            # Confirm the written sidecar round-trips through the shared loader.
            load_capture_json(sidecar_path)
        except (CaptureSchemaError, OSError, ValueError) as exc:
            raise AndroidGpuError(
                f"invalid capture: failed to load capture.json: {exc}",
                stage="validate",
            ) from exc

        # Optional backbuffer thumbnail referenced by the sidecar. Pull/write
        # failures never fail an otherwise valid capture.
        thumbnail = capture_thumbnail_info(document)
        if thumbnail is not None:
            thumbnail_name = thumbnail.get("file")
            if thumbnail_name in THUMBNAIL_FILENAMES:
                temp_thumbnail = None
                try:
                    remote_thumbnail = (
                        f"run-as {package} cat "
                        f"{_shell_quote(remote_dir + '/' + thumbnail_name)}"
                    )
                    thumbnail_result = self._run(
                        self._adb_args(serial, "exec-out", remote_thumbnail),
                        timeout=max(self.command_timeout, 30.0),
                        stage="pull",
                        allow_failure=True,
                    )
                    if int(getattr(thumbnail_result, "returncode", 1)) == 0:
                        thumbnail_bytes = _to_bytes(
                            getattr(thumbnail_result, "stdout", b"")
                        )
                        needed = 0
                        if thumbnail.get("format") == "rgba8":
                            needed = (
                                int(thumbnail["width"])
                                * int(thumbnail["height"])
                                * 4
                            )
                        if thumbnail_bytes and len(thumbnail_bytes) >= needed:
                            thumbnail_path = output_dir / thumbnail_name
                            temp_thumbnail = thumbnail_path.with_name(
                                thumbnail_name + ".tmp"
                            )
                            temp_thumbnail.write_bytes(thumbnail_bytes)
                            os.replace(temp_thumbnail, thumbnail_path)
                            temp_thumbnail = None
                        else:
                            logger.warning(
                                "pulled capture thumbnail %s has unexpected "
                                "size %d",
                                thumbnail_name,
                                len(thumbnail_bytes),
                            )
                    else:
                        logger.warning(
                            "optional capture thumbnail %s could not be pulled",
                            thumbnail_name,
                        )
                except (OSError, AndroidGpuError):
                    logger.warning(
                        "failed to save optional capture thumbnail %s; "
                        "capture remains valid",
                        thumbnail_name,
                        exc_info=True,
                    )
                    if temp_thumbnail is not None:
                        try:
                            if temp_thumbnail.exists():
                                temp_thumbnail.unlink()
                        except OSError:
                            logger.debug(
                                "failed to remove temp thumbnail %s",
                                temp_thumbnail,
                                exc_info=True,
                            )
        return document, binary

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
        activity=GPU_ANDROID_DEFAULT_ACTIVITY,
        remote_dir=None,
        poll_interval=None,
        install_layer=True,
        api=None,
        wait_trigger=False,
        trigger_delay_ms=0,
        gpu_timing=False,
        on_stage=None,
        trigger_event=None,
        post_trigger_timeout=None,
        defer_cleanup=False,
    ) -> AndroidGpuCapture:
        api_value = _validate_api(api if api is not None else self.api)
        package_text = self._validate_package(package)
        frames_value = self._validate_frames(frames)
        timeout_value = self._validate_timeout(timeout)
        if on_stage is not None and not callable(on_stage):
            raise ValueError("on_stage must be callable")
        if trigger_event is not None and not hasattr(trigger_event, "is_set"):
            raise ValueError("trigger_event must be an event-like object")
        if post_trigger_timeout is not None:
            if isinstance(post_trigger_timeout, bool):
                raise ValueError("post_trigger_timeout must be a positive number")
            try:
                post_trigger_timeout = float(post_trigger_timeout)
            except (TypeError, ValueError):
                raise ValueError(
                    "post_trigger_timeout must be a positive number"
                ) from None
            if not (post_trigger_timeout > 0):
                raise ValueError(
                    "post_trigger_timeout must be a positive number"
                )
        if not isinstance(wait_trigger, bool):
            raise ValueError("wait_trigger must be a boolean")
        if not isinstance(gpu_timing, bool):
            raise ValueError("gpu_timing must be a boolean")
        if not isinstance(defer_cleanup, bool):
            raise ValueError("defer_cleanup must be a boolean")
        if isinstance(trigger_delay_ms, bool) or not isinstance(trigger_delay_ms, int):
            raise ValueError("trigger_delay_ms must be an integer")
        wait_trigger_value = bool(wait_trigger)
        trigger_delay_ms_value = int(trigger_delay_ms)
        if remote_dir is None:
            remote_dir = f"/data/user/0/{package_text}/files/perfcattle"
        remote_dir = self._validate_remote_dir(remote_dir)
        activity_text = self._validate_activity(
            activity or GPU_ANDROID_DEFAULT_ACTIVITY
        )

        layer_path = Path(layer_apk) if layer_apk is not None else None
        if install_layer and layer_path is None:
            raise AndroidGpuError("layer APK path is required", stage="deploy")
        if install_layer and not layer_path.is_file():
            raise AndroidGpuError(
                f"layer APK not found: {layer_path}", stage="deploy"
            )
        app_path = None
        if app_apk is not None:
            app_path = Path(app_apk)
            if not app_path.is_file():
                raise AndroidGpuError(f"app APK not found: {app_path}", stage="deploy")

        output_root = Path(os.path.expanduser(os.fspath(output_dir)))
        if output_root.exists() and not output_root.is_dir():
            raise ValueError(f"GPU output path is not a directory: {output_root}")

        selected = self._select_serial(serial)
        # Snapshot before any device mutation so every exit path restores the
        # exact pre-capture settings and properties.
        snapshot = self._snapshot_device(selected, api_value)
        # Persist the snapshot to disk before any mutation. If this fails the
        # capture aborts with no device changes; the file is never deleted on
        # later failure/timeout/cancel so manual restore is always possible.
        try:
            snapshot_file = self._write_snapshot_backup(
                output_root,
                snapshot,
                serial=selected,
                package=package_text,
                api=api_value,
            )
        except Exception as exc:
            raise AndroidGpuError(
                f"failed to persist device state snapshot: {exc}",
                stage="snapshot",
            ) from exc
        device_info = {
            "serial": selected,
            "package": package_text,
            "api": api_value,
            "frames": frames_value,
            "remote_dir": remote_dir,
            "activity": activity_text,
            "wait_trigger": wait_trigger_value,
            "trigger_delay_ms": trigger_delay_ms_value,
            "gpu_timing": gpu_timing,
        }
        relative_dir = _run_as_relative_dir(package_text, remote_dir)
        stage = "deploy"
        triggered = False
        target_touched = False
        try:
            if install_layer:
                self._install_apk(selected, layer_path, "layer")
            if app_path is not None:
                self._install_apk(selected, app_path, "app")

            stage = "prepare"
            self._shell(
                selected,
                f"run-as {package_text} mkdir -p {_shell_quote(relative_dir)}",
                timeout=self.command_timeout,
                stage=stage,
            )
            self._shell(
                selected,
                f"run-as {package_text} rm -f "
                f"{_shell_quote(relative_dir + '/' + CAPTURE_BINARY_FILENAME)} "
                f"{_shell_quote(relative_dir + '/' + CAPTURE_SIDECAR_FILENAME)}",
                timeout=self.command_timeout,
                stage=stage,
                allow_failure=True,
            )
            self._shell(
                selected,
                f"run-as {package_text} rm -f "
                f"{_shell_quote(relative_dir + '/' + THUMBNAIL_RGBA_FILENAME)} "
                f"{_shell_quote(relative_dir + '/' + THUMBNAIL_PNG_FILENAME)}",
                timeout=self.command_timeout,
                stage=stage,
                allow_failure=True,
            )

            stage = "settings"
            settings_values = _capture_settings(api_value, package_text)
            for key in _api_settings(api_value):
                value = settings_values[key]
                self._shell(
                    selected,
                    f"settings put global {key} {_shell_quote(value)}",
                    timeout=self.command_timeout,
                    stage=stage,
                )

            stage = "props"
            for prop, value in _capture_properties(
                api_value, remote_dir, frames_value, wait_trigger_value,
                gpu_timing,
            ):
                self._shell(
                    selected,
                    f"setprop {prop} {_shell_quote(str(value))}",
                    timeout=self.command_timeout,
                    stage=stage,
                )

            stage = "launch"
            target_touched = True
            self._shell(
                selected,
                f"am force-stop {package_text}",
                timeout=self.command_timeout,
                stage=stage,
                allow_failure=True,
            )
            start_result = self._shell(
                selected,
                f"am start -n {package_text}/{_shell_quote(activity_text)}",
                timeout=max(self.command_timeout, 30.0),
                stage=stage,
                allow_failure=True,
            )
            start_output = (
                _decode(getattr(start_result, "stdout", b"")).strip()
                + "\n"
                + _decode(getattr(start_result, "stderr", b"")).strip()
            )
            if (
                int(getattr(start_result, "returncode", 1)) != 0
                or "Error:" in start_output
                or "Error type" in start_output
            ):
                raise AndroidGpuError(
                    f"failed to start {package_text}/{activity_text}: {start_output.strip()}",
                    stage=stage,
                    returncode=int(getattr(start_result, "returncode", 1)),
                )
            if on_stage is not None:
                try:
                    on_stage("launched")
                except Exception:
                    logger.debug("Android GPU stage callback failed", exc_info=True)

            # wait_trigger mode: delay (>= 0) then trigger the capture. A
            # negative delay leaves triggering to a manual controller.trigger()
            # call while this method polls.
            if wait_trigger_value:
                stage = "trigger"
                if trigger_delay_ms_value >= 0:
                    delay_seconds = trigger_delay_ms_value / 1000.0
                    if cancel_event is not None:
                        if cancel_event.wait(delay_seconds):
                            raise self._make_cancel_error(
                                selected, package_text, remote_dir
                            )
                    else:
                        self._sleep(delay_seconds)
                    if cancel_event is not None and cancel_event.is_set():
                        raise self._make_cancel_error(
                            selected, package_text, remote_dir
                        )
                    self._shell(
                        selected,
                        "setprop debug.perfcattle.trigger 1",
                        timeout=self.command_timeout,
                        stage=stage,
                    )
                    triggered = True
                elif cancel_event is not None and cancel_event.is_set():
                    raise self._make_cancel_error(
                        selected, package_text, remote_dir
                    )

            stage = "capture"
            self._poll_for_sidecar(
                selected,
                package_text,
                remote_dir,
                timeout=timeout_value,
                cancel_event=cancel_event,
                poll_interval=poll_interval,
                expected_api=api_value,
                trigger_event=trigger_event,
                post_trigger_timeout=post_trigger_timeout,
            )

            stage = "pull"
            output_root.mkdir(parents=True, exist_ok=True)
            document, _binary = self._pull_capture_files(
                selected,
                package_text,
                remote_dir,
                output_root,
                expected_api=api_value,
            )
            summary = summarize_capture(document)
            events = document.get("events")
            resources = document.get("resources")
            warnings = document.get("warnings")
            result = AndroidGpuCapture(
                complete=document.get("complete") is True,
                api=str(document.get("api") or ""),
                capture_dir=str(output_root),
                json_path=str(output_root / CAPTURE_SIDECAR_FILENAME),
                summary=summary,
                events=list(events) if isinstance(events, list) else [],
                resources=list(resources) if isinstance(resources, list) else [],
                warnings=[str(w) for w in warnings] if isinstance(warnings, list) else [],
                snapshot=snapshot,
                snapshot_file=snapshot_file,
                device=device_info,
                wait_trigger=wait_trigger_value,
                triggered=triggered,
            )
        except BaseException as exc:
            cleanup_result = self.cleanup(
                selected,
                package_text,
                snapshot=snapshot,
                remote_dir=remote_dir,
                api=api_value,
                force_stop=target_touched,
            )
            cleanup_result.setdefault("snapshot_file", snapshot_file)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if isinstance(exc, AndroidGpuError):
                if not getattr(exc, "snapshot_file", ""):
                    exc.snapshot_file = snapshot_file
                if not cleanup_result.get("ok", False):
                    errors = "; ".join(cleanup_result.get("errors", []))
                    raise AndroidGpuError(
                        f"{exc}; cleanup failed: {errors}",
                        stage=exc.stage or stage,
                        cleanup=cleanup_result,
                        returncode=exc.returncode,
                        snapshot_file=snapshot_file,
                    ) from exc
                exc.cleanup = cleanup_result
                raise
            raise AndroidGpuError(
                f"Android GPU capture failed: {exc}",
                stage=stage,
                cleanup=cleanup_result,
                snapshot_file=snapshot_file,
            ) from exc

        if defer_cleanup:
            # The strict unified capture keeps the app and layer settings alive
            # while the Unity FrameDebugger side is collected; the caller must
            # invoke cleanup() afterwards.
            result.cleanup = {
                "ok": True,
                "deferred": True,
                "errors": [],
                "force_stopped": False,
                "snapshot": snapshot,
                "snapshot_file": snapshot_file,
            }
            return result

        cleanup_result = self.cleanup(
            selected,
            package_text,
            snapshot=snapshot,
            remote_dir=remote_dir,
            api=api_value,
            force_stop=True,
        )
        cleanup_result.setdefault("snapshot_file", snapshot_file)
        result.cleanup = cleanup_result
        if not cleanup_result.get("ok", False):
            warning = "Android GPU cleanup incomplete: " + "; ".join(
                cleanup_result.get("errors", [])
            )
            result.warnings.append(warning)
            logger.warning(warning)
        return result
