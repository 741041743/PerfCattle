"""Tests for the native GPU bridge, controller, and report service integration.

No native build is required for the unit tests: the CLI is faked with Python
scripts and the DLL ABI with an injectable library object. A real-native
end-to-end test is included and skipped cleanly when the artifacts are absent.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from perfcattle.gpu.bridge import (
    CLIRunner,
    GpuBridgeError,
    NativeGpuBridge,
    PC_ERR_INVALID_ARGUMENT,
    SubprocessResult,
)
from perfcattle.gpu.controller import (
    GpuCapture,
    GpuCaptureController,
    GpuSession,
)
from perfcattle.gpu.schema import (
    CAPTURE_BINARY_FILENAME,
    CAPTURE_SIDECAR_FILENAME,
    CaptureSchemaError,
    load_capture_json,
    summarize_capture,
    validate_capture,
)
from perfcattle.gpu.store import (
    GPU_DIRNAME,
    MANIFEST_FILENAME,
    archive_gpu_capture,
    is_safe_component,
    list_gpu_report_captures,
    load_manifest,
    resolve_capture_file,
    sanitize_component,
)
from tests.gpu_capture_helpers import encode_capture_binary, write_capture_files

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_BUILD = REPO_ROOT / "native" / "build"


# ------------------------------------------------------------------ helpers


def make_document(*, complete=True, with_resources=True):
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {
            "vendor_id": 0x10DE,
            "device_id": 0x2484,
            "description": "Synthetic GPU",
        },
        "frame": {"index": 3, "begin_ns": 1000, "end_ns": 26000},
        "resources": (
            [
                {
                    "id": 1,
                    "kind": "texture2d",
                    "name": "albedo",
                    "width": 1920,
                    "height": 1080,
                    "depth": 1,
                    "format": "DXGI_FORMAT_R8G8B8A8_UNORM",
                    "length": 0,
                    "stride": 0,
                    "details": {},
                },
                {
                    "id": 2,
                    "kind": "buffer",
                    "name": "vb",
                    "width": 0,
                    "height": 0,
                    "depth": 0,
                    "format": "",
                    "length": 4096,
                    "stride": 32,
                    "details": {},
                },
            ]
            if with_resources
            else []
        ),
        "events": [
            {
                "index": 0,
                "kind": "clear",
                "name": "Clear",
                "timestamp_ns": 2000,
                "details": {"color": [0, 0, 0, 1]},
            },
            {
                "index": 1,
                "kind": "draw",
                "name": "DrawIndexed",
                "timestamp_ns": 3000,
                "details": {"indices": 36, "instances": 1},
            },
            {
                "index": 2,
                "kind": "present",
                "name": "Present",
                "timestamp_ns": 4000,
                "details": {},
            },
        ],
        "warnings": ["synthetic warning"],
        "complete": complete,
    }


def write_capture_dir(
    directory: Path,
    document=None,
    *,
    binary=True,
    replay=None,
    binary_bytes=None,
    sidecar=True,
):
    doc = make_document() if document is None else document
    return write_capture_files(
        directory,
        doc,
        binary=binary,
        binary_bytes=binary_bytes,
        replay=replay,
        sidecar=sidecar,
    )


def replay_section(document=None):
    doc = make_document() if document is None else document
    return {
        "supported": False,
        "summary": {
            "api": doc["api"],
            "complete": doc["complete"],
            "event_count": len(doc["events"]),
            "events_by_kind": {"clear": 1, "draw": 1, "present": 1},
            "draw_calls": 1,
            "dispatches": 0,
            "frame_duration_ns": 25000,
            "warning_count": len(doc["warnings"]),
        },
        "unsupported": ["gpu_command_replay"],
        "warnings": ["D3D11 GPU command replay is not supported for capture format v1"],
        "thumbnail": None,
    }


def write_script(tmp_path: Path, name: str, body: str):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        synchronize = 0x00100000
        wait_timeout = 0x00000102
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(synchronize, False, int(pid))
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _wait_pid_file(path: Path, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return int(text)
        time.sleep(0.01)
    raise AssertionError("fake CLI did not write its pid file")


def _wait_dead(pid: int, timeout=3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _process_alive(pid):
            return True
        time.sleep(0.02)
    return not _process_alive(pid)


def _probe_bridge(command, *, timeout=5.0, **kwargs):
    return NativeGpuBridge(
        capture_command=command,
        replay_command=command,
        probe_timeout=timeout,
        env={},
        **kwargs,
    )


# ------------------------------------------------------------- bridge: probe


def test_probe_available_and_unavailable(tmp_path):
    available = _probe_bridge(
        write_script(
            tmp_path,
            "probe_ok.py",
            'import json; print(json.dumps({"available": True}))\n',
        )
    )
    assert available.probe() == {"available": True, "api": "d3d11"}
    assert available.probe("D3D11")["api"] == "d3d11"

    unavailable = _probe_bridge(
        write_script(
            tmp_path,
            "probe_no.py",
            'import json; print(json.dumps({"available": False}))\n',
        )
    )
    assert unavailable.probe() == {"available": False, "api": "d3d11"}


def test_probe_cli_parses_stdout_json_without_loading_dll(tmp_path):
    marker = tmp_path / "probe_args.txt"
    script = write_script(
        tmp_path,
        "probe_cli.py",
        "import json, sys\n"
        f"open({str(marker)!r}, 'w', encoding='utf-8').write(' '.join(sys.argv[1:]))\n"
        "print(json.dumps({'available': True, 'adapter': 'cli'}))\n",
    )

    def fail_factory(path):
        raise AssertionError("DLL must not be loaded for CLI probe")

    bridge = NativeGpuBridge(
        capture_command=script,
        replay_command=script,
        env={},
        library_factory=fail_factory,
    )
    assert bridge.probe() == {
        "available": True,
        "adapter": "cli",
        "api": "d3d11",
    }
    assert "--probe-d3d11" in marker.read_text(encoding="utf-8")


def test_probe_rejects_bad_json_and_bad_shape(tmp_path):
    bridge = _probe_bridge(
        write_script(tmp_path, "probe_bad.py", 'print("not json")\n')
    )
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.probe()
    assert "invalid JSON" in str(excinfo.value)

    bridge = _probe_bridge(
        write_script(
            tmp_path, "probe_shape.py", 'import json; print(json.dumps({"available": "yes"}))\n'
        )
    )
    with pytest.raises(GpuBridgeError, match="available"):
        bridge.probe()


def test_probe_nonzero_exit_includes_stderr(tmp_path):
    bridge = _probe_bridge(
        write_script(
            tmp_path,
            "probe_fail.py",
            'import sys; sys.stderr.write("probe exploded\\n"); sys.exit(3)\n',
        )
    )
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.probe()
    message = str(excinfo.value)
    assert "probe exploded" in message
    assert "3" in message
    assert excinfo.value.code == 3


def test_probe_unsupported_api_and_missing_cli(tmp_path):
    bridge = _probe_bridge([sys.executable, "-c", "pass"])
    with pytest.raises(GpuBridgeError, match="unsupported"):
        bridge.probe("vulkan")

    empty = tmp_path / "empty_bin"
    empty.mkdir()
    missing = NativeGpuBridge(bin_dir=str(empty), env={})
    with pytest.raises(GpuBridgeError) as excinfo:
        missing.probe()
    message = str(excinfo.value)
    assert "gpu_capture" in message
    assert str(empty) in message


def test_probe_timeout_kills_and_reaps_process(tmp_path):
    pid_file = tmp_path / "timeout.pid"
    script = write_script(
        tmp_path,
        "probe_sleep.py",
        "import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(10)\n",
    )
    bridge = _probe_bridge(script, timeout=0.15)
    started = time.monotonic()
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.probe()
    elapsed = time.monotonic() - started
    assert excinfo.value.code == "timeout"
    assert "timed out" in str(excinfo.value)
    assert elapsed < 3.0
    pid = _wait_pid_file(pid_file)
    assert _wait_dead(pid), "timed-out CLI process is still alive"


def test_probe_cancel_kills_and_reaps_process(tmp_path):
    pid_file = tmp_path / "cancel.pid"
    script = write_script(
        tmp_path,
        "probe_cancel.py",
        "import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(10)\n",
    )
    bridge = _probe_bridge(script, timeout=10.0)
    cancel = threading.Event()
    outcome = []

    def run():
        try:
            bridge.probe(cancel_event=cancel)
        except Exception as exc:  # pragma: no cover - asserted below
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    pid = _wait_pid_file(pid_file)
    cancel.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert outcome and isinstance(outcome[0], GpuBridgeError)
    assert outcome[0].code == "cancelled"
    assert _wait_dead(pid), "cancelled CLI process is still alive"


# ------------------------------------------------------------ bridge: replay


def _replay_script(tmp_path, name="replay_ok.py"):
    return write_script(
        tmp_path,
        name,
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "inp = args[args.index('--input') + 1]\n"
        "out = args[args.index('--json') + 1]\n"
        "doc = json.loads((Path(inp) / 'capture.json').read_text(encoding='utf-8-sig'))\n"
        "doc['replay'] = {'supported': False, 'summary': {'api': doc['api']}, "
        "'unsupported': ['gpu_command_replay'], "
        "'warnings': ['replay not supported'], 'thumbnail': None}\n"
        "Path(out).parent.mkdir(parents=True, exist_ok=True)\n"
        "Path(out).write_text(json.dumps(doc), encoding='utf-8')\n"
        "print(json.dumps({'json': out, 'complete': doc['complete']}))\n",
    )


def test_replay_to_json_exports_and_validates(tmp_path):
    capture_dir = write_capture_dir(tmp_path / "raw")
    out_json = tmp_path / "out" / "replay.json"
    bridge = NativeGpuBridge(replay_command=_replay_script(tmp_path), env={})
    document = bridge.replay_to_json(capture_dir, out_json)

    assert validate_capture(document) == []
    assert document["replay"]["supported"] is False
    assert document["replay"]["thumbnail"] is None
    assert out_json.is_file()
    assert load_capture_json(out_json) == document


def test_replay_to_json_uses_default_json_and_cleans_temp(tmp_path, monkeypatch):
    import perfcattle.gpu.bridge as bridge_module

    capture_dir = write_capture_dir(tmp_path / "raw")
    temp_path = tmp_path / "temp_replay.json"
    monkeypatch.setattr(
        bridge_module.tempfile,
        "mkstemp",
        lambda **kwargs: (os.open(str(temp_path), os.O_CREAT | os.O_RDWR), str(temp_path)),
    )
    bridge = NativeGpuBridge(replay_command=_replay_script(tmp_path), env={})
    document = bridge.replay_to_json(capture_dir)
    assert document["replay"]["supported"] is False
    assert not temp_path.exists()


@pytest.mark.parametrize(
    "body, match",
    [
        (
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "inp = args[args.index('--input') + 1]\n"
            "out = args[args.index('--json') + 1]\n"
            "doc = json.loads((Path(inp) / 'capture.json').read_text(encoding='utf-8-sig'))\n"
            "doc.pop('format', None)\n"
            "doc['replay'] = {'supported': False}\n"
            "Path(out).write_text(json.dumps(doc), encoding='utf-8')\n",
            "invalid",
        ),
        (
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "out = args[args.index('--json') + 1]\n"
            "Path(out).write_text(json.dumps({'format': 'perfcattle-gpu-capture'}), encoding='utf-8')\n",
            "invalid",
        ),
        (
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "inp = args[args.index('--input') + 1]\n"
            "out = args[args.index('--json') + 1]\n"
            "doc = json.loads((Path(inp) / 'capture.json').read_text(encoding='utf-8-sig'))\n"
            "Path(out).write_text(json.dumps(doc), encoding='utf-8')\n",
            "replay",
        ),
        (
            "import sys; sys.stderr.write('replay exploded\\n'); sys.exit(2)\n",
            "replay exploded",
        ),
    ],
)
def test_replay_to_json_rejects_invalid_outputs(tmp_path, body, match):
    capture_dir = write_capture_dir(tmp_path / "raw")
    out_json = tmp_path / "replay.json"
    script = write_script(tmp_path, "replay_bad.py", body)
    bridge = NativeGpuBridge(replay_command=script, env={})
    with pytest.raises(GpuBridgeError, match=match):
        bridge.replay_to_json(capture_dir, out_json)


def test_replay_to_json_missing_output_file_is_error(tmp_path):
    capture_dir = write_capture_dir(tmp_path / "raw")
    script = write_script(tmp_path, "replay_noop.py", "print('{}')\n")
    bridge = NativeGpuBridge(replay_command=script, env={})
    with pytest.raises(GpuBridgeError, match="produce"):
        bridge.replay_to_json(capture_dir, tmp_path / "missing.json")


def test_replay_to_json_timeout_is_error(tmp_path):
    capture_dir = write_capture_dir(tmp_path / "raw")
    script = write_script(tmp_path, "replay_sleep.py", "import time; time.sleep(10)\n")
    bridge = NativeGpuBridge(replay_command=script, replay_timeout=0.15, env={})
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.replay_to_json(capture_dir, tmp_path / "out.json")
    assert excinfo.value.code == "timeout"


def test_replay_to_json_invalid_schema_cleans_temp(tmp_path, monkeypatch):
    import perfcattle.gpu.bridge as bridge_module

    capture_dir = write_capture_dir(tmp_path / "raw")
    temp_path = tmp_path / "temp_invalid.json"
    monkeypatch.setattr(
        bridge_module.tempfile,
        "mkstemp",
        lambda **kwargs: (os.open(str(temp_path), os.O_CREAT | os.O_RDWR), str(temp_path)),
    )
    script = write_script(
        tmp_path,
        "replay_bad_schema.py",
        "import sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = args[args.index('--json') + 1]\n"
        "Path(out).write_text('{\"format\": \"wrong\"}', encoding='utf-8')\n",
    )
    bridge = NativeGpuBridge(replay_command=script, env={})
    with pytest.raises(GpuBridgeError):
        bridge.replay_to_json(capture_dir)
    assert not temp_path.exists()


# ----------------------------------------------------------- bridge: DLL ABI


class _FakeLibrary:
    def __init__(self):
        self.calls = []
        self.start_result = (0, 42)
        self.trigger_result = 0
        self.stop_result = 0
        self.shutdown_result = 0
        self.errors = {"start": "", "trigger": "", "stop": ""}

    def engine_version(self):
        return 1

    def last_error(self):
        return self.errors.get("last", "")

    def start_capture(self, target_exe, target_args, output_path, options_json):
        self.calls.append(("start", target_exe, target_args, output_path, options_json))
        if self.start_result[0] != 0:
            self.errors["last"] = self.errors["start"] or "start failed"
        return self.start_result

    def trigger_capture(self, session_id, frame_count):
        self.calls.append(("trigger", session_id, frame_count))
        if self.trigger_result != 0:
            self.errors["last"] = self.errors["trigger"] or "trigger failed"
        return self.trigger_result

    def stop_capture(self, session_id):
        self.calls.append(("stop", session_id))
        if self.stop_result != 0:
            self.errors["last"] = self.errors["stop"] or "stop failed"
        return self.stop_result

    def shutdown(self):
        self.calls.append(("shutdown",))
        return self.shutdown_result

    def probe_d3d11(self):
        return 0


def test_bridge_start_capture_encodes_options_and_utf8(tmp_path):
    library = _FakeLibrary()
    bridge = NativeGpuBridge(library=library, env={})
    output = tmp_path / "out"
    hook = "C:\\钩子\\perfcattle_gpu_hook.dll"
    session_id = bridge.start_capture(
        "C:\\游戏\\game.exe",
        "--flag",
        output,
        {"handshake_timeout_ms": 1500, "hook_dll": hook, "unknown": True},
    )
    assert session_id == 42
    assert len(library.calls) == 1
    call = library.calls[0]
    assert call[0] == "start"
    assert call[1] == "C:\\游戏\\game.exe"
    assert call[2] == "--flag"
    assert call[3] == str(output)
    options = json.loads(call[4])
    assert options == {"handshake_timeout_ms": 1500, "hook_dll": hook}
    assert "钩子" in call[4]


@pytest.mark.parametrize(
    "bad_options",
    [
        {"handshake_timeout_ms": "slow"},
        {"handshake_timeout_ms": -1},
        {"handshake_timeout_ms": 2.5},
        {"handshake_timeout_ms": True},
        {"hook_dll": 5},
    ],
)
def test_bridge_rejects_invalid_options_before_native_call(tmp_path, bad_options):
    library = _FakeLibrary()
    bridge = NativeGpuBridge(library=library, env={})
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.start_capture("game.exe", "", tmp_path / "out", bad_options)
    assert excinfo.value.code == 1
    assert library.calls == []


def test_bridge_maps_native_error_codes_and_last_error():
    library = _FakeLibrary()
    bridge = NativeGpuBridge(library=library, env={})
    library.start_result = (2, 0)
    library.errors["start"] = "target not found"
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.start_capture("missing.exe", "", "out", {})
    assert excinfo.value.code == 2
    assert "target not found" in str(excinfo.value)
    assert "PC_ERR_NOT_FOUND" in str(excinfo.value)

    library.trigger_result = 5
    library.errors["trigger"] = "unavailable"
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.trigger_capture(42, 1)
    assert excinfo.value.code == 5
    assert "unavailable" in str(excinfo.value)

    library.stop_result = 6
    library.errors["stop"] = "internal boom"
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.stop_capture(42)
    assert excinfo.value.code == 6
    assert "internal boom" in str(excinfo.value)


def test_bridge_validates_frames_and_shutdown_is_idempotent(tmp_path):
    library = _FakeLibrary()
    bridge = NativeGpuBridge(library=library, env={})
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.trigger_capture(42, 0)
    assert excinfo.value.code == 1
    assert library.calls == []

    bridge.shutdown()
    bridge.shutdown()
    assert [call for call in library.calls if call[0] == "shutdown"] == [("shutdown",)]


def test_bridge_rejects_duplicate_session_ids_and_releases_native_session(tmp_path):
    library = _FakeLibrary()
    library.start_result = (0, 42)
    bridge = NativeGpuBridge(library=library, env={})
    assert bridge.start_capture("game.exe", "", tmp_path / "out", {}) == 42
    bridge.stop_capture(42)
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.start_capture("game.exe", "", tmp_path / "out", {})
    assert "duplicate" in str(excinfo.value) or "monotonic" in str(excinfo.value)
    assert library.calls.count(("stop", 42)) == 2


def test_bridge_missing_native_library_is_clear_and_shutdown_lazy(tmp_path):
    missing = tmp_path / "missing.dll"
    bridge = NativeGpuBridge(lib_path=str(missing), env={})
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.start_capture("game.exe", "", tmp_path / "out", {})
    assert str(missing) in str(excinfo.value)
    assert "not found" in str(excinfo.value)

    # No library requested: shutdown must not touch the filesystem.
    lazy = NativeGpuBridge(bin_dir=str(tmp_path / "empty"), env={})
    assert lazy.shutdown() is None


def test_bridge_resolves_tool_and_hook_paths_from_bin_dir(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    suffix = ".exe" if os.name == "nt" else ""
    capture_exe = bin_dir / f"gpu_capture{suffix}"
    replay_exe = bin_dir / f"gpu_replay{suffix}"
    hook = bin_dir / "perfcattle_gpu_hook.dll"
    capture_exe.write_bytes(b"")
    replay_exe.write_bytes(b"")
    hook.write_bytes(b"")
    bridge = NativeGpuBridge(bin_dir=str(bin_dir), env={})
    assert bridge.capture_command() == [str(capture_exe)]
    assert bridge.replay_command() == [str(replay_exe)]
    assert bridge.find_hook_dll() == hook


def test_ctypes_library_wraps_missing_exports_into_bridge_error(monkeypatch):
    import perfcattle.gpu.bridge as bridge_module

    class _MissingExports:
        def __getattr__(self, name):
            raise AttributeError(name)

    monkeypatch.setattr(
        bridge_module.ctypes,
        "WinDLL",
        lambda path: _MissingExports(),
        raising=False,
    )
    monkeypatch.setattr(
        bridge_module.ctypes,
        "CDLL",
        lambda path: _MissingExports(),
        raising=False,
    )
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge_module.CtypesGpuLibrary("missing-exports.dll")
    message = str(excinfo.value)
    assert "missing-exports.dll" in message
    assert "export" in message.lower() or "incompatible" in message.lower()


def test_cli_runner_reports_timeout_and_captures_output(tmp_path):
    runner = CLIRunner()
    ok = runner.run(
        [sys.executable, "-c", "import sys; print('out'); sys.stderr.write('err')"],
        timeout=5,
    )
    assert isinstance(ok, SubprocessResult)
    assert ok.returncode == 0
    assert "out" in ok.stdout
    assert "err" in ok.stderr
    assert not ok.timed_out and not ok.cancelled

    timed = runner.run(
        [sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.1
    )
    assert timed.timed_out
    assert timed.returncode is not None


# ------------------------------------------------------- controller: fakes


class _FakeGpuBridge:
    def __init__(self, hook_path=None):
        self.hook_path = hook_path
        self.calls = []
        self.next_session_id = 7
        self.start_error = None
        self.trigger_error = None
        self.stop_error = None
        self.shutdown_error = None
        self.replay_error = None
        self.probe_error = None
        self.probe_result = {"available": True, "api": "d3d11"}
        self.replay_document = None
        self.on_trigger = None
        self.shutdown_calls = 0

    def find_hook_dll(self):
        return self.hook_path

    def start_capture(self, exe, args, output_dir, options):
        self.calls.append(("start", exe, args, str(output_dir), dict(options)))
        if self.start_error is not None:
            raise self.start_error
        return self.next_session_id

    def trigger_capture(self, session_id, frames):
        self.calls.append(("trigger", session_id, frames))
        if self.on_trigger is not None:
            self.on_trigger(session_id, frames)
        if self.trigger_error is not None:
            raise self.trigger_error

    def stop_capture(self, session_id):
        self.calls.append(("stop", session_id))
        if self.stop_error is not None:
            raise self.stop_error

    def replay_to_json(self, capture_path):
        self.calls.append(("replay", str(capture_path)))
        if self.replay_error is not None:
            raise self.replay_error
        return dict(self.replay_document or {"format": "perfcattle-gpu-capture"})

    def probe(self, api="d3d11"):
        self.calls.append(("probe", api))
        if self.probe_error is not None:
            raise self.probe_error
        return dict(self.probe_result)

    def shutdown(self):
        self.shutdown_calls += 1
        self.calls.append(("shutdown",))
        if self.shutdown_error is not None:
            raise self.shutdown_error


def _controller_env(tmp_path):
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    hook = tmp_path / "perfcattle_gpu_hook.dll"
    hook.write_bytes(b"hook")
    out_dir = tmp_path / "raw_capture"
    bridge = _FakeGpuBridge(hook_path=str(hook))
    events = []

    def callback(kind, payload):
        events.append((kind, payload))

    controller = GpuCaptureController(bridge=bridge, event_callback=callback)
    options = {"output_dir": str(out_dir), "hook_dll": str(hook)}
    return controller, bridge, events, exe, hook, out_dir, options


def _phases(events):
    return [
        payload.get("phase")
        for kind, payload in events
        if kind == "capture_progress"
    ]


# ----------------------------------------------------- controller lifecycle


def test_controller_start_trigger_stop_success_and_idempotent_stop(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)

    session = controller.start_desktop_capture(str(exe), "--flag", options)
    assert isinstance(session, GpuSession)
    assert session.session_id == 7
    assert session.active is True
    assert session.frames == 1
    assert session.output_dir == str(out_dir)
    assert Path(session.output_dir).is_dir()
    assert events[-1][0] == "capture_progress"
    assert events[-1][1]["scope"] == "gpu"
    assert events[-1][1]["phase"] == "started"
    assert events[-1][1]["action"] == "gpu_capture"
    assert events[-1][1]["session_id"] == 7
    start_call = bridge.calls[0]
    assert start_call[0] == "start"
    assert start_call[1] == str(exe)
    assert start_call[2] == "--flag"
    assert start_call[3] == str(out_dir)
    assert start_call[4]["hook_dll"] == str(hook)

    controller.trigger(session, frames=2)
    assert session.triggered is True
    assert session.frames == 2
    assert bridge.calls[-1] == ("trigger", 7, 2)
    assert events[-1][1]["phase"] == "triggered"
    assert events[-1][1]["frames"] == 2

    doc = make_document()
    write_capture_dir(out_dir, doc)
    capture = controller.stop(session)
    assert isinstance(capture, GpuCapture)
    assert capture.complete is True
    assert capture.api == "d3d11"
    assert capture.capture_dir == str(out_dir)
    assert capture.json_path == str(out_dir / "capture.json")
    assert capture.events == doc["events"]
    assert capture.resources == doc["resources"]
    assert capture.warnings == doc["warnings"]
    assert capture.summary["event_count"] == 3
    assert capture.summary["draw_count"] == 1
    assert capture.summary["resource_count"] == 2
    assert capture.replay is None
    assert session.active is False
    assert bridge.calls[-1] == ("stop", 7)
    completed = [p for k, p in events if k == "capture_progress" and p.get("phase") == "completed"]
    assert len(completed) == 1
    assert completed[0]["success"] is True
    assert completed[0]["capture"] is capture

    stop_count = len([c for c in bridge.calls if c[0] == "stop"])
    event_count = len(events)
    cached = controller.stop(session)
    assert cached is capture
    assert len([c for c in bridge.calls if c[0] == "stop"]) == stop_count
    assert len(events) == event_count


def test_controller_start_validation_and_errors(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    with pytest.raises(ValueError, match="not found"):
        controller.start_desktop_capture(str(tmp_path / "missing.exe"), "", options)
    assert bridge.calls == []

    with pytest.raises(ValueError, match="frames"):
        controller.start_desktop_capture(str(exe), "", {**options, "frames": 0})
    assert bridge.calls == []

    with pytest.raises(ValueError, match="hook"):
        controller.start_desktop_capture(
            str(exe), "", {**options, "hook_dll": str(tmp_path / "missing.dll")}
        )
    assert bridge.calls == []

    bridge.start_error = GpuBridgeError("launch failed", code=4)
    before = len(events)
    with pytest.raises(GpuBridgeError, match="launch failed"):
        controller.start_desktop_capture(str(exe), "", options)
    new_events = events[before:]
    assert any(kind == "error" and payload.get("scope") == "gpu" for kind, payload in new_events)
    assert _phases(new_events).count("failed") == 1


def test_controller_start_without_output_dir_creates_temp_dir(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    try:
        session = controller.start_desktop_capture(
            str(exe), "", {"hook_dll": str(hook)}
        )
        assert session.output_dir
        assert Path(session.output_dir).is_dir()
        controller.stop(session)
    finally:
        if Path(getattr(session, "output_dir", "")).is_dir():
            shutil.rmtree(session.output_dir, ignore_errors=True)


def test_controller_start_cleans_temp_dir_on_failure(tmp_path, monkeypatch):
    import perfcattle.gpu.controller as controller_module

    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    base = tmp_path / "created"
    base.mkdir()
    created = []

    def fake_mkdtemp(prefix=None):
        path = base / "{}_{}".format(prefix or "tmp", len(created))
        path.mkdir()
        created.append(path)
        return str(path)

    monkeypatch.setattr(
        controller_module,
        "tempfile",
        types.SimpleNamespace(mkdtemp=fake_mkdtemp),
    )

    with pytest.raises(ValueError, match="hook"):
        controller.start_desktop_capture(
            str(exe), "", {"hook_dll": str(tmp_path / "missing.dll")}
        )
    assert created and not created[0].exists()

    bridge.start_error = GpuBridgeError("start boom", code=4)
    with pytest.raises(GpuBridgeError, match="start boom"):
        controller.start_desktop_capture(str(exe), "", {"hook_dll": str(hook)})
    assert len(created) == 2 and not created[1].exists()


def test_controller_start_rejects_session_id_collision(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    first = controller.start_desktop_capture(str(exe), "", options)
    second_options = {**options, "output_dir": str(tmp_path / "raw_second")}
    with pytest.raises(GpuBridgeError, match="collision"):
        controller.start_desktop_capture(str(exe), "", second_options)
    assert first.active is True
    assert controller.active_sessions == [first]
    capture = controller.stop(first)
    assert capture.capture_dir == str(out_dir)


def test_controller_completed_cache_is_bounded(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    controller.MAX_COMPLETED_SESSIONS = 2
    sessions = []
    for index in range(3):
        bridge.next_session_id = index + 1
        target_dir = tmp_path / "cap_{}".format(index)
        session = controller.start_desktop_capture(
            str(exe), "", {**options, "output_dir": str(target_dir)}
        )
        write_capture_dir(target_dir, make_document())
        controller.stop(session)
        sessions.append(session)
    assert set(controller._completed) == {2, 3}


def test_controller_trigger_validation_and_failure_keeps_session_active(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    session = controller.start_desktop_capture(str(exe), "", options)
    with pytest.raises(ValueError, match="frames"):
        controller.trigger(session, frames=0)
    assert not any(call[0] == "trigger" for call in bridge.calls)
    events.clear()

    bridge.trigger_error = GpuBridgeError("trigger exploded", code=5)
    with pytest.raises(GpuBridgeError, match="trigger exploded"):
        controller.trigger(session, frames=1)
    assert session.active is True
    assert session.triggered is False
    failed = [p for k, p in events if k == "capture_progress" and p.get("phase") == "failed"]
    assert len(failed) == 1
    assert failed[0]["error"] == "trigger exploded"
    errors = [p for k, p in events if k == "error"]
    assert len(errors) == 1

    # Cleanup stop still works after a trigger failure.
    write_capture_dir(out_dir, make_document(complete=False))
    capture = controller.stop(session)
    assert capture.complete is False
    assert bridge.calls[-1] == ("stop", 7)
    assert session.active is False

    with pytest.raises(ValueError):
        controller.trigger(session, frames=1)


def test_controller_stop_missing_capture_emits_failed_and_returns_incomplete(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    session = controller.start_desktop_capture(str(exe), "", options)
    capture = controller.stop(session)
    assert capture.complete is False
    assert capture.error
    assert capture.capture_dir == str(out_dir)
    assert bridge.calls[-1] == ("stop", 7)
    assert _phases(events)[-1] == "failed"
    assert any(kind == "error" and payload.get("action") == "gpu_capture" for kind, payload in events)


def test_controller_stop_bridge_failure_cleans_registry_and_raises(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    session = controller.start_desktop_capture(str(exe), "", options)
    bridge.stop_error = GpuBridgeError("stop failed", code=4)
    with pytest.raises(GpuBridgeError, match="stop failed"):
        controller.stop(session)
    assert session.active is False
    assert bridge.calls[-1] == ("stop", 7)
    assert session.session_id not in controller._stop_locks
    assert _phases(events)[-1] == "failed"
    errors = [p for k, p in events if k == "error"]
    assert len(errors) == 1
    with pytest.raises(ValueError):
        controller.stop(session)


def test_controller_wait_for_capture_complete_timeout_and_cancel(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    session = controller.start_desktop_capture(str(exe), "", options)

    started = time.monotonic()
    assert controller.wait_for_capture(session, timeout=0.15, poll_interval=0.02) is False
    assert time.monotonic() - started >= 0.1

    write_capture_dir(out_dir, make_document(complete=False))
    assert controller.wait_for_capture(session, timeout=0.08, poll_interval=0.02) is False

    cancelled = threading.Event()
    cancelled.set()
    assert controller.wait_for_capture(session, timeout=1.0, cancel_event=cancelled) is False

    write_capture_dir(out_dir, make_document(complete=True))
    started = time.monotonic()
    assert controller.wait_for_capture(session, timeout=2.0, poll_interval=0.02) is True
    assert time.monotonic() - started < 0.5
    controller.stop(session)

    # Inactive / unknown sessions return False (never raise) per docstring.
    assert controller.wait_for_capture(session, timeout=0.05) is False
    assert controller.wait_for_capture(
        GpuSession(session_id=999, exe=str(exe)), timeout=0.05
    ) is False


def test_controller_concurrent_stop_serializes_and_reuses_result(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    session = controller.start_desktop_capture(str(exe), "", options)
    write_capture_dir(out_dir, make_document())
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait(timeout=3.0)
        try:
            results.append(controller.stop(session))
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)
    assert not errors
    assert len(results) == 2
    assert results[0] is results[1]
    assert len([call for call in bridge.calls if call[0] == "stop"]) == 1
    assert _phases(events).count("completed") == 1
    assert len([kind for kind, _ in events if kind == "error"]) == 0


def test_capture_desktop_frame_happy_path_emits_events_once(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)

    def on_trigger(_session_id, _frames):
        write_capture_dir(out_dir, make_document())

    bridge.on_trigger = on_trigger
    capture = controller.capture_desktop_frame(
        str(exe), "--flag", frames=1, timeout=2.0, options=options
    )
    assert capture.complete is True
    assert capture.api == "d3d11"
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    assert _phases(events) == ["started", "triggered", "completed"]
    assert len([k for k, _ in events if k == "error"]) == 0


def test_capture_desktop_frame_trigger_failure_stops_and_chains_cleanup(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    bridge.trigger_error = GpuBridgeError("trigger boom", code=5)
    with pytest.raises(GpuBridgeError, match="trigger boom"):
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=1.0, options=options
        )
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    assert _phases(events).count("failed") == 1
    assert len([k for k, _ in events if k == "error"]) == 1
    assert controller.active_sessions == []


def test_capture_desktop_frame_timeout_cleans_up(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=0.1, options=options
        )
    assert excinfo.value.code == "timeout"
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    assert _phases(events).count("failed") == 1
    assert len([k for k, _ in events if k == "error"]) == 1
    assert controller.active_sessions == []


def test_capture_desktop_frame_cancel_cleans_up(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    cancel = threading.Event()

    def on_trigger(_session_id, _frames):
        cancel.set()

    bridge.on_trigger = on_trigger
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=2.0, options=options, cancel_event=cancel
        )
    assert excinfo.value.code == "cancelled"
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    assert _phases(events).count("failed") == 1
    assert len([k for k, _ in events if k == "error"]) == 1
    assert controller.active_sessions == []


def _assert_single_failure_pair(events):
    failed = [
        payload
        for kind, payload in events
        if kind == "capture_progress"
        and payload.get("scope") == "gpu"
        and payload.get("phase") == "failed"
    ]
    errors = [
        payload
        for kind, payload in events
        if kind == "error" and payload.get("scope") == "gpu"
    ]
    assert len(failed) == 1
    assert len(errors) == 1
    assert failed[0]["action"] == "gpu_capture"
    assert errors[0]["action"] == "gpu_capture"


def test_capture_desktop_frame_trigger_and_cleanup_failure_emits_once(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    bridge.trigger_error = GpuBridgeError("trigger boom", code=5)
    bridge.stop_error = GpuBridgeError("stop boom", code=4)
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=1.0, options=options
        )
    assert "trigger boom" in str(excinfo.value)
    assert "cleanup failed" in str(excinfo.value)
    assert excinfo.value.code == 5
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    _assert_single_failure_pair(events)
    assert controller.active_sessions == []


def test_capture_desktop_frame_timeout_and_cleanup_failure_emits_once(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    bridge.stop_error = GpuBridgeError("stop boom", code=4)
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=0.1, options=options
        )
    assert excinfo.value.code == "timeout"
    assert "cleanup failed" in str(excinfo.value)
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    _assert_single_failure_pair(events)
    assert controller.active_sessions == []


def test_capture_desktop_frame_cancel_and_cleanup_failure_emits_once(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    cancel = threading.Event()
    bridge.on_trigger = lambda _session_id, _frames: cancel.set()
    bridge.stop_error = GpuBridgeError("stop boom", code=4)
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=2.0, options=options, cancel_event=cancel
        )
    assert excinfo.value.code == "cancelled"
    assert "cleanup failed" in str(excinfo.value)
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    _assert_single_failure_pair(events)
    assert controller.active_sessions == []


def test_capture_desktop_frame_non_bridge_error_with_cleanup_failure_emits_once(
    tmp_path, monkeypatch
):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    bridge.stop_error = GpuBridgeError("stop boom", code=4)

    def boom(*_args, **_kwargs):
        raise RuntimeError("wait exploded")

    monkeypatch.setattr(controller, "wait_for_capture", boom)
    with pytest.raises(RuntimeError, match="wait exploded"):
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=1.0, options=options
        )
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    _assert_single_failure_pair(events)
    assert controller.active_sessions == []


def test_controller_cancel_during_wait_cleans_up_once(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    ready = threading.Event()
    bridge.on_trigger = lambda _session_id, _frames: ready.set()
    cancel = threading.Event()
    outcome = []

    def run():
        try:
            controller.capture_desktop_frame(
                str(exe),
                "",
                frames=1,
                timeout=5.0,
                options=options,
                cancel_event=cancel,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    assert ready.wait(timeout=3.0)
    cancel.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert outcome and isinstance(outcome[0], GpuBridgeError)
    assert outcome[0].code == "cancelled"
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    _assert_single_failure_pair(events)
    assert controller.active_sessions == []


def test_controller_probe_replay_and_shutdown(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    assert controller.probe("d3d11") == {"available": True, "api": "d3d11"}
    assert bridge.calls[-1] == ("probe", "d3d11")

    bridge.probe_error = GpuBridgeError("probe bad", code=5)
    with pytest.raises(GpuBridgeError, match="probe bad"):
        controller.probe()
    assert len([k for k, _ in events if k == "error"]) == 1

    bridge.replay_document = {"format": "perfcattle-gpu-capture", "replay": {"supported": False}}
    assert controller.replay_json("raw") == bridge.replay_document
    assert bridge.calls[-1] == ("replay", "raw")
    bridge.replay_error = GpuBridgeError("replay bad", code=3)
    with pytest.raises(GpuBridgeError, match="replay bad"):
        controller.replay_json("raw")
    assert len([k for k, _ in events if k == "error"]) == 2

    session = controller.start_desktop_capture(str(exe), "", options)
    controller.shutdown()
    assert session.active is False
    assert bridge.shutdown_calls == 1
    assert ("stop", 7) in bridge.calls
    controller.shutdown()
    assert bridge.shutdown_calls == 1


def test_controller_shutdown_is_best_effort(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    session = controller.start_desktop_capture(str(exe), "", options)
    bridge.stop_error = GpuBridgeError("stop boom", code=4)
    bridge.shutdown_error = GpuBridgeError("shutdown boom", code=4)
    controller.shutdown()
    assert session.active is False
    assert bridge.shutdown_calls == 1


# ------------------------------------------------------- GPU capture store


def test_store_sanitizes_and_rejects_traversal(tmp_path):
    assert sanitize_component("../evil path") == "evil_path"
    assert sanitize_component("..") == "capture"
    assert sanitize_component("") == "capture"
    scene_dir = tmp_path / "scene"
    write_capture_dir(scene_dir / "gpu" / "gpu_1")
    assert resolve_capture_file(scene_dir, "../evil") is None
    assert resolve_capture_file(scene_dir, "a/b") is None
    assert resolve_capture_file(scene_dir, "") is None
    found = resolve_capture_file(scene_dir, "gpu_1")
    assert found == scene_dir / "gpu" / "gpu_1" / "capture.json"


def test_store_sanitizes_windows_reserved_device_names():
    reserved = (
        "CON",
        "con.txt",
        "PRN",
        "prn.log",
        "AUX",
        "NUL",
        "COM1",
        "com9.tmp",
        "LPT1",
        "lpt9.dat",
    )
    for name in reserved:
        assert sanitize_component(name) == "capture", name
        assert is_safe_component(name) is False, name
    assert sanitize_component("console") == "console"
    assert sanitize_component("COM10") == "COM10"
    assert is_safe_component("console") is True


def test_store_archive_writes_manifest_and_prefers_replay_for_detail(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    source = write_capture_dir(tmp_path / "raw", make_document())
    capture = GpuCapture(
        capture_dir=str(source),
        json_path=str(source / "capture.json"),
        complete=True,
        api="d3d11",
        summary=summarize_capture(make_document()),
        events=make_document()["events"],
        resources=make_document()["resources"],
        warnings=make_document()["warnings"],
        replay={**make_document(), "replay": {"supported": False, "thumbnail": None}},
    )
    entry = archive_gpu_capture(
        scene_dir, capture, name="capture one", exe="game.exe", args="--x"
    )
    assert entry["name"] == "capture_one"
    assert entry["path"] == f"{GPU_DIRNAME}/capture_one/{CAPTURE_SIDECAR_FILENAME}"
    assert entry["has_replay"] is True
    assert entry["api"] == "d3d11"
    assert entry["complete"] is True
    assert entry["event_count"] == 3
    capture_dir = scene_dir / "gpu" / "capture_one"
    assert (capture_dir / CAPTURE_BINARY_FILENAME).is_file()
    assert (capture_dir / CAPTURE_SIDECAR_FILENAME).is_file()
    replay_doc = load_capture_json(capture_dir / "replay.json")
    assert replay_doc["replay"]["supported"] is False

    manifest = load_manifest(scene_dir)
    assert manifest["captures"][0]["name"] == "capture_one"
    listed = list_gpu_report_captures(scene_dir)
    assert len(listed) == 1
    assert listed[0]["name"] == "capture_one"
    assert listed[0]["kind"] == "gpu"
    assert listed[0]["size"] > 0
    assert resolve_capture_file(scene_dir, "capture_one") == capture_dir / "replay.json"


def test_store_wraps_bare_replay_section_into_valid_document(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    source = write_capture_dir(tmp_path / "raw")
    doc = make_document()
    capture = GpuCapture(
        capture_dir=str(source),
        json_path=str(source / "capture.json"),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
        replay={
            "supported": False,
            "warnings": ["replay warning"],
            "thumbnail": None,
        },
    )
    archive_gpu_capture(scene_dir, capture, name="cap")
    replay_path = scene_dir / "gpu" / "cap" / "replay.json"
    replay_doc = load_capture_json(replay_path)
    assert validate_capture(replay_doc) == []
    assert replay_doc["replay"]["supported"] is False
    assert replay_doc["replay"]["thumbnail"] is None
    assert resolve_capture_file(scene_dir, "cap") == replay_path


def _thumbnail_rgba(width, height):
    data = bytearray()
    for y in range(height):
        for x in range(width):
            data.extend(
                (
                    (x * 37 + 5) & 0xFF,
                    (y * 53 + 7) & 0xFF,
                    ((x + y) * 29 + 11) & 0xFF,
                    0xFF,
                )
            )
    return bytes(data)


def test_store_archive_converts_rgba_thumbnail_to_png_and_updates_metadata(
    tmp_path,
):
    from perfcattle.unity.frame_assets import encode_png

    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    width, height = 3, 2
    doc["thumbnail"] = {
        "file": "thumbnail.rgba",
        "width": width,
        "height": height,
        "format": "rgba8",
    }
    source = write_capture_dir(tmp_path / "raw", doc)
    raw = _thumbnail_rgba(width, height)
    (source / "thumbnail.rgba").write_bytes(raw)
    replay_doc = {**doc, "replay": {"supported": False, "thumbnail": None}}
    capture = GpuCapture(
        capture_dir=str(source),
        json_path=str(source / "capture.json"),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
        replay=replay_doc,
        thumbnail=doc["thumbnail"],
    )
    entry = archive_gpu_capture(scene_dir, capture, name="thumb_cap")
    dest = scene_dir / "gpu" / "thumb_cap"
    assert (dest / "thumbnail.png").is_file()
    assert not (dest / "thumbnail.rgba").exists()
    assert (dest / "thumbnail.png").read_bytes() == encode_png(
        raw, width, height
    )
    expected = {
        "file": "thumbnail.png",
        "width": width,
        "height": height,
        "format": "png",
    }
    archived = load_capture_json(dest / "capture.json")
    assert validate_capture(archived) == []
    assert archived["thumbnail"] == expected
    archived_replay = load_capture_json(dest / "replay.json")
    assert archived_replay["thumbnail"] == expected
    assert entry["has_thumbnail"] is True
    assert entry["thumbnail"] == expected
    assert entry["summary"]["has_thumbnail"] is True
    assert entry["summary"]["thumbnail"] == expected
    manifest = load_manifest(scene_dir)
    saved = [item for item in manifest["captures"] if item["name"] == "thumb_cap"]
    assert saved and saved[0]["thumbnail"] == expected
    assert saved[0]["has_thumbnail"] is True
    listed = list_gpu_report_captures(scene_dir)
    assert listed[0]["thumbnail"] == expected
    assert listed[0]["has_thumbnail"] is True


def test_store_archive_copies_png_thumbnail_and_keeps_dims(tmp_path):
    from perfcattle.unity.frame_assets import encode_png

    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.png",
        "width": 2,
        "height": 2,
        "format": "png",
    }
    source = write_capture_dir(tmp_path / "raw", doc)
    png = encode_png(_thumbnail_rgba(2, 2), 2, 2)
    (source / "thumbnail.png").write_bytes(png)
    capture = GpuCapture(
        capture_dir=str(source),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
    )
    entry = archive_gpu_capture(scene_dir, capture, name="png_cap")
    dest = scene_dir / "gpu" / "png_cap"
    assert (dest / "thumbnail.png").read_bytes() == png
    assert load_capture_json(dest / "capture.json")["thumbnail"] == doc["thumbnail"]
    assert entry["thumbnail"] == doc["thumbnail"]


def test_store_archive_rejects_traversal_thumbnail_name(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    doc["thumbnail"] = {
        "file": "../outside.png",
        "width": 2,
        "height": 2,
        "format": "png",
    }
    source = write_capture_dir(tmp_path / "raw", doc)
    (tmp_path / "outside.png").write_bytes(b"secret")
    capture = GpuCapture(
        capture_dir=str(source),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
    )
    entry = archive_gpu_capture(scene_dir, capture, name="bad_thumb")
    dest = scene_dir / "gpu" / "bad_thumb"
    assert not (dest / "thumbnail.png").exists()
    assert not (dest / "outside.png").exists()
    assert entry["has_thumbnail"] is False
    assert entry["thumbnail"] is None
    archived = load_capture_json(dest / "capture.json")
    assert "thumbnail" not in archived


def test_store_archive_skips_thumbnail_for_invalid_capture(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.rgba",
        "width": 2,
        "height": 2,
        "format": "rgba8",
    }
    source = write_capture_dir(
        tmp_path / "raw",
        doc,
        binary_bytes=encode_capture_binary(doc, truncate=8),
    )
    (source / "thumbnail.rgba").write_bytes(_thumbnail_rgba(2, 2))
    capture = GpuCapture(
        capture_dir=str(source),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
    )
    entry = archive_gpu_capture(scene_dir, capture, name="invalid_thumb")
    dest = scene_dir / "gpu" / "invalid_thumb"
    assert entry["complete"] is False
    assert entry["valid"] is False
    assert not (dest / "thumbnail.png").exists()
    assert not (dest / "thumbnail.rgba").exists()
    assert entry["has_thumbnail"] is False
    archived = load_capture_json(dest / "capture.json")
    assert "thumbnail" not in archived


def test_store_archive_rejects_invalid_png_thumbnail(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.png",
        "width": 2,
        "height": 2,
        "format": "png",
    }
    source = write_capture_dir(tmp_path / "raw_bad_png", doc)
    # Forged PNG header/IHDR with no complete chunks (truncated/corrupt).
    (source / "thumbnail.png").write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\x0dIHDR"
        + b"\x00\x00\x00\x02\x00\x00\x00\x02"
    )
    capture = GpuCapture(
        capture_dir=str(source),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
    )
    entry = archive_gpu_capture(scene_dir, capture, name="bad_png")
    dest = scene_dir / "gpu" / "bad_png"
    assert not (dest / "thumbnail.png").exists()
    assert entry["has_thumbnail"] is False
    assert entry["thumbnail"] is None
    assert load_capture_json(dest / "capture.json").get("thumbnail") is None
    assert "thumbnail" not in load_capture_json(dest / "capture.json")


def test_store_archive_uses_actual_png_dimensions_when_metadata_differs(tmp_path):
    from perfcattle.unity.frame_assets import encode_png

    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.png",
        "width": 5,
        "height": 7,
        "format": "png",
    }
    source = write_capture_dir(tmp_path / "raw_wrong_dims", doc)
    png = encode_png(_thumbnail_rgba(2, 2), 2, 2)
    (source / "thumbnail.png").write_bytes(png)
    capture = GpuCapture(
        capture_dir=str(source),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
    )
    entry = archive_gpu_capture(scene_dir, capture, name="wrong_dims")
    dest = scene_dir / "gpu" / "wrong_dims"
    expected = {
        "file": "thumbnail.png",
        "width": 2,
        "height": 2,
        "format": "png",
    }
    assert (dest / "thumbnail.png").read_bytes() == png
    assert load_capture_json(dest / "capture.json")["thumbnail"] == expected
    assert entry["thumbnail"] == expected
    assert entry["summary"]["thumbnail"] == expected
    assert entry["has_thumbnail"] is True


def test_store_archive_removes_thumbnail_when_metadata_sync_fails(
    tmp_path, monkeypatch
):
    import perfcattle.gpu.store as gpu_store

    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.rgba",
        "width": 2,
        "height": 2,
        "format": "rgba8",
    }
    source = write_capture_dir(tmp_path / "raw_sync_fail", doc)
    (source / "thumbnail.rgba").write_bytes(_thumbnail_rgba(2, 2))
    capture = GpuCapture(
        capture_dir=str(source),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
    )
    real_update = gpu_store._update_archived_thumbnail_metadata
    calls = []

    def failing_update(dest_dir, metadata):
        calls.append(metadata)
        if metadata is not None:
            return False
        return real_update(dest_dir, metadata)

    monkeypatch.setattr(
        gpu_store, "_update_archived_thumbnail_metadata", failing_update
    )
    entry = archive_gpu_capture(scene_dir, capture, name="sync_fail")
    dest = scene_dir / "gpu" / "sync_fail"
    assert calls and calls[0] is not None
    assert len(calls) >= 2 and calls[-1] is None
    assert not (dest / "thumbnail.png").exists()
    assert not (dest / "thumbnail.rgba").exists()
    assert "thumbnail" not in load_capture_json(dest / "capture.json")
    assert entry["has_thumbnail"] is False
    assert entry["thumbnail"] is None


def test_store_listing_requires_thumbnail_file_presence(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.png",
        "width": 2,
        "height": 2,
        "format": "png",
    }
    write_capture_dir(scene_dir / "gpu" / "missing_thumb", doc)
    listed = list_gpu_report_captures(scene_dir)
    assert len(listed) == 1
    assert listed[0]["has_thumbnail"] is False
    assert listed[0]["thumbnail"] is None
    assert listed[0]["summary"]["has_thumbnail"] is False
    assert listed[0]["summary"]["thumbnail"] is None

    (scene_dir / "gpu" / "missing_thumb" / "thumbnail.png").write_bytes(
        b"\x89PNG\r\n\x1a\n"
    )
    listed = list_gpu_report_captures(scene_dir)
    assert listed[0]["has_thumbnail"] is True
    assert listed[0]["thumbnail"] == doc["thumbnail"]
    assert listed[0]["summary"]["has_thumbnail"] is True


def test_store_resolve_thumbnail_path_rejects_unsupported_names(tmp_path):
    from perfcattle.gpu.store import resolve_thumbnail_path

    capture_dir = tmp_path / "cap"
    capture_dir.mkdir()
    (capture_dir / "evil.png").write_bytes(b"evil")
    metadata = {"file": "evil.png", "width": 2, "height": 2, "format": "png"}
    assert resolve_thumbnail_path(capture_dir, metadata) is None

    (capture_dir / "thumbnail.png").write_bytes(b"png")
    assert resolve_thumbnail_path(
        capture_dir, {"file": "thumbnail.png", "width": 2, "height": 2, "format": "png"}
    ) == capture_dir / "thumbnail.png"


def test_controller_load_capture_exposes_thumbnail_metadata_and_path(tmp_path):
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.rgba",
        "width": 2,
        "height": 2,
        "format": "rgba8",
    }
    source = write_capture_dir(tmp_path / "raw", doc)
    (source / "thumbnail.rgba").write_bytes(_thumbnail_rgba(2, 2))
    controller = GpuCaptureController(bridge=object())
    session = GpuSession(
        session_id=1, exe="game.exe", output_dir=str(source)
    )
    capture = controller._load_capture(session)
    assert capture.complete is True
    assert capture.thumbnail == doc["thumbnail"]
    assert Path(capture.thumbnail_path) == source / "thumbnail.rgba"

    # A missing thumbnail file keeps the metadata but exposes no path.
    (source / "thumbnail.rgba").unlink()
    capture = controller._load_capture(session)
    assert capture.complete is True
    assert capture.thumbnail == doc["thumbnail"]
    assert capture.thumbnail_path == ""

    # Traversal names never resolve, even when the target exists.
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")
    traversal_doc = make_document()
    traversal_doc["thumbnail"] = {
        "file": "../outside.png",
        "width": 2,
        "height": 2,
        "format": "png",
    }
    traversal_source = write_capture_dir(tmp_path / "raw_traversal", traversal_doc)
    session2 = GpuSession(
        session_id=2, exe="game.exe", output_dir=str(traversal_source)
    )
    capture = controller._load_capture(session2)
    assert capture.thumbnail == traversal_doc["thumbnail"]
    assert capture.thumbnail_path == ""


def test_store_manifest_ignores_unsafe_entries(tmp_path):
    scene_dir = tmp_path / "scene"
    (scene_dir / "gpu").mkdir(parents=True)
    manifest = {
        "version": 1,
        "captures": [
            {"name": "../escape", "path": "../escape/capture.json"},
            {"name": "a/b", "path": "gpu/a/b/capture.json"},
        ],
    }
    (scene_dir / "gpu" / MANIFEST_FILENAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    assert list_gpu_report_captures(scene_dir) == []


# ------------------------------------------------- service integration


class _DummyUnity:
    def stop(self, *args, **kwargs):
        return {}

    def finalize(self):
        return None


def _real_store(tmp_path):
    from perfcattle.report.manager import ReportStore

    report_dir = tmp_path / "report"
    report_dir.mkdir(exist_ok=True)
    store = ReportStore()
    store.report_dir = str(report_dir)
    store._log_io.report_dir = str(report_dir)
    return store


def _make_service(tmp_path, gpu_controller=None, store=None):
    from perfcattle.application.service import PerfCattleService

    return PerfCattleService(
        devices=object(),
        store=store if store is not None else _real_store(tmp_path),
        unity=_DummyUnity(),
        selection_cache=object(),
        gpu_controller=gpu_controller,
    )


class _FakeGpuController:
    def __init__(self, source_dir=None):
        self.calls = []
        self.events = []
        self.source_dir = source_dir
        self.complete = True
        self.error = None
        self.replay_document = {
            "format": "perfcattle-gpu-capture",
            "format_version": 1,
            "api": "d3d11",
            "adapter": {"vendor_id": 0, "device_id": 0, "description": ""},
            "frame": {"index": 0, "begin_ns": 0, "end_ns": 1},
            "resources": [],
            "events": [],
            "warnings": [],
            "complete": True,
            "replay": {"supported": False, "thumbnail": None, "warnings": [], "unsupported": []},
        }
        self.replay_error = None
        self.shutdown_calls = 0
        self.probe_result = {"api": "d3d11", "available": True}
        self.start_result = None
        self.trigger_result = None
        self.stop_result = None
        self.set_event_callback_calls = []

    def set_event_callback(self, callback):
        self.set_event_callback_calls.append(callback)

    def _emit(self, kind, payload):
        for callback in self.set_event_callback_calls:
            callback(kind, payload)

    def _capture(self, exe="game.exe", args=""):
        doc = make_document()
        return GpuCapture(
            capture_dir=str(self.source_dir),
            json_path=str(Path(self.source_dir) / "capture.json"),
            complete=self.complete,
            api="d3d11",
            summary=summarize_capture(doc),
            events=doc["events"],
            resources=doc["resources"],
            warnings=doc["warnings"],
            session_id=11,
            exe=str(exe),
            args=str(args),
            started_at=100.0,
            completed_at=101.0,
        )

    def probe(self, api="d3d11"):
        self.calls.append(("probe", api))
        if self.error is not None:
            raise self.error
        return dict(self.probe_result)

    def start_desktop_capture(self, exe, args="", options=None):
        self.calls.append(("start", exe, args, dict(options or {})))
        if self.error is not None:
            raise self.error
        if self.start_result is not None:
            return self.start_result
        return GpuSession(session_id=11, exe=str(exe), args=str(args), output_dir=str(self.source_dir))

    def trigger(self, session, frames=1):
        self.calls.append(("trigger", session, frames))
        if self.error is not None:
            raise self.error
        return None

    def stop(self, session):
        self.calls.append(("stop", session))
        if self.error is not None:
            raise self.error
        if self.stop_result is not None:
            return self.stop_result
        return self._capture(session.exe, session.args)

    def capture_desktop_frame(self, exe, args="", frames=1, timeout=10.0, options=None, cancel_event=None):
        self.calls.append(("frame", exe, args, frames, timeout, dict(options or {})))
        if self.error is not None:
            raise self.error
        self._emit(
            "capture_progress",
            {
                "scope": "gpu",
                "phase": "started",
                "action": "gpu_capture",
                "exe": exe,
                "frames": frames,
            },
        )
        self._emit(
            "capture_progress",
            {
                "scope": "gpu",
                "phase": "triggered",
                "action": "gpu_capture",
                "frames": frames,
            },
        )
        capture = self._capture(exe, args)
        self._emit(
            "capture_progress",
            {
                "scope": "gpu",
                "phase": "completed",
                "action": "gpu_capture",
                "success": capture.complete,
                "capture": capture,
            },
        )
        return capture

    def replay_json(self, capture_path):
        self.calls.append(("replay", str(capture_path)))
        if self.replay_error is not None:
            raise self.replay_error
        return dict(self.replay_document)

    def shutdown(self):
        self.shutdown_calls += 1
        self.calls.append(("shutdown",))
        return None


def test_service_gpu_capture_archives_standalone_scene_and_exposes_report(tmp_path):
    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    service = _make_service(tmp_path, fake)
    events = []
    service.subscribe(lambda event: events.append(event))
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")

    capture = service.gpu_capture_desktop_frame(
        str(exe), "--flag", frames=1, timeout=5.0, options={"app": "demo.app"}
    )
    assert fake.calls[0][0] == "frame"
    assert fake.calls[0][1:6] == (str(exe), "--flag", 1, 5.0, {"app": "demo.app"})
    assert capture.scene
    assert capture.scene.startswith("gpu_")
    scene_dir = Path(service.store.report_dir) / capture.scene
    assert (scene_dir / "result.json").is_file()
    result = json.loads((scene_dir / "result.json").read_text(encoding="utf-8"))
    assert result["app"] == "demo.app"
    assert result["model"] == "gpu"
    assert result["devices"] == "local"
    assert result["video"] == 0
    assert result["cores"] == 0
    assert result["ctime"]

    manifest_path = scene_dir / "gpu" / MANIFEST_FILENAME
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(manifest["captures"]) == 1
    entry = manifest["captures"][0]
    capture_dir = scene_dir / "gpu" / entry["name"]
    assert (capture_dir / CAPTURE_BINARY_FILENAME).is_file()
    assert (capture_dir / CAPTURE_SIDECAR_FILENAME).is_file()
    assert (capture_dir / "replay.json").is_file()
    assert entry["kind"] == "gpu"
    assert entry["path"] == f"gpu/{entry['name']}/capture.json"
    assert entry["api"] == "d3d11"
    assert entry["complete"] is True
    assert entry["event_count"] == 3
    assert entry["has_replay"] is True
    assert capture.archive_dir == str(capture_dir)
    assert capture.replay is not None
    assert capture.name == entry["name"]

    archived = [
        event for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "gpu"
        and event.payload.get("phase") == "archived"
    ]
    assert len(archived) == 1
    assert archived[0].payload["scene"] == capture.scene
    assert archived[0].payload["name"] == entry["name"]

    reports = service.list_reports()
    assert [report.scene for report in reports] == [capture.scene]
    assert reports[0].model == "gpu"
    assert reports[0].platform == "Windows"
    assert reports[0].app == "demo.app"

    data = service.load_report(capture.scene)
    gpu_captures = [item for item in data.captures if item["kind"] == "gpu"]
    assert len(gpu_captures) == 1
    assert gpu_captures[0]["name"] == entry["name"]
    assert gpu_captures[0]["path"] == entry["path"]
    assert gpu_captures[0]["size"] > 0
    assert gpu_captures[0]["api"] == "d3d11"
    assert gpu_captures[0]["complete"] is True


def test_service_gpu_capture_uses_requested_or_last_apm_scene(tmp_path):
    report_dir = tmp_path / "report"
    scene_dir = report_dir / "scene_a"
    scene_dir.mkdir(parents=True)
    (scene_dir / "result.json").write_text(
        json.dumps(
            {
                "app": "com.example",
                "platform": "Android",
                "model": "normal",
                "devices": "Pixel",
                "ctime": "2026-01-01-00-00-00",
                "video": 0,
                "cores": 8,
            }
        ),
        encoding="utf-8",
    )
    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    service = _make_service(tmp_path, fake)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")

    capture = service.gpu_capture_desktop_frame(
        str(exe), "", options={"scene": "scene_a"}
    )
    assert capture.scene == "scene_a"
    assert (scene_dir / "gpu" / MANIFEST_FILENAME).is_file()
    assert [report.scene for report in service.list_reports()] == ["scene_a"]
    data = service.load_report("scene_a")
    assert any(item["kind"] == "gpu" for item in data.captures)

    # Invalid requested scene is rejected before any capture starts.
    calls_before = list(fake.calls)
    with pytest.raises(ValueError):
        service.gpu_capture_desktop_frame(
            str(exe), "", options={"scene": "../escape"}
        )
    assert fake.calls == calls_before

    # Just-finished APM scene is reused when no explicit scene is given.
    from perfcattle.application.models import ReportInfo

    fake2 = _FakeGpuController(source)
    service2 = _make_service(tmp_path, fake2)
    service2._last_report = ReportInfo(scene="scene_a")
    capture2 = service2.gpu_capture_desktop_frame(str(exe), "")
    assert capture2.scene == "scene_a"
    manifest = load_manifest(scene_dir)
    assert len(manifest["captures"]) == 2


def test_service_gpu_methods_delegate_and_shutdown_is_idempotent(tmp_path):
    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    service = _make_service(tmp_path, fake)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")

    assert service.gpu_probe("d3d11") == {"api": "d3d11", "available": True}
    session = service.gpu_start_capture(str(exe), "--x", {"output_dir": str(source)})
    assert fake.calls[-1][0] == "start"
    assert service.gpu_trigger_capture(session, frames=2) is None
    assert fake.calls[-1][0] == "trigger"
    capture = service.gpu_stop_capture(session)
    assert capture.complete is True
    assert fake.calls[-1][0] == "stop"
    assert service.gpu_replay_json(str(source)) == fake.replay_document
    assert fake.calls[-1][0] == "replay"

    service.gpu_shutdown()
    service.gpu_shutdown()
    assert fake.shutdown_calls == 1


def test_service_pending_gpu_scene_merges_when_apm_report_finishes(tmp_path):
    from perfcattle.application import service as service_module

    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    service = _make_service(tmp_path, fake)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    service._state = service_module._STATE_RUNNING
    capture = service.gpu_capture_desktop_frame(
        str(exe), "", options={"app": "demo"}
    )
    pending_scene = capture.scene
    assert service._pending_gpu_scenes == [pending_scene]
    pending_dir = Path(service.store.report_dir) / pending_scene
    assert (pending_dir / "gpu" / MANIFEST_FILENAME).is_file()

    dest_scene = "apm_2026-01-01-00-00-00"
    dest_dir = Path(service.store.report_dir) / dest_scene
    dest_dir.mkdir()
    (dest_dir / "result.json").write_text(
        json.dumps(
            {
                "app": "demo.app",
                "platform": "Android",
                "model": "normal",
                "devices": "Pixel",
                "ctime": "2026-01-01-00-00-00",
                "video": 0,
                "cores": 8,
            }
        ),
        encoding="utf-8",
    )
    service._state = service_module._STATE_IDLE
    service._merge_pending_gpu_scenes(dest_scene)

    assert not pending_dir.exists()
    assert service._pending_gpu_scenes == []
    merged = list_gpu_report_captures(dest_dir)
    assert len(merged) == 1
    assert merged[0]["name"] == capture.name
    listed = service.list_reports()
    assert [report.scene for report in listed] == [dest_scene]


def test_service_gpu_errors_publish_error_event_once_and_do_not_need_native(tmp_path):
    service = _make_service(tmp_path)
    # Non-GPU operations never construct a GPU controller or load native code.
    assert service._gpu_controller is None
    assert service.list_reports() == []
    assert service._gpu_controller is None
    assert service.gpu_shutdown() is None
    assert service._gpu_controller is None

    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    fake.error = GpuBridgeError("no native gpu", code=5)
    service = _make_service(tmp_path, fake)
    events = []
    service.subscribe(lambda event: events.append(event))
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    with pytest.raises(GpuBridgeError, match="native gpu"):
        service.gpu_capture_desktop_frame(str(exe), "")
    errors = [event for event in events if event.kind == "error"]
    assert len(errors) == 1
    assert errors[0].payload["scope"] == "gpu"
    assert errors[0].payload["action"] == "gpu_capture"


def test_service_gpu_archive_failure_publishes_error_and_raises(tmp_path):
    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    fake.replay_error = GpuBridgeError("replay blew up", code=4)
    # Remove the source capture files so archiving fails after capture.
    fake.source_dir = str(tmp_path / "vanished")
    service = _make_service(tmp_path, fake)
    events = []
    service.subscribe(lambda event: events.append(event))
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    with pytest.raises(Exception):
        service.gpu_capture_desktop_frame(str(exe), "")
    assert any(
        event.kind == "error" and event.payload.get("scope") == "gpu"
        for event in events
    )


def test_service_gpu_replay_failure_updates_manifest_warning_count(tmp_path):
    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    fake.replay_error = GpuBridgeError("replay failed", code=4)
    service = _make_service(tmp_path, fake)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    capture = service.gpu_capture_desktop_frame(str(exe), "", options={"app": "demo"})
    # Replay export is optional metadata: the structurally valid capture stays
    # complete and openable, with an explicit replay-failure marker/warning.
    assert capture.complete is True
    assert capture.error == ""
    assert capture.verification == "replay_failed"
    assert "replay export failed" in capture.replay_error
    assert any("replay export failed" in warning for warning in capture.warnings)
    assert len(capture.warnings) == 2
    assert capture.summary["complete"] is True
    assert capture.summary["warning_count"] == 2
    assert capture.summary["verification"] == "replay_failed"
    assert capture.summary["replay_error"] == capture.replay_error
    scene_dir = Path(service.store.report_dir) / capture.scene
    manifest = load_manifest(scene_dir)
    entry = manifest["captures"][0]
    assert entry["name"] == capture.name
    assert entry["complete"] is True
    assert entry["valid"] is True
    assert entry["validation_errors"] == []
    assert entry["verification"] == "replay_failed"
    assert entry["replay_error"] == capture.replay_error
    assert entry["warning_count"] == 2
    assert entry["summary"]["warning_count"] == 2
    assert entry["summary"]["verification"] == "replay_failed"
    assert any("replay export failed" in warning for warning in entry["warnings"])
    archived = load_capture_json(Path(capture.archive_dir) / CAPTURE_SIDECAR_FILENAME)
    assert archived["complete"] is True
    assert archived["verification"] == "replay_failed"
    assert archived["replay_error"] == capture.replay_error
    assert archived["replay"]["supported"] is False
    assert archived["replay"]["error"] == capture.replay_error
    assert any("replay export failed" in warning for warning in archived["warnings"])
    listed = list_gpu_report_captures(scene_dir)
    assert listed[0]["complete"] is True
    assert listed[0]["valid"] is True
    assert listed[0]["validation_errors"] == []
    assert listed[0]["verification"] == "replay_failed"
    assert listed[0]["summary"]["warning_count"] >= 2
    assert any("replay export failed" in warning for warning in listed[0]["warnings"])

    # Desktop capture loading opens the capture (pair is valid) instead of
    # refusing it; the replay failure remains visible in the loaded document.
    from perfcattle.desktop.widgets.capture_detail import load_capture

    report = {"scene": capture.scene, "path": str(scene_dir)}
    kind, document, _path = load_capture(report, capture.name)
    assert kind == "gpu"
    assert document["complete"] is True
    assert document["verification"] == "replay_failed"
    assert document["replay"]["supported"] is False
    assert any("replay export failed" in warning for warning in document["warnings"])


def test_service_gpu_cancel_during_wait_stops_and_emits_once(tmp_path):
    controller, bridge, _events, exe, hook, out_dir, options = _controller_env(tmp_path)
    service = _make_service(tmp_path, controller)
    events = []
    service.subscribe(lambda event: events.append(event))
    ready = threading.Event()
    bridge.on_trigger = lambda _session_id, _frames: ready.set()
    cancel = threading.Event()
    outcome = []

    def run():
        try:
            service.gpu_capture_desktop_frame(
                str(exe),
                "",
                frames=1,
                timeout=5.0,
                options=options,
                cancel_event=cancel,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    assert ready.wait(timeout=3.0)
    cancel.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert outcome and isinstance(outcome[0], GpuBridgeError)
    assert outcome[0].code == "cancelled"
    assert [call[0] for call in bridge.calls] == ["start", "trigger", "stop"]
    assert controller.active_sessions == []
    failed = [
        event
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "gpu"
        and event.payload.get("phase") == "failed"
    ]
    errors = [
        event
        for event in events
        if event.kind == "error" and event.payload.get("scope") == "gpu"
    ]
    assert len(failed) == 1
    assert len(errors) == 1


def test_service_pending_gpu_partial_merge_retains_failed_capture_for_retry(
    tmp_path, monkeypatch
):
    from perfcattle.application import service as service_module
    from perfcattle.gpu import store as store_module

    report_dir = tmp_path / "report"
    report_dir.mkdir(exist_ok=True)
    service = _make_service(tmp_path)
    pending_scene = "gpu_20260101_000000"
    pending_dir = report_dir / pending_scene
    pending_dir.mkdir()
    src1 = write_capture_dir(tmp_path / "raw_a")
    src2 = write_capture_dir(tmp_path / "raw_b")
    cap_a = _FakeGpuController(src1)._capture()
    cap_b = _FakeGpuController(src2)._capture()
    archive_gpu_capture(pending_dir, cap_a, name="cap_a")
    archive_gpu_capture(pending_dir, cap_b, name="cap_b")
    with service._lock:
        service._pending_gpu_scenes.append(pending_scene)
    dest_scene = "apm_partial_scene"
    dest_dir = report_dir / dest_scene
    dest_dir.mkdir()
    service._state = service_module._STATE_IDLE

    real_move = shutil.move

    def flaky_move(src, dst, *args, **kwargs):
        if Path(src).name == "cap_a":
            raise OSError("disk busy")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(store_module.shutil, "move", flaky_move)
    service._merge_pending_gpu_scenes(dest_scene)

    assert service._pending_gpu_scenes == [pending_scene]
    assert pending_dir.is_dir()
    assert (pending_dir / "gpu" / "cap_a").is_dir()
    assert not (pending_dir / "gpu" / "cap_b").exists()
    merged = list_gpu_report_captures(dest_dir)
    assert [entry["name"] for entry in merged] == ["cap_b"]

    monkeypatch.setattr(store_module.shutil, "move", real_move)
    service._merge_pending_gpu_scenes(dest_scene)
    assert service._pending_gpu_scenes == []
    assert not pending_dir.exists()
    merged = list_gpu_report_captures(dest_dir)
    assert sorted(entry["name"] for entry in merged) == ["cap_a", "cap_b"]


def test_service_gpu_invalid_requested_scene_publishes_failed_and_error(tmp_path):
    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    service = _make_service(tmp_path, fake)
    events = []
    service.subscribe(lambda event: events.append(event))
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    with pytest.raises(ValueError):
        service.gpu_capture_desktop_frame(
            str(exe), "", options={"scene": "../escape"}
        )
    assert fake.calls == []
    failed = [
        event
        for event in events
        if event.kind == "capture_progress"
        and event.payload.get("scope") == "gpu"
        and event.payload.get("phase") == "failed"
        and event.payload.get("action") == "gpu_capture"
    ]
    errors = [
        event
        for event in events
        if event.kind == "error"
        and event.payload.get("scope") == "gpu"
        and event.payload.get("action") == "gpu_capture"
    ]
    assert len(failed) == 1
    assert len(errors) == 1
    assert failed[0].payload["scene"] == "../escape"


def test_service_pending_gpu_merge_failure_keeps_scene_for_retry(tmp_path, monkeypatch):
    from perfcattle.application import service as service_module

    source = write_capture_dir(tmp_path / "raw")
    fake = _FakeGpuController(source)
    service = _make_service(tmp_path, fake)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    service._state = service_module._STATE_RUNNING
    capture = service.gpu_capture_desktop_frame(
        str(exe), "", options={"app": "demo"}
    )
    pending_scene = capture.scene
    report_dir = Path(service.store.report_dir)
    pending_dir = report_dir / pending_scene
    dest_scene = "apm_retry_scene"
    dest_dir = report_dir / dest_scene
    dest_dir.mkdir()
    service._state = service_module._STATE_IDLE

    real_merge = service_module.merge_gpu_captures

    def failing_merge(src, dst):
        raise OSError("merge boom")

    monkeypatch.setattr(service_module, "merge_gpu_captures", failing_merge)
    service._merge_pending_gpu_scenes(dest_scene)
    assert service._pending_gpu_scenes == [pending_scene]
    assert pending_dir.is_dir()

    monkeypatch.setattr(service_module, "merge_gpu_captures", real_merge)
    service._merge_pending_gpu_scenes(dest_scene)
    assert service._pending_gpu_scenes == []
    assert not pending_dir.exists()
    merged = list_gpu_report_captures(dest_dir)
    assert len(merged) == 1
    assert merged[0]["name"] == capture.name


# --------------------------------------------------- optional real native e2e


def _native_artifacts_available():
    required = [
        NATIVE_BUILD / "gpu_capture.exe",
        NATIVE_BUILD / "gpu_replay.exe",
        NATIVE_BUILD / "d3d11_triangle.exe",
        NATIVE_BUILD / "perfcattle_gpu.dll",
        NATIVE_BUILD / "perfcattle_gpu_hook.dll",
    ]
    return os.name == "nt" and all(path.is_file() for path in required)


@pytest.mark.skipif(
    not _native_artifacts_available(),
    reason="native GPU engine artifacts are not built or not on Windows",
)
def test_real_native_desktop_frame_capture_e2e(tmp_path):
    triangle = NATIVE_BUILD / "d3d11_triangle.exe"
    service = _make_service(tmp_path)
    try:
        capture = service.gpu_capture_desktop_frame(
            str(triangle), "", frames=1, timeout=25.0
        )
        assert capture.complete is True
        assert capture.api == "d3d11"
        assert capture.summary["draw_count"] >= 1
        assert capture.summary["event_count"] >= 3
        kinds = {event.get("kind") for event in capture.events}
        assert {"clear", "draw", "present"}.issubset(kinds)
        assert capture.scene
        scene_dir = Path(service.store.report_dir) / capture.scene
        assert (scene_dir / "gpu" / MANIFEST_FILENAME).is_file()
        assert Path(capture.archive_dir, CAPTURE_BINARY_FILENAME).is_file()
        assert Path(capture.archive_dir, CAPTURE_SIDECAR_FILENAME).is_file()
        assert Path(capture.archive_dir, "replay.json").is_file()
        data = service.load_report(capture.scene)
        gpu_entries = [item for item in data.captures if item["kind"] == "gpu"]
        assert len(gpu_entries) == 1
        assert gpu_entries[0]["complete"] is True
    finally:
        service.gpu_shutdown()


# ------------------------------------------------- D3D12 API selection tests


@pytest.mark.parametrize(
    "requested,expected,flag",
    [
        ("d3d12", "d3d12", "--probe-d3d12"),
        ("D3D12", "d3d12", "--probe-d3d12"),
        ("d3d11", "d3d11", "--probe-d3d11"),
    ],
)
def test_probe_supports_d3d12_cli_flag(tmp_path, requested, expected, flag):
    marker = tmp_path / "probe_d3d12_args.txt"
    script = write_script(
        tmp_path,
        "probe_d3d12.py",
        "import json, sys; open({!r}, 'w', encoding='utf-8').write(' '.join(sys.argv[1:])); "
        "print(json.dumps({{'available': True}}))".format(str(marker)),
    )
    bridge = _probe_bridge(script)
    assert bridge.probe(requested) == {"available": True, "api": expected}
    assert flag in marker.read_text(encoding="utf-8")


def test_probe_rejects_unsupported_apis_explicitly(tmp_path):
    bridge = _probe_bridge([sys.executable, "-c", "pass"])
    for api in ("gles", "vulkan", "metal", "unknown", "   "):
        with pytest.raises(GpuBridgeError) as excinfo:
            bridge.probe(api)
        assert excinfo.value.code == PC_ERR_INVALID_ARGUMENT
        assert "unsupported" in str(excinfo.value)


def test_bridge_start_capture_passes_d3d12_api_option(tmp_path):
    library = _FakeLibrary()
    bridge = NativeGpuBridge(library=library, env={})
    session = bridge.start_capture(
        "game.exe", "", tmp_path / "out", {"api": " D3D12 "}
    )
    assert session == 42
    assert json.loads(library.calls[0][4]) == {"api": "d3d12"}


@pytest.mark.parametrize("bad_api", ["gles", "vulkan", "metal", "", "   ", 5])
def test_bridge_rejects_unsupported_or_invalid_api_before_native_call(
    tmp_path, bad_api
):
    library = _FakeLibrary()
    bridge = NativeGpuBridge(library=library, env={})
    with pytest.raises(GpuBridgeError) as excinfo:
        bridge.start_capture("game.exe", "", tmp_path / "out", {"api": bad_api})
    assert excinfo.value.code == PC_ERR_INVALID_ARGUMENT
    assert library.calls == []


def test_controller_start_passes_d3d12_api_and_normalizes(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(
        tmp_path
    )
    session = controller.start_desktop_capture(
        str(exe), "", {**options, "api": " D3D12 "}
    )
    try:
        assert session.options["api"] == "d3d12"
        start_call = bridge.calls[0]
        assert start_call[0] == "start"
        assert start_call[4]["api"] == "d3d12"
    finally:
        controller.shutdown()


@pytest.mark.parametrize("bad_api", ["gles", "vulkan", "metal", "opengl", "   "])
def test_controller_rejects_unsupported_api_explicitly(tmp_path, bad_api):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(
        tmp_path
    )
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.start_desktop_capture(
            str(exe), "", {**options, "api": bad_api}
        )
    assert "unsupported GPU API" in str(excinfo.value)
    assert excinfo.value.code == PC_ERR_INVALID_ARGUMENT
    assert not [call for call in bridge.calls if call[0] == "start"]
    assert any(kind == "error" for kind, _ in events)


def test_controller_capture_desktop_frame_rejects_unsupported_api(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(
        tmp_path
    )
    with pytest.raises(GpuBridgeError, match="unsupported GPU API"):
        controller.capture_desktop_frame(
            str(exe),
            "",
            frames=1,
            timeout=1.0,
            options={**options, "api": "vulkan"},
        )
    assert not [call for call in bridge.calls if call[0] == "start"]


def test_controller_rejects_non_string_api_option(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(
        tmp_path
    )
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.start_desktop_capture(
            str(exe), "", {**options, "api": 12}
        )
    assert excinfo.value.code == PC_ERR_INVALID_ARGUMENT
    assert not [call for call in bridge.calls if call[0] == "start"]


# -------------------------------------- binary capture validation regression


def test_controller_truncated_binary_and_stale_sidecar_are_incomplete(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    doc = make_document()
    write_capture_dir(
        out_dir, doc, binary_bytes=encode_capture_binary(doc, truncate=12)
    )
    session = controller.start_desktop_capture(str(exe), "", options)
    assert controller.wait_for_capture(session, timeout=0.05) is False
    capture = controller.stop(session)
    assert capture.complete is False
    assert "capture binary" in capture.error or "invalid" in capture.error
    assert _phases(events)[-1] == "failed"


def test_controller_missing_binary_is_not_complete(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    write_capture_dir(out_dir, make_document(), binary=False)
    session = controller.start_desktop_capture(str(exe), "", options)
    assert controller.wait_for_capture(session, timeout=0.05) is False
    capture = controller.stop(session)
    assert capture.complete is False
    assert "capture.pccap" in capture.error or "invalid" in capture.error


def test_controller_wait_ignores_stale_sidecar_without_matching_binary(tmp_path):
    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    doc = make_document()
    write_capture_dir(
        out_dir,
        doc,
        binary_bytes=encode_capture_binary(
            {**doc, "complete": False}, end_complete=False
        ),
    )
    session = controller.start_desktop_capture(str(exe), "", options)
    assert controller.wait_for_capture(session, timeout=0.05) is False
    controller.stop(session)


def test_store_listing_and_archive_reject_truncated_or_stale_captures(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    good = make_document()
    write_capture_dir(scene_dir / "gpu" / "good", good)
    write_capture_dir(
        scene_dir / "gpu" / "truncated",
        good,
        binary_bytes=encode_capture_binary(good, truncate=16),
    )
    write_capture_dir(scene_dir / "gpu" / "missing", good, binary=False)
    stale = {**good, "complete": False}
    write_capture_dir(
        scene_dir / "gpu" / "stale",
        stale,
        binary_bytes=encode_capture_binary(good),
    )
    # A hand-edited manifest must not upgrade invalid captures to complete.
    manifest = {
        "version": 1,
        "captures": [
            {"name": "truncated", "complete": True, "path": "gpu/truncated/capture.json"},
            {"name": "missing", "complete": True, "path": "gpu/missing/capture.json"},
            {"name": "stale", "complete": True, "path": "gpu/stale/capture.json"},
        ],
    }
    (scene_dir / "gpu" / MANIFEST_FILENAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    listed = {entry["name"]: entry for entry in list_gpu_report_captures(scene_dir)}
    assert listed["good"]["complete"] is True
    for name in ("truncated", "missing", "stale"):
        assert listed[name]["complete"] is False, name
        assert listed[name]["valid"] is False, name
        assert listed[name]["validation_errors"], name

    source = write_capture_dir(
        tmp_path / "raw_trunc",
        good,
        binary_bytes=encode_capture_binary(good, truncate=8),
    )
    capture = GpuCapture(
        capture_dir=str(source),
        json_path=str(source / "capture.json"),
        complete=True,
        api="d3d11",
        summary=summarize_capture(good),
        events=good["events"],
        resources=good["resources"],
        warnings=good["warnings"],
    )
    entry = archive_gpu_capture(scene_dir, capture, name="archived_trunc")
    assert entry["complete"] is False
    assert entry["valid"] is False
    assert entry["validation_errors"]
    manifest_after = load_manifest(scene_dir)
    saved = [item for item in manifest_after["captures"] if item["name"] == "archived_trunc"]
    assert saved and saved[0]["complete"] is False


def test_service_validation_failure_marks_capture_incomplete(tmp_path):
    source = write_capture_dir(tmp_path / "raw", make_document())
    doc = make_document()
    (source / CAPTURE_BINARY_FILENAME).write_bytes(
        encode_capture_binary(doc, truncate=12)
    )
    fake = _FakeGpuController(source)
    service = _make_service(tmp_path, fake)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    capture = service.gpu_capture_desktop_frame(str(exe), "", options={"app": "demo"})
    assert capture.complete is False
    assert "validation failed" in capture.error
    scene_dir = Path(service.store.report_dir) / capture.scene
    manifest = load_manifest(scene_dir)
    entry = manifest["captures"][0]
    assert entry["complete"] is False
    archived = load_capture_json(Path(capture.archive_dir) / CAPTURE_SIDECAR_FILENAME)
    assert archived["complete"] is False


def test_controller_temp_dir_removed_on_success_archive_failure_timeout_and_cancel(
    tmp_path, monkeypatch
):
    import perfcattle.gpu.controller as controller_module

    controller, bridge, events, exe, hook, out_dir, options = _controller_env(tmp_path)
    base = tmp_path / "created"
    base.mkdir()
    created = []

    def fake_mkdtemp(prefix=None):
        path = base / "{}_{}".format(prefix or "tmp", len(created))
        path.mkdir()
        created.append(path)
        return str(path)

    monkeypatch.setattr(
        controller_module,
        "tempfile",
        types.SimpleNamespace(mkdtemp=fake_mkdtemp),
    )
    temp_options = {"hook_dll": str(hook)}

    # Success: caller decides, controller cleanup removes it and reports flag.
    session = controller.start_desktop_capture(str(exe), "", temp_options)
    assert session.temporary is True
    temp_dir = Path(session.output_dir)
    write_capture_dir(temp_dir, make_document())
    capture = controller.stop(session)
    assert capture.temporary is True
    assert temp_dir.is_dir()
    assert controller.cleanup_capture_dir(capture) is True
    assert not temp_dir.exists()
    # Caller-provided output dirs are never removed.
    caller_capture = GpuCapture(capture_dir=str(out_dir), temporary=False)
    assert controller.cleanup_capture_dir(caller_capture) is False

    # Timeout removes the controller temp dir.
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=0.05, options=temp_options
        )
    assert excinfo.value.code == "timeout"
    assert created[-1].exists() is False

    # Cancel removes the controller temp dir.
    cancel = threading.Event()
    bridge.on_trigger = lambda _sid, _frames: cancel.set()
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe),
            "",
            frames=1,
            timeout=1.0,
            options=temp_options,
            cancel_event=cancel,
        )
    assert excinfo.value.code == "cancelled"
    assert created[-1].exists() is False

    # Failure removes the controller temp dir.
    bridge.on_trigger = None
    bridge.trigger_error = GpuBridgeError("trigger boom", code=5)
    with pytest.raises(GpuBridgeError):
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=1.0, options=temp_options
        )
    assert created[-1].exists() is False
    bridge.trigger_error = None

    # Explicit output dir is preserved on timeout/failure.
    out_dir.mkdir(parents=True, exist_ok=True)
    bridge.trigger_error = GpuBridgeError("trigger boom", code=5)
    with pytest.raises(GpuBridgeError):
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=1.0, options=options
        )
    assert out_dir.is_dir()


def test_controller_temp_dir_removed_when_stop_rereads_incomplete_capture(
    tmp_path, monkeypatch
):
    import perfcattle.gpu.controller as controller_module

    controller, bridge, events, exe, hook, out_dir, options = _controller_env(
        tmp_path
    )
    base = tmp_path / "created"
    base.mkdir()
    temp_dir = base / "perfcattle_gpu_incomplete"

    def fake_mkdtemp(prefix=None):
        temp_dir.mkdir()
        # Simulate a capture that earlier looked complete to wait_for_capture
        # but whose re-read in stop() is incomplete/invalid.
        write_capture_dir(temp_dir, make_document(complete=False))
        return str(temp_dir)

    monkeypatch.setattr(
        controller_module,
        "tempfile",
        types.SimpleNamespace(mkdtemp=fake_mkdtemp),
    )
    monkeypatch.setattr(controller, "wait_for_capture", lambda *a, **k: True)
    with pytest.raises(GpuBridgeError) as excinfo:
        controller.capture_desktop_frame(
            str(exe), "", frames=1, timeout=1.0, options={"hook_dll": str(hook)}
        )
    assert excinfo.value.code == "incomplete"
    assert not temp_dir.exists()
    assert controller.active_sessions == []


def test_store_rejects_replay_claiming_complete_when_sidecar_incomplete(tmp_path):
    scene_dir = tmp_path / "scene"
    scene_dir.mkdir()
    doc = make_document()
    write_capture_dir(
        scene_dir / "gpu" / "conflict",
        {**doc, "complete": False},
        replay=replay_section(doc),
    )
    # replay.json was written from a complete document while capture.json is
    # incomplete; listing must trust capture.json + binary, not replay.json.
    replay_path = scene_dir / "gpu" / "conflict" / "replay.json"
    replay_path.write_text(
        json.dumps({**doc, "replay": {"supported": False}}), encoding="utf-8"
    )
    listed = {entry["name"]: entry for entry in list_gpu_report_captures(scene_dir)}
    assert listed["conflict"]["complete"] is False
    assert listed["conflict"]["summary"]["complete"] is False
