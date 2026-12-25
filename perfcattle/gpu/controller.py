# -*- encoding: utf-8 -*-
"""High-level GPU capture controller over :mod:`perfcattle.gpu.bridge`.

The controller owns session state, progress/error events, polling for capture
completion, cleanup on every failure path, and loading capture JSON into
:class:`GpuCapture` snapshots. It is thread-safe and independent from the
desktop UI so the same flows can be driven by tests or the application facade.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from logzero import logger

from perfcattle.gpu.bridge import (
    GpuBridgeError,
    NativeGpuBridge,
    PC_ERR_INVALID_ARGUMENT,
)
from perfcattle.gpu.schema import (
    CAPTURE_SIDECAR_FILENAME,
    CaptureSchemaError,
    capture_thumbnail_info,
    load_capture_json,
    summarize_capture,
    validate_capture,
    validate_capture_files,
)
from perfcattle.gpu.store import resolve_thumbnail_path

GPU_ACTION_CAPTURE = "gpu_capture"
GPU_ACTION_PROBE = "gpu_probe"
GPU_ACTION_REPLAY = "gpu_replay"


@dataclass
class GpuSession:
    """State of one active native GPU capture session."""

    session_id: int
    exe: str
    args: str = ""
    output_dir: str = ""
    frames: int = 1
    started_at: float = field(default_factory=time.time)
    active: bool = True
    triggered: bool = False
    options: dict = field(default_factory=dict)
    error: str = ""
    temporary: bool = False

    @property
    def id(self) -> int:
        """Alias for :attr:`session_id` (matches the brief's ``id`` field)."""
        return self.session_id

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class GpuCapture:
    """Loaded result of one GPU capture (and optional replay export)."""

    capture_dir: str = ""
    json_path: str = ""
    complete: bool = False
    api: str = ""
    summary: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    resources: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    replay: dict | None = None
    session_id: int = 0
    exe: str = ""
    args: str = ""
    started_at: float = 0.0
    completed_at: float = 0.0
    error: str = ""
    scene: str = ""
    name: str = ""
    archive_dir: str = ""
    replay_path: str = ""
    temporary: bool = False
    verification: str = ""
    replay_error: str = ""
    thumbnail: dict | None = None
    thumbnail_path: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _mark_error_emitted(exc: BaseException) -> None:
    try:
        setattr(exc, "_perfcattle_gpu_event_emitted", True)
    except Exception:  # pragma: no cover - rare immutable exception
        pass


def _error_emitted(exc: BaseException) -> bool:
    return bool(getattr(exc, "_perfcattle_gpu_event_emitted", False))


class GpuCaptureController:
    """Manage GPU capture sessions and emit progress/error events.

    Event payloads
    --------------
    ``capture_progress``::

        {"scope": "gpu", "phase": "started" | "triggered" | "completed" |
         "failed", "action": "gpu_capture", "timestamp": float,
         "session_id": int, "exe": str, "args": str, "output_dir": str,
         "frames": int, ...}

    ``completed`` adds ``success``, ``capture`` (a :class:`GpuCapture`) and
    summary fields; ``failed`` adds ``error``.

    ``error``::

        {"scope": "gpu", "action": "gpu_capture" | "gpu_probe" | "gpu_replay",
         "message": str, "error": str, "exception": str, "timestamp": float,
         ...}

    ``event_callback`` may be ``callback(kind, payload)`` or an
    ``EventBus``-like object exposing ``publish(kind, payload)``.
    """

    DEFAULT_POLL_INTERVAL = 0.05
    MAX_COMPLETED_SESSIONS = 64

    def __init__(
        self,
        bridge=None,
        event_callback=None,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
    ):
        self._bridge = bridge if bridge is not None else NativeGpuBridge()
        self._event_callback = event_callback
        self._poll_interval = max(0.005, float(poll_interval))
        self._lock = threading.RLock()
        self._active: dict[int, GpuSession] = {}
        self._completed: dict[int, GpuCapture] = {}
        self._stop_locks: dict[int, threading.RLock] = {}
        self._shutdown_done = False

    # ------------------------------------------------------------ events

    @property
    def bridge(self):
        return self._bridge

    def set_event_callback(self, callback) -> None:
        with self._lock:
            self._event_callback = callback

    def _emit(self, kind: str, payload: dict) -> None:
        callback = self._event_callback
        if callback is None:
            return
        try:
            publisher = getattr(callback, "publish", None)
            if callable(publisher):
                publisher(kind, payload)
            elif callable(callback):
                callback(kind, payload)
        except Exception:
            logger.exception("GPU controller event callback failed")

    def _emit_progress(self, phase: str, action: str, **fields) -> None:
        payload = {
            **fields,
            "scope": "gpu",
            "phase": phase,
            "action": action,
            "timestamp": time.time(),
        }
        self._emit("capture_progress", payload)

    def _emit_error(self, action: str, exc: BaseException, **fields) -> None:
        message = str(exc)
        payload = {
            **fields,
            "scope": "gpu",
            "action": action,
            "message": message,
            "error": message,
            "exception": type(exc).__name__,
            "timestamp": time.time(),
        }
        self._emit("error", payload)

    def _surface_error(
        self,
        action: str,
        exc: BaseException,
        *,
        emit_progress: bool = True,
        progress_phase: str = "failed",
        fields: dict | None = None,
    ) -> None:
        if _error_emitted(exc):
            return
        payload_fields = dict(fields or {})
        if emit_progress:
            self._emit_progress(
                progress_phase,
                action,
                error=str(exc),
                **payload_fields,
            )
        self._emit_error(action, exc, **payload_fields)
        _mark_error_emitted(exc)

    # ---------------------------------------------------------- properties

    @property
    def active_sessions(self) -> list[GpuSession]:
        with self._lock:
            return list(self._active.values())

    @property
    def is_shutdown(self) -> bool:
        return self._shutdown_done

    # -------------------------------------------------------------- probe

    def probe(self, api: str = "d3d11") -> dict:
        try:
            return self._bridge.probe(api)
        except Exception as exc:
            self._surface_error(
                GPU_ACTION_PROBE, exc, emit_progress=False
            )
            raise

    # ------------------------------------------------------------ session

    @staticmethod
    def _validate_api(options: dict) -> str | None:
        if "api" not in options or options["api"] is None:
            return None
        value = options["api"]
        if not isinstance(value, str):
            raise GpuBridgeError(
                "invalid GPU option api: must be a string",
                code=PC_ERR_INVALID_ARGUMENT,
            )
        normalized = value.strip().lower()
        if normalized not in ("d3d11", "d3d12"):
            raise GpuBridgeError(
                "unsupported GPU API for Windows desktop capture: {!r} "
                "(supported: 'd3d11', 'd3d12')".format(value),
                code=PC_ERR_INVALID_ARGUMENT,
            )
        return normalized

    @staticmethod
    def _validate_frames(value) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("frames must be a positive integer")
        if value <= 0:
            raise ValueError("frames must be a positive integer")
        return value

    def _resolve_hook_dll(self, options: dict) -> str:
        explicit = options.get("hook_dll")
        if explicit is not None and str(explicit).strip():
            path = os.fspath(explicit) if isinstance(explicit, os.PathLike) else str(explicit)
            if not os.path.isfile(path):
                raise ValueError("GPU hook DLL not found: {}".format(path))
            return path
        finder = getattr(self._bridge, "find_hook_dll", None)
        getter = getattr(self._bridge, "hook_dll_path", None)
        if not callable(finder) and not callable(getter):
            # Injected bridge without artifact discovery: let the bridge manage
            # hook resolution itself (useful for minimal test doubles).
            return ""
        found = None
        if callable(finder):
            try:
                found = finder()
            except Exception as exc:
                raise ValueError("GPU hook DLL lookup failed: {}".format(exc)) from exc
        if not found and callable(getter):
            try:
                found = getter()
            except GpuBridgeError:
                found = None
        if not found:
            raise ValueError("GPU hook DLL not found (default next to native binaries)")
        path = str(found)
        if not os.path.isfile(path):
            raise ValueError("GPU hook DLL not found: {}".format(path))
        return path

    def start_desktop_capture(
        self,
        exe: str,
        args: str = "",
        options: dict | None = None,
    ) -> GpuSession:
        action = GPU_ACTION_CAPTURE
        opts = dict(options or {})
        exe_text = "" if exe is None else str(exe)
        args_text = "" if args is None else str(args)
        temp_dir = None
        try:
            if not exe_text.strip():
                raise ValueError("GPU target executable is required")
            if not os.path.isfile(exe_text):
                raise ValueError(
                    "GPU target executable not found: {}".format(exe_text)
                )
            frames = self._validate_frames(opts.get("frames", 1))
            api = self._validate_api(opts)
            if api is not None:
                opts["api"] = api
            output_dir = opts.get("output_dir") or opts.get("output_path")
            if output_dir is not None and str(output_dir).strip():
                output_dir = os.path.abspath(
                    os.path.expanduser(os.fspath(output_dir))
                    if isinstance(output_dir, os.PathLike)
                    else str(output_dir)
                )
                if os.path.exists(output_dir) and not os.path.isdir(output_dir):
                    raise ValueError(
                        "GPU output directory is not a directory: {}".format(
                            output_dir
                        )
                    )
                os.makedirs(output_dir, exist_ok=True)
            else:
                output_dir = tempfile.mkdtemp(prefix="perfcattle_gpu_")
                temp_dir = output_dir
            hook_path = self._resolve_hook_dll(opts)
            bridge_options = dict(opts)
            if hook_path:
                bridge_options["hook_dll"] = hook_path
            session_id = self._bridge.start_capture(
                exe_text, args_text, output_dir, bridge_options
            )
            try:
                session_id = int(session_id)
            except (TypeError, ValueError):
                raise GpuBridgeError(
                    "invalid GPU session id: {!r}".format(session_id)
                ) from None
            if session_id <= 0:
                raise GpuBridgeError(
                    "invalid GPU session id: {}".format(session_id)
                )
            with self._lock:
                existing = self._active.get(session_id)
            if existing is not None and existing.active:
                raise GpuBridgeError(
                    "GPU capture session id collision: {}".format(session_id)
                )
            session = GpuSession(
                session_id=session_id,
                exe=exe_text,
                args=args_text,
                output_dir=output_dir,
                frames=frames,
                started_at=time.time(),
                active=True,
                options=dict(opts),
                temporary=bool(temp_dir),
            )
        except Exception as exc:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            self._surface_error(
                action,
                exc,
                fields={
                    "exe": exe_text,
                    "args": args_text,
                    "output_dir": str(opts.get("output_dir") or opts.get("output_path") or ""),
                },
            )
            raise
        with self._lock:
            self._active[session.session_id] = session
            self._completed.pop(session.session_id, None)
            self._shutdown_done = False
        self._emit_progress(
            "started",
            action,
            session_id=session.session_id,
            exe=session.exe,
            args=session.args,
            output_dir=session.output_dir,
            frames=session.frames,
            started_at=session.started_at,
            session=session,
        )
        return session

    def _require_active_session(self, session) -> GpuSession:
        if not isinstance(session, GpuSession) or not session.active:
            raise ValueError("GPU capture session is not active")
        with self._lock:
            if self._active.get(session.session_id) is not session:
                raise ValueError("GPU capture session is not active")
        return session

    def trigger(self, session: GpuSession, frames: int = 1) -> None:
        action = GPU_ACTION_CAPTURE
        try:
            self._require_active_session(session)
            frames_value = self._validate_frames(frames)
        except Exception as exc:
            self._surface_error(
                action,
                exc,
                fields={
                    "session_id": getattr(session, "session_id", 0),
                    "output_dir": getattr(session, "output_dir", ""),
                    "frames": frames,
                },
            )
            raise
        try:
            self._bridge.trigger_capture(session.session_id, frames_value)
        except Exception as exc:
            self._surface_error(
                action,
                exc,
                fields={
                    "session_id": session.session_id,
                    "exe": session.exe,
                    "args": session.args,
                    "output_dir": session.output_dir,
                    "frames": frames_value,
                },
            )
            raise
        session.triggered = True
        session.frames = frames_value
        self._emit_progress(
            "triggered",
            action,
            session_id=session.session_id,
            exe=session.exe,
            args=session.args,
            output_dir=session.output_dir,
            frames=frames_value,
            session=session,
        )

    # -------------------------------------------------------------- stop

    def _load_capture(self, session: GpuSession) -> GpuCapture:
        json_path = Path(session.output_dir) / CAPTURE_SIDECAR_FILENAME
        base = dict(
            capture_dir=session.output_dir,
            json_path=str(json_path),
            session_id=session.session_id,
            exe=session.exe,
            args=session.args,
            started_at=session.started_at,
            completed_at=time.time(),
            temporary=bool(getattr(session, "temporary", False)),
        )
        if not json_path.is_file():
            return GpuCapture(
                **base,
                complete=False,
                error="capture.json not found: {}".format(json_path),
            )
        try:
            document = load_capture_json(json_path)
        except (CaptureSchemaError, OSError, ValueError) as exc:
            return GpuCapture(
                **base,
                complete=False,
                error="failed to load capture.json: {}".format(exc),
            )
        errors = validate_capture(document)
        if errors:
            return GpuCapture(
                **base,
                complete=False,
                error="invalid capture.json: {}".format("; ".join(errors)),
            )
        file_errors = validate_capture_files(session.output_dir, document)
        if file_errors:
            return GpuCapture(
                **base,
                complete=False,
                error="invalid capture files: {}".format(
                    "; ".join(file_errors)
                ),
            )
        summary = summarize_capture(document)
        events = document.get("events")
        resources = document.get("resources")
        warnings = document.get("warnings")
        replay = document.get("replay")
        verification = document.get("verification")
        replay_error = document.get("replay_error")
        if not isinstance(replay_error, str) or not replay_error:
            if isinstance(replay, dict) and replay.get("supported") is False:
                candidate = replay.get("error")
                replay_error = candidate if isinstance(candidate, str) else ""
        complete = document.get("complete") is True
        thumbnail = capture_thumbnail_info(document)
        thumbnail_path = ""
        if thumbnail is not None:
            resolved_thumbnail = resolve_thumbnail_path(
                session.output_dir, thumbnail
            )
            if resolved_thumbnail is not None:
                thumbnail_path = str(resolved_thumbnail)
        return GpuCapture(
            **base,
            complete=complete,
            api=str(document.get("api") or ""),
            summary=summary,
            events=list(events) if isinstance(events, list) else [],
            resources=list(resources) if isinstance(resources, list) else [],
            warnings=list(warnings) if isinstance(warnings, list) else [],
            replay=replay if isinstance(replay, dict) else None,
            verification=verification if isinstance(verification, str) else "",
            replay_error=replay_error if isinstance(replay_error, str) else "",
            thumbnail=thumbnail,
            thumbnail_path=thumbnail_path,
            error="" if complete else "GPU capture is incomplete",
        )

    def _stop_lock_for(self, session_id: int) -> threading.RLock:
        with self._lock:
            lock = self._stop_locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._stop_locks[session_id] = lock
            return lock

    def _stop_session(self, session: GpuSession, *, emit: bool) -> GpuCapture:
        action = GPU_ACTION_CAPTURE
        if not isinstance(session, GpuSession):
            raise ValueError("GPU capture session is not active")
        sid = session.session_id
        # Serialize stop calls for the same session: concurrent callers wait
        # for the in-flight stop and then reuse its cached capture (without
        # emitting duplicate events). If the in-flight stop failed, followers
        # see no cache and raise ValueError because the session is inactive.
        with self._stop_lock_for(sid):
            with self._lock:
                cached = self._completed.get(sid)
                if cached is not None:
                    return cached
                if self._active.get(sid) is not session:
                    raise ValueError("GPU capture session is not active")
                self._active.pop(sid, None)
                session.active = False
            try:
                self._bridge.stop_capture(sid)
            except Exception as exc:
                with self._lock:
                    self._stop_locks.pop(sid, None)
                if emit:
                    self._surface_error(
                        action,
                        exc,
                        fields={
                            "session_id": sid,
                            "exe": session.exe,
                            "args": session.args,
                            "output_dir": session.output_dir,
                        },
                    )
                raise
            capture = self._load_capture(session)
            with self._lock:
                self._completed[sid] = capture
                while len(self._completed) > self.MAX_COMPLETED_SESSIONS:
                    oldest = next(iter(self._completed))
                    if oldest == sid:
                        break
                    self._completed.pop(oldest, None)
                    self._stop_locks.pop(oldest, None)
            if emit:
                fields = {
                    "session_id": sid,
                    "exe": session.exe,
                    "args": session.args,
                    "output_dir": session.output_dir,
                    "capture_dir": capture.capture_dir,
                    "json_path": capture.json_path,
                    "complete": capture.complete,
                    "api": capture.api,
                    "summary": capture.summary,
                    "event_count": len(capture.events),
                    "resource_count": len(capture.resources),
                    "capture": capture,
                }
                if capture.complete:
                    self._emit_progress(
                        "completed", action, success=True, **fields
                    )
                else:
                    error_text = capture.error or "GPU capture is incomplete"
                    self._emit_progress(
                        "failed", action, error=error_text, **fields
                    )
                    synthetic = GpuBridgeError(error_text, code="incomplete")
                    _mark_error_emitted(synthetic)
                    self._emit_error(
                        action,
                        synthetic,
                        session_id=sid,
                        exe=session.exe,
                        output_dir=session.output_dir,
                    )
            return capture

    def stop(self, session: GpuSession) -> GpuCapture:
        """Stop ``session``, reap its native resources and return the capture.

        Idempotent and serialized per session: stopping an already-stopped
        session (including a concurrent caller that waited for an in-flight
        stop) returns the cached :class:`GpuCapture` without calling the
        bridge or emitting events again. Unknown/inactive sessions that have
        no cached capture raise :class:`ValueError`.
        """
        return self._stop_session(session, emit=True)

    # -------------------------------------------------------------- wait

    def wait_for_capture(
        self,
        session: GpuSession,
        timeout: float = 10.0,
        cancel_event: threading.Event | None = None,
        poll_interval: float | None = None,
    ) -> bool:
        """Poll ``<output_dir>/capture.json`` until complete or stop condition.

        Returns ``True`` when a schema-valid sidecar reports ``complete: true``.
        Returns ``False`` on timeout, cancellation, an inactive session, or an
        incomplete sidecar at timeout.
        """
        if not isinstance(session, GpuSession) or not session.active:
            return False
        with self._lock:
            if self._active.get(session.session_id) is not session:
                return False
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be a number") from None
        if timeout_value < 0:
            raise ValueError("timeout must not be negative")
        interval = self._poll_interval if poll_interval is None else max(0.005, float(poll_interval))
        deadline = time.monotonic() + timeout_value
        json_path = Path(session.output_dir) / CAPTURE_SIDECAR_FILENAME
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            if not session.active:
                return False
            try:
                if json_path.is_file():
                    document = load_capture_json(json_path)
                    if (
                        document.get("complete") is True
                        and not validate_capture_files(
                            session.output_dir, document
                        )
                    ):
                        return True
            except Exception:
                # Mid-write / missing sidecar: keep polling until timeout.
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            wait_time = min(interval, remaining)
            if cancel_event is not None:
                if cancel_event.wait(wait_time):
                    return False
            else:
                time.sleep(wait_time)

    # ----------------------------------------------------- full desktop flow

    def capture_desktop_frame(
        self,
        exe: str,
        args: str = "",
        frames: int = 1,
        timeout: float = 10.0,
        options: dict | None = None,
        cancel_event: threading.Event | None = None,
    ) -> GpuCapture:
        action = GPU_ACTION_CAPTURE
        if cancel_event is not None and cancel_event.is_set():
            exc = GpuBridgeError("GPU capture cancelled", code="cancelled")
            self._surface_error(action, exc, fields={"exe": str(exe or "")})
            raise exc
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError):
            exc = ValueError("timeout must be a number")
            self._surface_error(action, exc, fields={"exe": str(exe or "")})
            raise exc
        if not (timeout_value > 0):
            exc = ValueError("timeout must be a positive number")
            self._surface_error(action, exc, fields={"exe": str(exe or "")})
            raise exc
        opts = dict(options or {})
        opts["frames"] = frames
        session = None
        try:
            session = self.start_desktop_capture(exe, args, opts)
            self.trigger(session, frames)
            if cancel_event is not None and cancel_event.is_set():
                raise GpuBridgeError("GPU capture cancelled", code="cancelled")
            completed = self.wait_for_capture(
                session, timeout=timeout_value, cancel_event=cancel_event
            )
            if not completed:
                if cancel_event is not None and cancel_event.is_set():
                    raise GpuBridgeError("GPU capture cancelled", code="cancelled")
                timeout_detail = "timed out after {:.3g}s".format(timeout_value)
                try:
                    capture = self._stop_session(session, emit=False)
                except Exception as stop_exc:
                    if session.temporary:
                        self._remove_temp_dir(session.output_dir)
                    session = None
                    timed_out = GpuBridgeError(
                        "GPU capture did not complete: {}; cleanup failed: {}".format(
                            timeout_detail, stop_exc
                        ),
                        code="timeout",
                    )
                    raise timed_out from stop_exc
                if session.temporary:
                    self._remove_temp_dir(session.output_dir)
                session = None
                detail = capture.error or timeout_detail
                raise GpuBridgeError(
                    "GPU capture did not complete: {}".format(detail),
                    code="timeout",
                )
            capture = self.stop(session)
            if not capture.complete:
                # Keep ``session`` set until after the completeness check so
                # the cleanup path below removes a controller-created temp
                # directory even when stop() loaded an incomplete/invalid
                # re-read of the capture files.
                exc = GpuBridgeError(
                    "GPU capture did not complete: {}".format(
                        capture.error or "incomplete"
                    ),
                    code="incomplete",
                )
                _mark_error_emitted(exc)
                raise exc
            session = None
            return capture
        except BaseException as exc:
            cleanup_error = None
            if session is not None and session.active:
                try:
                    self._stop_session(session, emit=False)
                except Exception as stop_exc:
                    cleanup_error = stop_exc
                    logger.warning(
                        "failed to clean up GPU capture session: %s", stop_exc
                    )
            if session is not None and getattr(session, "temporary", False):
                self._remove_temp_dir(session.output_dir)
            if cleanup_error is not None:
                if isinstance(exc, GpuBridgeError):
                    chained = GpuBridgeError(
                        "{}; cleanup failed: {}".format(exc, cleanup_error),
                        code=getattr(exc, "code", None),
                    )
                    if _error_emitted(exc):
                        # The original failure was already surfaced (for
                        # example by trigger()); mark the chained exception so
                        # callers do not emit a duplicate failed/error pair.
                        _mark_error_emitted(chained)
                    else:
                        self._surface_error(
                            action,
                            chained,
                            fields={"exe": str(exe or "")},
                        )
                    raise chained from exc
                if not _error_emitted(exc):
                    self._surface_error(
                        action, exc, fields={"exe": str(exe or "")}
                    )
                raise
            if not _error_emitted(exc):
                self._surface_error(action, exc, fields={"exe": str(exe or "")})
            raise

    # ----------------------------------------------------------- cleanup

    @staticmethod
    def _remove_temp_dir(directory: str) -> bool:
        if not directory:
            return False
        try:
            shutil.rmtree(directory, ignore_errors=True)
            return True
        except Exception:
            logger.warning(
                "failed to remove temporary GPU capture directory %s",
                directory,
                exc_info=True,
            )
            return False

    def cleanup_capture_dir(self, capture) -> bool:
        """Remove a controller-managed temporary capture dir after archiving.

        Caller-provided output directories are never removed; only captures
        created from a controller-owned temp directory carry
        ``temporary=True``.
        """
        if not getattr(capture, "temporary", False):
            return False
        return self._remove_temp_dir(getattr(capture, "capture_dir", "") or "")

    # ------------------------------------------------------------ replay

    def replay_json(self, capture_path: str) -> dict:
        try:
            return self._bridge.replay_to_json(capture_path)
        except Exception as exc:
            self._surface_error(
                GPU_ACTION_REPLAY, exc, emit_progress=False
            )
            raise

    # ---------------------------------------------------------- shutdown

    def shutdown(self) -> None:
        """Stop active sessions and shut down the bridge. Idempotent."""
        with self._lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
            sessions = list(self._active.values())
        for session in sessions:
            if not session.active:
                continue
            try:
                self._stop_session(session, emit=False)
            except Exception as exc:
                logger.warning(
                    "failed to stop GPU capture session %s during shutdown: %s",
                    session.session_id,
                    exc,
                )
        try:
            self._bridge.shutdown()
        except Exception as exc:
            logger.warning("GPU bridge shutdown failed: %s", exc)
