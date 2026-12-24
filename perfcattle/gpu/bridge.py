# -*- encoding: utf-8 -*-
"""Bridge between Python and the native PerfCattle GPU engine.

The native engine is exposed through two mechanisms:

* subprocess CLIs (``gpu_capture.exe`` for D3D11 probing and standalone
  captures, ``gpu_replay.exe`` for JSON export), and
* the ``perfcattle_gpu.dll`` C ABI for session lifecycle calls.

All native lookups are lazy and every dependency can be injected so tests do
not require the native build. Subprocess commands are executed without a shell
and are always killed and reaped on timeout or cancellation.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence

from logzero import logger

from perfcattle.gpu.schema import (
    CaptureSchemaError,
    load_capture_json,
    require_valid_capture,
)

PC_OK = 0
PC_ERR_INVALID_ARGUMENT = 1
PC_ERR_NOT_FOUND = 2
PC_ERR_NOT_IMPLEMENTED = 3
PC_ERR_IO = 4
PC_ERR_UNAVAILABLE = 5
PC_ERR_INTERNAL = 6

RESULT_CODE_NAMES = {
    PC_OK: "PC_OK",
    PC_ERR_INVALID_ARGUMENT: "PC_ERR_INVALID_ARGUMENT",
    PC_ERR_NOT_FOUND: "PC_ERR_NOT_FOUND",
    PC_ERR_NOT_IMPLEMENTED: "PC_ERR_NOT_IMPLEMENTED",
    PC_ERR_IO: "PC_ERR_IO",
    PC_ERR_UNAVAILABLE: "PC_ERR_UNAVAILABLE",
    PC_ERR_INTERNAL: "PC_ERR_INTERNAL",
}

_ENV_BIN_DIR = "PERFCATTLE_GPU_BIN_DIR"
_ENV_LIB = "PERFCATTLE_GPU_LIB"
_ENV_HOOK = "PERFCATTLE_GPU_HOOK_DLL"


class GpuBridgeError(RuntimeError):
    """Raised when the native GPU engine cannot be located or used.

    ``code`` is the native ``PcGpuResult`` integer for DLL ABI failures, or a
    string such as ``"timeout"`` / ``"cancelled"`` for CLI failures. It may be
    ``None`` for discovery/schema errors.
    """

    def __init__(self, message: str, code: Any = None):
        super().__init__(str(message))
        self.code = code


@dataclass
class SubprocessResult:
    """Outcome of one CLI invocation."""

    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False


class SubprocessRunner(Protocol):
    """Protocol implemented by :class:`CLIRunner` and test fakes."""

    def run(
        self,
        command: Sequence[str],
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> SubprocessResult:  # pragma: no cover - typing only
        ...


class CLIRunner:
    """Run a command list with timeout and cooperative cancellation.

    The child process is started with ``shell=False`` and its output is always
    collected through ``communicate()`` so no zombie process is left behind.
    On timeout or cancellation the process is terminated and then killed if it
    does not exit promptly; the final ``communicate()`` always reaps it.
    """

    _POLL_INTERVAL = 0.05
    _TERMINATE_GRACE = 0.5

    @classmethod
    def _terminate(cls, process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=cls._TERMINATE_GRACE)
            return
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            return
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=cls._TERMINATE_GRACE)
            except (subprocess.TimeoutExpired, OSError):
                pass

    def run(
        self,
        command: Sequence[str],
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> SubprocessResult:
        args = [str(part) for part in command]
        if not args:
            raise GpuBridgeError("empty GPU CLI command")
        creationflags = 0
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            creationflags = subprocess.CREATE_NO_WINDOW
        try:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except OSError as exc:
            raise GpuBridgeError(
                "failed to launch GPU CLI '{}': {}".format(args[0], exc)
            ) from exc

        deadline = None
        if timeout is not None:
            try:
                timeout_value = float(timeout)
            except (TypeError, ValueError):
                timeout_value = None
            if timeout_value is not None:
                deadline = time.monotonic() + max(0.0, timeout_value)

        stdout = ""
        stderr = ""
        timed_out = False
        cancelled = False
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    self._terminate(process)
                    break
                wait = self._POLL_INTERVAL
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        self._terminate(process)
                        break
                    wait = min(wait, max(0.001, remaining))
                try:
                    stdout, stderr = process.communicate(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
            # Always reap and drain any remaining output.
            if process.poll() is None:
                self._terminate(process)
            try:
                final_out, final_err = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                final_out, final_err = process.communicate()
            if final_out:
                stdout = final_out
            if final_err:
                stderr = final_err
        finally:
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.communicate(timeout=5)
                except Exception:  # pragma: no cover - best effort cleanup
                    logger.debug("failed to reap GPU CLI process", exc_info=True)

        return SubprocessResult(
            returncode=process.returncode,
            stdout=stdout or "",
            stderr=stderr or "",
            timed_out=timed_out,
            cancelled=cancelled,
        )


class CtypesGpuLibrary:
    """Thin ctypes wrapper over the ``perfcattle_gpu.dll`` C ABI.

    Methods return raw result codes so :class:`NativeGpuBridge` can map them to
    :class:`GpuBridgeError` uniformly (including with injected fake libraries).
    """

    def __init__(self, path: Path | str):
        self.path = str(path)
        try:
            loader = ctypes.WinDLL if os.name == "nt" else ctypes.CDLL
            self._lib = loader(self.path)
        except OSError as exc:
            raise GpuBridgeError(
                "failed to load native GPU library '{}': {}".format(
                    self.path, exc
                )
            ) from exc
        try:
            self._configure()
        except GpuBridgeError:
            raise
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            raise GpuBridgeError(
                "native GPU library '{}' is incompatible or missing required "
                "exports: {}".format(self.path, detail)
            ) from exc

    def _configure(self) -> None:
        lib = self._lib
        lib.pc_gpu_engine_version.argtypes = []
        lib.pc_gpu_engine_version.restype = ctypes.c_uint32
        lib.pc_gpu_last_error.argtypes = []
        lib.pc_gpu_last_error.restype = ctypes.c_char_p
        lib.pc_gpu_probe_d3d11.argtypes = []
        lib.pc_gpu_probe_d3d11.restype = ctypes.c_int
        lib.pc_gpu_probe_d3d12.argtypes = []
        lib.pc_gpu_probe_d3d12.restype = ctypes.c_int
        lib.pc_gpu_start_capture.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        lib.pc_gpu_start_capture.restype = ctypes.c_int
        lib.pc_gpu_trigger_capture.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        lib.pc_gpu_trigger_capture.restype = ctypes.c_int
        lib.pc_gpu_stop_capture.argtypes = [ctypes.c_uint32]
        lib.pc_gpu_stop_capture.restype = ctypes.c_int
        lib.pc_gpu_replay_to_json.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.pc_gpu_replay_to_json.restype = ctypes.c_int
        lib.pc_gpu_shutdown.argtypes = []
        lib.pc_gpu_shutdown.restype = ctypes.c_int

    @staticmethod
    def _utf8(value: Any) -> bytes | None:
        if value is None:
            return None
        if isinstance(value, bytes):
            return value
        return str(value).encode("utf-8")

    def engine_version(self) -> int:
        return int(self._lib.pc_gpu_engine_version())

    def last_error(self) -> str:
        raw = self._lib.pc_gpu_last_error()
        if raw is None:
            return ""
        if isinstance(raw, bytes):
            return raw.decode("utf-8", "replace")
        return str(raw)

    def probe_d3d11(self) -> int:
        return int(self._lib.pc_gpu_probe_d3d11())

    def probe_d3d12(self) -> int:
        return int(self._lib.pc_gpu_probe_d3d12())

    def start_capture(
        self,
        target_exe: str,
        target_args: str | None,
        output_path: str,
        options_json: str | None,
    ) -> tuple[int, int]:
        session_id = ctypes.c_uint32(0)
        rc = int(
            self._lib.pc_gpu_start_capture(
                self._utf8(target_exe),
                self._utf8(target_args),
                self._utf8(output_path),
                self._utf8(options_json),
                ctypes.byref(session_id),
            )
        )
        return rc, int(session_id.value)

    def trigger_capture(self, session_id: int, frame_count: int) -> int:
        return int(
            self._lib.pc_gpu_trigger_capture(
                ctypes.c_uint32(int(session_id)), ctypes.c_uint32(int(frame_count))
            )
        )

    def stop_capture(self, session_id: int) -> int:
        return int(self._lib.pc_gpu_stop_capture(ctypes.c_uint32(int(session_id))))

    def replay_to_json(
        self, capture_path: str, json_path: str, options_json: str | None
    ) -> int:
        return int(
            self._lib.pc_gpu_replay_to_json(
                self._utf8(capture_path),
                self._utf8(json_path),
                self._utf8(options_json),
            )
        )

    def shutdown(self) -> int:
        return int(self._lib.pc_gpu_shutdown())


def _is_windows() -> bool:
    return os.name == "nt"


def _tool_names(base: str) -> tuple[str, ...]:
    if _is_windows():
        return ("{}.exe".format(base), base)
    return (base, "{}.exe".format(base))


def _library_names() -> tuple[str, ...]:
    if _is_windows():
        return ("perfcattle_gpu.dll",)
    if sys.platform == "darwin":
        return ("libperfcattle_gpu.dylib", "perfcattle_gpu.dylib")
    return ("libperfcattle_gpu.so", "perfcattle_gpu.so")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _frozen_bin_dirs() -> list[Path]:
    """Directories that hold the native engine in a PyInstaller bundle.

    The portable build keeps the native binaries under
    ``_internal/native/gpu_engine`` (PyInstaller 6 ``sys._MEIPASS``). Older
    layouts and manual copies next to the executable are also searched.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    frozen = getattr(sys, "frozen", False)
    if not frozen and not meipass:
        return []
    dirs: list[Path] = []
    if meipass:
        dirs.append(Path(meipass) / "native" / "gpu_engine")
    exe_dir = Path(sys.executable).resolve().parent
    dirs.append(exe_dir / "_internal" / "native" / "gpu_engine")
    dirs.append(exe_dir / "native" / "gpu_engine")
    return dirs


def _dedupe_paths(paths: Sequence[Path]) -> list[Path]:
    result: list[Path] = []
    seen = set()
    for path in paths:
        try:
            key = os.path.normcase(os.path.abspath(str(path)))
        except OSError:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


class NativeGpuBridge:
    """Locate, invoke and manage the native PerfCattle GPU engine.

    Parameters
    ----------
    bin_dir:
        Directory containing ``gpu_capture`` / ``gpu_replay`` and the hook DLL.
        When given it is authoritative (no fallback search).
    capture_command / replay_command:
        Explicit command prefixes (for example ``[sys.executable, script]``),
        primarily for tests.
    lib_path:
        Explicit ``perfcattle_gpu`` DLL path. When given it is authoritative.
    hook_dll:
        Explicit injected hook DLL path.
    runner:
        Object with ``run(command, timeout=..., cancel_event=...)`` or a
        callable; defaults to :class:`CLIRunner`.
    library / library_factory:
        Injected ABI library object or factory ``factory(path)`` for tests.
    env:
        Environment mapping used for ``PERFCATTLE_GPU_*`` lookups (defaults to
        ``os.environ``).
    """

    def __init__(
        self,
        *,
        bin_dir: str | os.PathLike | None = None,
        capture_exe: str | os.PathLike | None = None,
        replay_exe: str | os.PathLike | None = None,
        capture_command: Sequence[str] | None = None,
        replay_command: Sequence[str] | None = None,
        lib_path: str | os.PathLike | None = None,
        hook_dll: str | os.PathLike | None = None,
        runner: Any = None,
        library: Any = None,
        library_factory: Any = None,
        env: dict[str, str] | None = None,
        default_timeout: float = 30.0,
        probe_timeout: float = 15.0,
        replay_timeout: float = 30.0,
        timeout: float | None = None,
    ):
        if timeout is not None:
            default_timeout = float(timeout)
            probe_timeout = float(timeout)
            replay_timeout = float(timeout)
        self._bin_dir = Path(bin_dir) if bin_dir is not None else None
        self._capture_exe = Path(capture_exe) if capture_exe is not None else None
        self._replay_exe = Path(replay_exe) if replay_exe is not None else None
        self._capture_command = (
            [str(part) for part in capture_command]
            if capture_command is not None
            else None
        )
        self._replay_command = (
            [str(part) for part in replay_command]
            if replay_command is not None
            else None
        )
        self._lib_path_override = (
            Path(lib_path) if lib_path is not None else None
        )
        self._hook_override = Path(hook_dll) if hook_dll is not None else None
        self._runner = runner if runner is not None else CLIRunner()
        self._library = library
        self._library_factory = library_factory
        self._env = dict(os.environ if env is None else env)
        self._default_timeout = float(default_timeout)
        self._probe_timeout = float(probe_timeout)
        self._replay_timeout = float(replay_timeout)
        self._lock = threading.RLock()
        self._shutdown_done = False
        self._active_session_ids: set[int] = set()
        self._last_session_id = 0

    # ------------------------------------------------------- path discovery

    def _bin_dirs(self) -> list[Path]:
        if self._bin_dir is not None:
            return [self._bin_dir]
        candidates: list[Path] = []
        env_dir = self._env.get(_ENV_BIN_DIR)
        if env_dir:
            candidates.append(Path(env_dir))
        candidates.extend(_frozen_bin_dirs())
        candidates.append(_repo_root() / "native" / "build")
        candidates.append(Path(__file__).resolve().parent)
        candidates.append(Path(sys.executable).resolve().parent)
        candidates.append(Path.cwd() / "native" / "build")
        return _dedupe_paths(candidates)

    def _resolve_tool(
        self,
        base: str,
        explicit: Path | None,
        explicit_command: Sequence[str] | None,
        label: str,
    ) -> list[str]:
        if explicit_command is not None:
            if not explicit_command:
                raise GpuBridgeError("{} command is empty".format(label))
            return list(explicit_command)
        if explicit is not None:
            if not explicit.is_file():
                raise GpuBridgeError(
                    "{} not found: {}".format(label, explicit)
                )
            return [str(explicit)]
        dirs = self._bin_dirs()
        for directory in dirs:
            for name in _tool_names(base):
                candidate = directory / name
                if candidate.is_file():
                    return [str(candidate)]
        raise GpuBridgeError(
            "native GPU {} not found; searched: {}; build the native engine "
            "(cmake --build native/build) or set {} / pass bin_dir".format(
                label,
                ", ".join(str(path) for path in dirs),
                _ENV_BIN_DIR,
            )
        )

    def capture_command(self) -> list[str]:
        return self._resolve_tool(
            "gpu_capture",
            self._capture_exe,
            self._capture_command,
            "capture CLI (gpu_capture)",
        )

    def replay_command(self) -> list[str]:
        return self._resolve_tool(
            "gpu_replay",
            self._replay_exe,
            self._replay_command,
            "replay CLI (gpu_replay)",
        )

    def find_hook_dll(self) -> Path | None:
        if self._hook_override is not None:
            return self._hook_override if self._hook_override.is_file() else None
        env_hook = self._env.get(_ENV_HOOK)
        if env_hook:
            candidate = Path(env_hook)
            return candidate if candidate.is_file() else None
        dirs: list[Path] = list(self._bin_dirs())
        if self._capture_exe is not None:
            dirs.append(self._capture_exe.parent)
        if self._capture_command:
            try:
                dirs.append(Path(self._capture_command[0]).resolve().parent)
            except OSError:
                pass
        for directory in _dedupe_paths(dirs):
            for name in ("perfcattle_gpu_hook.dll", "libperfcattle_gpu_hook.so"):
                candidate = directory / name
                if candidate.is_file():
                    return candidate
        return None

    def hook_dll_path(self) -> Path:
        found = self.find_hook_dll()
        if found is None:
            searched = ", ".join(str(path) for path in self._bin_dirs())
            raise GpuBridgeError(
                "native GPU hook DLL (perfcattle_gpu_hook.dll) not found; "
                "searched: {}; pass options['hook_dll'] or set {} / bin_dir".format(
                    searched, _ENV_HOOK
                )
            )
        return found

    def _resolve_library_path(self) -> Path:
        if self._lib_path_override is not None:
            if not self._lib_path_override.is_file():
                raise GpuBridgeError(
                    "native GPU library not found: {}".format(
                        self._lib_path_override
                    )
                )
            return self._lib_path_override
        env_lib = self._env.get(_ENV_LIB)
        if env_lib:
            candidate = Path(env_lib)
            if not candidate.is_file():
                raise GpuBridgeError(
                    "native GPU library not found: {}".format(candidate)
                )
            return candidate
        dirs = self._bin_dirs()
        for directory in dirs:
            for name in _library_names():
                candidate = directory / name
                if candidate.is_file():
                    return candidate
        raise GpuBridgeError(
            "native GPU library ({}) not found; searched: {}; build the native "
            "engine or set {} / lib_path".format(
                ", ".join(_library_names()),
                ", ".join(str(path) for path in dirs),
                _ENV_LIB,
            )
        )

    # ------------------------------------------------------------- ABI calls

    def _get_library(self):
        with self._lock:
            if self._library is not None:
                return self._library
            path = self._resolve_library_path()
            if self._library_factory is not None:
                try:
                    self._library = self._library_factory(path)
                except GpuBridgeError:
                    raise
                except Exception as exc:
                    raise GpuBridgeError(
                        "failed to load native GPU library '{}': {}".format(
                            path, exc
                        )
                    ) from exc
            else:
                self._library = CtypesGpuLibrary(path)
            return self._library

    @staticmethod
    def _build_options_json(options: dict | None) -> str:
        if options is None:
            return "{}"
        if not isinstance(options, dict):
            raise GpuBridgeError(
                "GPU options must be a dict, got {}".format(
                    type(options).__name__
                ),
                code=PC_ERR_INVALID_ARGUMENT,
            )
        payload: dict[str, Any] = {}
        if "handshake_timeout_ms" in options:
            value = options["handshake_timeout_ms"]
            if isinstance(value, bool) or not isinstance(value, int):
                raise GpuBridgeError(
                    "invalid GPU option handshake_timeout_ms: must be an "
                    "integer",
                    code=PC_ERR_INVALID_ARGUMENT,
                )
            if value < 0 or value > 0xFFFFFFFF:
                raise GpuBridgeError(
                    "invalid GPU option handshake_timeout_ms: must be in range "
                    "0..4294967295",
                    code=PC_ERR_INVALID_ARGUMENT,
                )
            payload["handshake_timeout_ms"] = value
        if "api" in options and options["api"] is not None:
            value = options["api"]
            if not isinstance(value, str):
                raise GpuBridgeError(
                    "invalid GPU option api: must be a string",
                    code=PC_ERR_INVALID_ARGUMENT,
                )
            normalized_api = value.strip().lower()
            if normalized_api not in ("d3d11", "d3d12"):
                raise GpuBridgeError(
                    "unsupported GPU API for desktop capture: {!r} "
                    "(supported: 'd3d11', 'd3d12')".format(value),
                    code=PC_ERR_INVALID_ARGUMENT,
                )
            payload["api"] = normalized_api
        if "hook_dll" in options and options["hook_dll"] is not None:
            value = options["hook_dll"]
            if isinstance(value, os.PathLike):
                value = os.fspath(value)
            if not isinstance(value, str):
                raise GpuBridgeError(
                    "invalid GPU option hook_dll: must be a string",
                    code=PC_ERR_INVALID_ARGUMENT,
                )
            payload["hook_dll"] = value
        try:
            return json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise GpuBridgeError(
                "failed to encode GPU options: {}".format(exc),
                code=PC_ERR_INVALID_ARGUMENT,
            ) from exc

    @staticmethod
    def _last_error(library) -> str:
        getter = getattr(library, "last_error", None)
        if not callable(getter):
            return ""
        try:
            value = getter()
        except Exception:
            return ""
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return str(value)

    def _raise_native_error(self, operation: str, library, code: int) -> None:
        detail = self._last_error(library)
        name = RESULT_CODE_NAMES.get(code, "UNKNOWN")
        message = "{} failed: {} (code {}: {})".format(
            operation, detail or "unknown error", code, name
        )
        raise GpuBridgeError(message, code=code)

    def engine_version(self) -> int:
        library = self._get_library()
        return int(library.engine_version())

    def start_capture(
        self,
        exe: str,
        args: str | None,
        output_dir: str | os.PathLike,
        options: dict | None = None,
    ) -> int:
        if not exe or not str(exe).strip():
            raise GpuBridgeError(
                "target executable is required", code=PC_ERR_INVALID_ARGUMENT
            )
        if output_dir is None or not str(output_dir).strip():
            raise GpuBridgeError(
                "output directory is required", code=PC_ERR_INVALID_ARGUMENT
            )
        options_json = self._build_options_json(options)
        library = self._get_library()
        with self._lock:
            self._shutdown_done = False
            try:
                result = library.start_capture(
                    str(exe),
                    "" if args is None else str(args),
                    str(output_dir),
                    options_json,
                )
            except GpuBridgeError:
                raise
            except Exception as exc:
                raise GpuBridgeError(
                    "GPU start_capture call failed: {}".format(exc),
                    code=PC_ERR_INTERNAL,
                ) from exc
        if isinstance(result, tuple) and len(result) >= 2:
            code, session_id = result[0], result[1]
        else:
            raise GpuBridgeError(
                "invalid start_capture result from native library",
                code=PC_ERR_INTERNAL,
            )
        if int(code) != PC_OK:
            self._raise_native_error("GPU start_capture", library, int(code))
        session = int(session_id)
        if session <= 0:
            raise GpuBridgeError(
                "GPU start_capture returned an invalid session id",
                code=PC_ERR_INTERNAL,
            )
        with self._lock:
            if (
                session in self._active_session_ids
                or session <= self._last_session_id
            ):
                # A duplicate/non-monotonic id would make the newly started
                # native session untrackable (and could overwrite an active
                # session entry natively). Release the just-started session
                # and reject the start instead of leaking it.
                try:
                    library.stop_capture(session)
                except Exception:
                    logger.warning(
                        "failed to release duplicate GPU session %s",
                        session,
                        exc_info=True,
                    )
                raise GpuBridgeError(
                    "duplicate or non-monotonic GPU session id: {}".format(
                        session
                    ),
                    code=PC_ERR_INTERNAL,
                )
            self._last_session_id = session
            self._active_session_ids.add(session)
        return session

    def trigger_capture(self, session_id: int, frames: int = 1) -> None:
        if isinstance(frames, bool) or not isinstance(frames, int) or frames <= 0:
            raise GpuBridgeError(
                "frame_count must be greater than zero",
                code=PC_ERR_INVALID_ARGUMENT,
            )
        try:
            session = int(session_id)
        except (TypeError, ValueError):
            raise GpuBridgeError(
                "invalid session id", code=PC_ERR_INVALID_ARGUMENT
            ) from None
        if session <= 0:
            raise GpuBridgeError(
                "invalid session id", code=PC_ERR_INVALID_ARGUMENT
            )
        library = self._get_library()
        with self._lock:
            try:
                code = library.trigger_capture(session, int(frames))
            except GpuBridgeError:
                raise
            except Exception as exc:
                raise GpuBridgeError(
                    "GPU trigger_capture call failed: {}".format(exc),
                    code=PC_ERR_INTERNAL,
                ) from exc
        if int(code) != PC_OK:
            self._raise_native_error("GPU trigger_capture", library, int(code))

    def stop_capture(self, session_id: int) -> None:
        try:
            session = int(session_id)
        except (TypeError, ValueError):
            raise GpuBridgeError(
                "invalid session id", code=PC_ERR_INVALID_ARGUMENT
            ) from None
        if session <= 0:
            raise GpuBridgeError(
                "invalid session id", code=PC_ERR_INVALID_ARGUMENT
            )
        library = self._get_library()
        with self._lock:
            try:
                code = library.stop_capture(session)
            except GpuBridgeError:
                raise
            except Exception as exc:
                raise GpuBridgeError(
                    "GPU stop_capture call failed: {}".format(exc),
                    code=PC_ERR_INTERNAL,
                ) from exc
        if int(code) != PC_OK:
            self._raise_native_error("GPU stop_capture", library, int(code))
        with self._lock:
            self._active_session_ids.discard(session)

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown_done:
                return None
            library = self._library
            if library is None:
                self._shutdown_done = True
                return None
            self._shutdown_done = True
            try:
                code = library.shutdown()
            except GpuBridgeError:
                raise
            except Exception as exc:
                raise GpuBridgeError(
                    "GPU shutdown call failed: {}".format(exc),
                    code=PC_ERR_INTERNAL,
                ) from exc
        if int(code) not in (PC_OK, 0):
            self._raise_native_error("GPU shutdown", library, int(code))
        with self._lock:
            self._active_session_ids.clear()
        return None

    # ----------------------------------------------------------- CLI calls

    def _run_command(
        self,
        command: Sequence[str],
        *,
        timeout: float | None,
        cancel_event: threading.Event | None,
    ) -> SubprocessResult:
        runner = self._runner
        try:
            if hasattr(runner, "run"):
                result = runner.run(
                    list(command), timeout=timeout, cancel_event=cancel_event
                )
            elif callable(runner):
                result = runner(
                    list(command), timeout=timeout, cancel_event=cancel_event
                )
            else:
                raise GpuBridgeError("invalid GPU CLI runner")
        except GpuBridgeError:
            raise
        except Exception as exc:
            raise GpuBridgeError(
                "failed to run GPU CLI '{}': {}".format(command[0], exc)
            ) from exc
        if not isinstance(result, SubprocessResult):
            if isinstance(result, dict):
                result = SubprocessResult(**result)
            elif isinstance(result, tuple) and len(result) >= 2:
                result = SubprocessResult(
                    returncode=result[0], stdout=result[1],
                    stderr=result[2] if len(result) > 2 else "",
                )
            else:
                raise GpuBridgeError(
                    "GPU CLI runner returned an unsupported result: {!r}".format(
                        result
                    )
                )
        return result

    @staticmethod
    def _check_cli_result(
        result: SubprocessResult,
        *,
        operation: str,
        timeout: float,
    ) -> None:
        detail = (result.stderr or "").strip() or (result.stdout or "").strip()
        if result.cancelled:
            raise GpuBridgeError(
                "{} cancelled{}".format(
                    operation, ": " + detail if detail else ""
                ),
                code="cancelled",
            )
        if result.timed_out:
            raise GpuBridgeError(
                "{} timed out after {:.3g}s{}".format(
                    operation, timeout, ": " + detail if detail else ""
                ),
                code="timeout",
            )
        if result.returncode not in (0, None):
            raise GpuBridgeError(
                "{} failed (exit {}){}".format(
                    operation,
                    result.returncode,
                    ": " + detail if detail else "",
                ),
                code=result.returncode,
            )

    def probe(
        self,
        api: str = "d3d11",
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        normalized = str(api or "").strip().lower()
        if normalized not in ("d3d11", "d3d12"):
            raise GpuBridgeError(
                "unsupported GPU API for probe: {!r} (supported: 'd3d11', "
                "'d3d12')".format(api),
                code=PC_ERR_INVALID_ARGUMENT,
            )
        probe_flag = "--probe-d3d12" if normalized == "d3d12" else "--probe-d3d11"
        label = "D3D12" if normalized == "d3d12" else "D3D11"
        command = [*self.capture_command(), probe_flag]
        result = self._run_command(
            command,
            timeout=self._probe_timeout,
            cancel_event=cancel_event,
        )
        self._check_cli_result(
            result,
            operation="GPU {} probe".format(label),
            timeout=self._probe_timeout,
        )
        text = (result.stdout or "").strip()
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise GpuBridgeError(
                "GPU probe returned invalid JSON: {}; output: {!r}".format(
                    exc, text[:200]
                )
            ) from exc
        if not isinstance(data, dict):
            raise GpuBridgeError(
                "GPU probe output must be a JSON object, got {}".format(
                    type(data).__name__
                )
            )
        if not isinstance(data.get("available"), bool):
            raise GpuBridgeError(
                "GPU probe output is missing boolean 'available': {!r}".format(
                    data
                )
            )
        payload = dict(data)
        payload["api"] = normalized
        return payload

    def replay_to_json(
        self,
        capture_dir: str | os.PathLike,
        output_json: str | os.PathLike | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        if capture_dir is None or not str(capture_dir).strip():
            raise GpuBridgeError(
                "capture path is required", code=PC_ERR_INVALID_ARGUMENT
            )
        capture_text = os.fspath(capture_dir)
        cleanup_temp = False
        if output_json is None:
            fd, temp_name = tempfile.mkstemp(
                prefix="perfcattle_gpu_replay_", suffix=".json"
            )
            try:
                os.close(fd)
            except OSError:
                pass
            out_path = temp_name
            cleanup_temp = True
        else:
            out_path = os.fspath(output_json)
            if not str(out_path).strip():
                raise GpuBridgeError(
                    "output JSON path is required",
                    code=PC_ERR_INVALID_ARGUMENT,
                )
        command = [
            *self.replay_command(),
            "--input",
            str(capture_text),
            "--json",
            str(out_path),
        ]
        try:
            result = self._run_command(
                command,
                timeout=self._replay_timeout,
                cancel_event=cancel_event,
            )
            self._check_cli_result(
                result, operation="GPU replay", timeout=self._replay_timeout
            )
            if not os.path.isfile(out_path):
                raise GpuBridgeError(
                    "GPU replay did not produce output JSON: {}".format(out_path)
                )
            try:
                document = load_capture_json(out_path)
            except CaptureSchemaError as exc:
                raise GpuBridgeError(
                    "GPU replay produced invalid JSON: {}".format(exc)
                ) from exc
            try:
                require_valid_capture(document)
            except CaptureSchemaError as exc:
                raise GpuBridgeError(
                    "GPU replay JSON failed schema validation: {}".format(exc)
                ) from exc
            replay = document.get("replay")
            if not isinstance(replay, dict):
                raise GpuBridgeError(
                    "GPU replay JSON is missing the 'replay' object"
                )
            return document
        finally:
            if cleanup_temp:
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                except OSError:
                    logger.debug("failed to remove temp replay JSON", exc_info=True)
