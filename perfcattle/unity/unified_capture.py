# -*- coding: utf-8 -*-
"""Strict Android unified frame capture: validation, coordinator and index.

A strict unified frame is only produced when both sides describe the same
single rendered frame inside one helper-driven ``pause -> step 1`` transaction:

* the Unity FrameDebugger document is complete and stable (one ``frame_hash``,
  every event carries its detail);
* the GPU capture document is one complete frame with a single ``present``
  end event;
* both were collected between one helper pause and the matching resume.

Any failure raises :class:`UnifiedCaptureError`; callers must not write a
``perfcattle-unified-frame`` index for a failed transaction.
"""
from __future__ import annotations

import datetime
import json
import os
import time
import uuid

from logzero import logger

from perfcattle.gpu.schema import CAPTURE_FORMAT, validate_capture
from perfcattle.unity.draw_correlation import match_draws

UNIFIED_FRAME_FORMAT = "perfcattle-unified-frame"
UNIFIED_FRAME_FORMAT_VERSION = 1
UNIFIED_SYNC_MODE = "strict_single_step"
UNIFIED_SYNC_MODE_NORMAL = "normal_trigger_window"
UNIFIED_SYNC_STATUS = "exact"
UNIFIED_SYNC_STATUS_UNVERIFIED = "unverified"
UNIFIED_SYNC_STATUSES = (UNIFIED_SYNC_STATUS, UNIFIED_SYNC_STATUS_UNVERIFIED)
NORMAL_SYNC_REASON = (
    "PerfCattle Helper pause/step is unavailable; Unity FrameDebugger and GPU "
    "capture were collected within the same user trigger window, but "
    "same-frame identity is not proven"
)
UNIFIED_DIRNAME = "unified"
UNIFIED_INDEX_PREFIX = "unified_frame_"
UNIFIED_INDEX_SUFFIX = ".json"
UNIFIED_FAILURE_FILENAME = "failure.json"

FRAME_DEBUGGER_FORMAT = "perfcattle-frame-debugger"


class UnifiedCaptureError(RuntimeError):
    """Strict unified capture failed at a specific stage/code."""

    def __init__(self, message, *, code="strict_capture_failed", stage="", details=None):
        text = str(message).strip()
        if not text:
            text = "{} failed{}".format(
                str(code or "strict_capture_failed"),
                " at {}".format(stage) if stage else "",
            )
        super().__init__(text)
        self.code = str(code or "strict_capture_failed")
        self.stage = str(stage or "")
        self.details = dict(details or {})

    def to_dict(self):
        return {
            "code": self.code,
            "stage": self.stage,
            "message": str(self),
            "details": dict(self.details),
        }


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _json_object(value, *, code, stage, label):
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            with open(value, "r", encoding="utf-8-sig") as fp:
                data = json.load(fp)
        except (OSError, ValueError) as exc:
            raise UnifiedCaptureError(
                "{} could not be loaded: {}".format(label, exc),
                code=code,
                stage=stage,
            ) from exc
        if isinstance(data, dict):
            return data
    raise UnifiedCaptureError(
        "{} must be a JSON object".format(label), code=code, stage=stage
    )


def validate_frame_debugger_document(document):
    """Validate a complete, stable Unity FrameDebugger document.

    Raises :class:`UnifiedCaptureError` when the frame cannot prove it is one
    complete render frame. Returns the summary stored in the unified index.
    """
    if not isinstance(document, dict):
        raise UnifiedCaptureError(
            "Unity FrameDebugger document must be a JSON object",
            code="unity_document_invalid",
            stage="validate_unity",
        )
    if document.get("format") != FRAME_DEBUGGER_FORMAT:
        raise UnifiedCaptureError(
            "Unity FrameDebugger document has an unexpected format: {!r}".format(
                document.get("format")
            ),
            code="unity_document_invalid",
            stage="validate_unity",
        )
    frame_hash = document.get("frame_hash")
    if not _is_int(frame_hash):
        raise UnifiedCaptureError(
            "Unity FrameDebugger document has no frame_hash",
            code="unity_frame_hash_missing",
            stage="validate_unity",
        )
    events = document.get("events")
    if not isinstance(events, list) or not events:
        raise UnifiedCaptureError(
            "Unity FrameDebugger returned no rendering events",
            code="unity_events_missing",
            stage="validate_unity",
        )
    if document.get("details_complete") is not True:
        raise UnifiedCaptureError(
            "Unity FrameDebugger details are incomplete",
            code="frame_debugger_details_incomplete",
            stage="validate_unity",
            details={
                "detail_count": document.get("detail_count"),
                "event_count": document.get("event_count"),
                "warning": document.get("warning"),
            },
        )
    event_count = document.get("event_count")
    detail_count = document.get("detail_count")
    if not _is_int(event_count):
        event_count = len(events)
    if not _is_int(detail_count):
        detail_count = sum(
            1
            for event in events
            if isinstance(event, dict) and isinstance(event.get("detail"), dict)
        )
    if event_count != len(events) or detail_count != event_count:
        raise UnifiedCaptureError(
            "Unity FrameDebugger detail/event counts are inconsistent",
            code="frame_debugger_details_incomplete",
            stage="validate_unity",
            details={
                "event_count": event_count,
                "detail_count": detail_count,
                "events_length": len(events),
            },
        )
    for position, event in enumerate(events):
        if not isinstance(event, dict) or not isinstance(event.get("detail"), dict):
            raise UnifiedCaptureError(
                "Unity FrameDebugger event {} has no detail".format(position),
                code="frame_debugger_details_incomplete",
                stage="validate_unity",
                details={"event_index": position},
            )
    return {
        "frame_hash": frame_hash,
        "event_count": event_count,
        "detail_count": detail_count,
        "details_complete": True,
    }


def summarize_frame_debugger_document(document):
    """Loose summary for non-strict (normal) unified captures.

    Normal mode records whatever FrameDebugger returned in the trigger window,
    including incomplete event details with a warning; it never claims exact
    same-frame proof.
    """
    if not isinstance(document, dict):
        raise UnifiedCaptureError(
            "Unity FrameDebugger document must be a JSON object",
            code="unity_document_invalid",
            stage="validate_unity",
        )
    if document.get("format") != FRAME_DEBUGGER_FORMAT:
        raise UnifiedCaptureError(
            "Unity FrameDebugger document has an unexpected format: {!r}".format(
                document.get("format")
            ),
            code="unity_document_invalid",
            stage="validate_unity",
        )
    events = document.get("events")
    events = events if isinstance(events, list) else []
    frame_hash = document.get("frame_hash")
    event_count = document.get("event_count")
    if not _is_int(event_count):
        event_count = len(events)
    detail_count = document.get("detail_count")
    if not _is_int(detail_count):
        detail_count = sum(
            1
            for event in events
            if isinstance(event, dict) and isinstance(event.get("detail"), dict)
        )
    details_complete = document.get("details_complete")
    if not isinstance(details_complete, bool):
        details_complete = bool(events) and detail_count == event_count
    return {
        "frame_hash": frame_hash if _is_int(frame_hash) else None,
        "event_count": event_count,
        "detail_count": detail_count,
        "details_complete": details_complete,
    }


def validate_gpu_capture_document(document):
    """Validate that a GPU capture document is exactly one complete frame."""
    if not isinstance(document, dict):
        raise UnifiedCaptureError(
            "GPU capture document must be a JSON object",
            code="gpu_capture_invalid",
            stage="validate_gpu",
        )
    if document.get("format") != CAPTURE_FORMAT:
        raise UnifiedCaptureError(
            "GPU capture document has an unexpected format: {!r}".format(
                document.get("format")
            ),
            code="gpu_capture_invalid",
            stage="validate_gpu",
        )
    errors = validate_capture(document)
    if errors:
        raise UnifiedCaptureError(
            "Invalid GPU capture document: " + "; ".join(errors),
            code="gpu_capture_invalid",
            stage="validate_gpu",
            details={"errors": errors},
        )
    if document.get("complete") is not True:
        raise UnifiedCaptureError(
            "GPU capture is incomplete (complete=false)",
            code="gpu_capture_incomplete",
            stage="validate_gpu",
            details={"warnings": list(document.get("warnings") or [])},
        )
    frame = document.get("frame")
    if not isinstance(frame, dict):
        raise UnifiedCaptureError(
            "GPU capture has no frame metadata",
            code="gpu_frame_missing",
            stage="validate_gpu",
        )
    index = frame.get("index")
    if not _is_int(index) or index < 0:
        raise UnifiedCaptureError(
            "GPU capture has no valid frame.index",
            code="gpu_frame_index_missing",
            stage="validate_gpu",
        )
    events = document.get("events")
    if not isinstance(events, list):
        raise UnifiedCaptureError(
            "GPU capture has no event list",
            code="gpu_capture_invalid",
            stage="validate_gpu",
        )
    presents = [
        event
        for event in events
        if isinstance(event, dict) and event.get("kind") == "present"
    ]
    if len(presents) != 1:
        if len(presents) > 1:
            raise UnifiedCaptureError(
                "GPU capture contains {} frames ({} present events); strict mode "
                "requires exactly one".format(len(presents), len(presents)),
                code="gpu_frame_not_single",
                stage="validate_gpu",
                details={"present_count": len(presents)},
            )
        raise UnifiedCaptureError(
            "GPU capture has no present frame-end event",
            code="gpu_frame_end_missing",
            stage="validate_gpu",
        )
    present = presents[0]
    begin_ns = frame.get("begin_ns")
    end_ns = frame.get("end_ns")
    timestamp_ns = present.get("timestamp_ns")
    if _is_int(begin_ns) and _is_int(end_ns) and _is_int(timestamp_ns):
        if begin_ns > end_ns or not (begin_ns <= timestamp_ns <= end_ns):
            raise UnifiedCaptureError(
                "GPU present event is outside the captured frame bounds",
                code="gpu_frame_bounds_invalid",
                stage="validate_gpu",
                details={
                    "begin_ns": begin_ns,
                    "end_ns": end_ns,
                    "present_ns": timestamp_ns,
                },
            )
    for event in events:
        if not isinstance(event, dict) or event.get("kind") != "gpu_timings":
            continue
        details = event.get("details")
        if not isinstance(details, dict):
            continue
        timing_frame = details.get("frame")
        if _is_int(timing_frame) and timing_frame != index:
            raise UnifiedCaptureError(
                "GPU capture contains timings for another frame ({} != {})".format(
                    timing_frame, index
                ),
                code="gpu_frame_not_single",
                stage="validate_gpu",
                details={"frame_index": index, "timing_frame": timing_frame},
            )
    return {
        "frame_index": index,
        "frame_count": 1,
        "complete": True,
        "end_event": "present",
        "event_count": len(events),
        "warnings": [str(item) for item in (document.get("warnings") or [])],
    }


def build_unified_frame_document(
    *,
    capture_token,
    api,
    package,
    device,
    unity_summary,
    gpu_summary,
    unity_paths,
    gpu_paths,
    created_at=None,
    analysis=None,
):
    """Build the ``perfcattle-unified-frame`` index document."""
    if not capture_token:
        raise UnifiedCaptureError(
            "capture_token is required", code="unified_index_invalid", stage="archive"
        )
    if analysis is None:
        analysis = {
            "correlation": {
                "status": "timeline_only",
                "matches": [],
                "reason": "no verified per-event mapping between Unity events and GPU API calls",
            }
        }
    return {
        "format": UNIFIED_FRAME_FORMAT,
        "schema_version": UNIFIED_FRAME_FORMAT_VERSION,
        "capture_token": str(capture_token),
        "platform": "android",
        "api": str(api or ""),
        "device": str(device or ""),
        "package": str(package or ""),
        "created_at": created_at
        or datetime.datetime.now().isoformat(timespec="seconds"),
        "sync": {
            "mode": UNIFIED_SYNC_MODE,
            "status": UNIFIED_SYNC_STATUS,
            "helper": {
                "available": True,
                "paused": True,
                "step_count": 1,
                "step_confirmed": True,
            },
            "unity": dict(unity_summary),
            "gpu": dict(gpu_summary),
        },
        "unity": dict(unity_paths),
        "gpu": dict(gpu_paths),
        "analysis": dict(analysis),
    }


def _correlation_blocker(index, unity, gpu):
    sync = index.get("sync")
    if (index.get("format") != UNIFIED_FRAME_FORMAT or not index.get("capture_token")
            or not isinstance(sync, dict) or sync.get("status") not in UNIFIED_SYNC_STATUSES
            or sync.get("same_frame") is False):
        return "missing unified capture identity or incompatible frame sync"
    mode = UNIFIED_SYNC_MODE if sync["status"] == UNIFIED_SYNC_STATUS else UNIFIED_SYNC_MODE_NORMAL
    if sync.get("mode", mode) != mode:
        return "conflicting synchronization mode and status"
    # Legacy sources lack embedded tokens. The archive names both artifacts
    # after the transaction, so reject explicitly foreign references as well.
    stem = UNIFIED_INDEX_PREFIX + str(index["capture_token"])
    for side, key in (("unity", "json"), ("gpu", "capture_json")):
        paths = index.get(side)
        if not isinstance(paths, dict) or not isinstance(paths.get(key), str):
            return "missing unified capture source reference"
        for part in paths[key].replace("\\", "/").split("/"):
            if part.startswith(UNIFIED_INDEX_PREFIX) and part not in (stem, stem + ".frame-debugger.json"):
                return "capture token conflicts with source reference"
    u = sync.get("unity")
    g = sync.get("gpu")
    frame = gpu.get("frame")
    if (not all(isinstance(item, dict) for item in (u, g, frame))
            or unity.get("format") != FRAME_DEBUGGER_FORMAT or gpu.get("format") != CAPTURE_FORMAT
            or gpu.get("complete") is not True or g.get("frame_count", 1) != 1):
        return "missing or incomplete unified source documents"
    for key in ("capture_token", "session_id", "package", "device", "api"):
        values = [doc[key] for doc in (index, sync, u, g, unity, gpu) if doc.get(key)]
        if any(value != values[0] for value in values):
            return "conflicting capture identity: " + key
    # A Unity frame hash is NOT a GPU frame counter. Check each against its
    # own archived summary, and compare explicit frame indices only if present.
    if (not _is_int(u.get("frame_hash")) or u["frame_hash"] != unity.get("frame_hash")
            or not _is_int(frame.get("index")) or g.get("frame_index") != frame["index"]
            or any(doc.get("frame_index", frame["index"]) != frame["index"]
                   for doc in (sync, u, unity, gpu))):
        return "frame identity conflicts with the unified capture"
    for summary, doc in ((u, unity), (g, gpu)):
        events = doc.get("events")
        if not isinstance(events, list) or summary.get("event_count") != len(events):
            return "event list differs from the unified capture summary"
        if any(event.get("frame_index", frame["index"]) != frame["index"]
               for event in events if isinstance(event, dict)):
            return "event belongs to another frame"
    return ""


def reanalyze_unified_frame(index_document, unity_doc, gpu_doc):
    """Refresh hints in memory using only the two validated sources of this index."""
    reason = _correlation_blocker(index_document, unity_doc, gpu_doc)
    matches = []
    if not reason:
        matches = match_draws(
            unity_doc["events"], gpu_doc["events"],
            exact=index_document["sync"]["status"] == UNIFIED_SYNC_STATUS,
        )
        reason = ("ordered draw signatures; not verified event identities" if matches else
                  "insufficient unique ordered draw signatures")
    previous = index_document.get("analysis")
    analysis = dict(previous) if isinstance(previous, dict) else {}
    analysis["correlation"] = {
        "status": "heuristic" if matches else "timeline_only",
        "reason": reason,
        "matches": matches,
    }
    return dict(index_document, analysis=analysis)


def _extract_document(payload, *, kind):
    """Return the capture document from a result mapping or JSON path."""
    if isinstance(payload, dict):
        document = payload.get("document")
        if isinstance(document, dict):
            return document
        path_key = "json_file" if kind == "unity" else "json_path"
        path = payload.get(path_key)
        if isinstance(path, str) and path:
            return _json_object(
                path,
                code="{}_document_missing".format(kind),
                stage="validate_{}".format(kind),
                label="{} document".format(kind),
            )
    raise UnifiedCaptureError(
        "{} result has no capture document".format(kind),
        code="{}_document_missing".format(kind),
        stage="validate_{}".format(kind),
    )


class StrictUnifiedCapture:
    """Run one strict single-step unified capture transaction.

    ``unity`` and ``gpu`` are duck-typed adapters. The GPU capture is already
    armed (waiting for trigger) before :meth:`run` is called; the service owns
    app launch and device cleanup around it.
    """

    def __init__(self, unity, gpu, *, token_factory=None):
        self._unity = unity
        self._gpu = gpu
        self._token_factory = token_factory or (lambda: uuid.uuid4().hex)
        self.state = "created"
        self.stages = []

    def _transition(self, state, on_stage):
        self.state = state
        if state not in self.stages:
            self.stages.append(state)
        if on_stage is None:
            return
        try:
            on_stage(state)
        except Exception:
            logger.debug("unified capture stage callback failed", exc_info=True)

    def _step_timeout(self, timeout):
        try:
            value = float(timeout)
        except (TypeError, ValueError):
            value = 30.0
        return max(1.0, value)

    def run(
        self,
        *,
        timeout=30.0,
        helper_timeout=15.0,
        frame_debugger_timeout=10.0,
        on_stage=None,
    ):
        token = str(self._token_factory())
        paused = False
        resume_attempted = False
        resume_errors = []
        primary_error = None
        result = None
        try:
            self._transition("validating", on_stage)
            availability = self._unity.helper_available()
            if not isinstance(availability, dict):
                availability = {"available": bool(availability)}
            if not availability.get("available"):
                raise UnifiedCaptureError(
                    "PerfCattle Unity Helper pause/step control is unavailable"
                    + (
                        ": {}".format(availability.get("reason"))
                        if availability.get("reason")
                        else ""
                    ),
                    code="helper_unavailable",
                    stage="validating",
                    details={"reason": availability.get("reason", "")},
                )
            self._transition("gpu_armed", on_stage)
            self._transition("unity_paused", on_stage)
            pause_timeout = self._step_timeout(helper_timeout)
            if not self._unity.pause(timeout=pause_timeout):
                raise UnifiedCaptureError(
                    "Unity Helper did not confirm pause",
                    code="helper_pause_failed",
                    stage="unity_paused",
                )
            paused = True
            self._transition("frame_step_started", on_stage)
            step_result = self._unity.step(1, timeout=pause_timeout)
            if not step_result:
                raise UnifiedCaptureError(
                    "Unity Helper did not confirm step 1",
                    code="step_not_confirmed",
                    stage="frame_step_started",
                )
            self._transition("frame_step_confirmed", on_stage)

            self._gpu.trigger(timeout=pause_timeout)
            gpu_payload = self._gpu.wait(timeout=timeout)
            self._transition("gpu_captured", on_stage)

            unity_payload = self._unity.capture_frame_debugger(
                timeout=frame_debugger_timeout
            )
            if isinstance(unity_payload, dict) and unity_payload.get("status") == 0:
                raise UnifiedCaptureError(
                    "Unity FrameDebugger capture failed: {}".format(
                        unity_payload.get("msg") or "unknown error"
                    ),
                    code="frame_debugger_capture_failed",
                    stage="frame_debugger_captured",
                    details={"result": unity_payload},
                )
            self._transition("frame_debugger_captured", on_stage)

            gpu_document = _extract_document(gpu_payload, kind="gpu")
            unity_document = _extract_document(unity_payload, kind="unity")
            gpu_summary = validate_gpu_capture_document(gpu_document)
            unity_summary = validate_frame_debugger_document(unity_document)
            self._transition("validating_exact_match", on_stage)

            sync = {
                "mode": UNIFIED_SYNC_MODE,
                "status": UNIFIED_SYNC_STATUS,
                "helper": {
                    "available": True,
                    "paused": True,
                    "step_count": 1,
                    "step_confirmed": True,
                },
                "unity": unity_summary,
                "gpu": gpu_summary,
            }
            result = {
                "status": 1,
                "capture_token": token,
                "stages": list(self.stages),
                "sync": sync,
                "unity": {
                    "document": unity_document,
                    "result": unity_payload if isinstance(unity_payload, dict) else {},
                    "summary": unity_summary,
                },
                "gpu": {
                    "document": gpu_document,
                    "result": gpu_payload if isinstance(gpu_payload, dict) else {},
                    "summary": gpu_summary,
                },
            }
        except UnifiedCaptureError as exc:
            primary_error = exc
            self._transition("failed", on_stage)
        except Exception as exc:
            message = str(exc).strip() or "{}: {}".format(
                type(exc).__name__, "strict capture failed"
            )
            primary_error = UnifiedCaptureError(
                message,
                code="strict_capture_failed",
                stage=self.state,
                details={"exception": type(exc).__name__},
            )
            self._transition("failed", on_stage)
        finally:
            if paused:
                resume_attempted = True
                if primary_error is not None:
                    self._transition("restore_helper", on_stage)
                try:
                    if not self._unity.resume(
                        timeout=self._step_timeout(helper_timeout)
                    ):
                        resume_errors.append("helper resume was not confirmed")
                except Exception as exc:
                    resume_errors.append(str(exc))
                    logger.warning("strict unified capture resume failed: %s", exc)

        if primary_error is not None:
            primary_error.details.setdefault("capture_token", token)
            primary_error.details["stages"] = list(self.stages)
            primary_error.details["helper_resume_attempted"] = resume_attempted
            if resume_errors:
                primary_error.details["helper_resume_errors"] = list(resume_errors)
            raise primary_error
        if resume_errors:
            if primary_error is None:
                self._transition("restore_helper", on_stage)
            error = UnifiedCaptureError(
                "Unity Helper resume failed after strict capture: {}".format(
                    "; ".join(resume_errors)
                ),
                code="helper_resume_failed",
                stage="restore_helper",
                details={
                    "capture_token": token,
                    "stages": list(self.stages),
                    "helper_resume_attempted": True,
                    "helper_resume_errors": list(resume_errors),
                },
            )
            raise error
        self._transition("archived", on_stage)
        result["stages"] = list(self.stages)
        result["restore"] = {"helper_resumed": True, "errors": []}
        return result


class NormalUnifiedCapture:
    """Collect GPU + FrameDebugger in one trigger window without strict proof.

    Used when the target app has no usable PerfCattle Helper. The GPU capture
    still has to be exactly one complete frame; the FrameDebugger side may be
    incomplete and is explicitly marked ``unverified`` in ``sync.status``.
    """

    def __init__(self, unity, gpu, *, token_factory=None):
        self._unity = unity
        self._gpu = gpu
        self._token_factory = token_factory or (lambda: uuid.uuid4().hex)
        self.state = "created"
        self.stages = []

    def _transition(self, state, on_stage):
        self.state = state
        if state not in self.stages:
            self.stages.append(state)
        if on_stage is None:
            return
        try:
            on_stage(state)
        except Exception:
            logger.debug("unified capture stage callback failed", exc_info=True)

    def run(
        self,
        *,
        timeout=30.0,
        frame_debugger_timeout=10.0,
        on_stage=None,
        reason="",
    ):
        token = str(self._token_factory())
        try:
            self._transition("validating", on_stage)
            self._gpu.trigger(timeout=timeout)
            gpu_payload = self._gpu.wait(timeout=timeout)
            self._transition("gpu_captured", on_stage)

            unity_payload = self._unity.capture_frame_debugger(
                timeout=frame_debugger_timeout
            )
            if isinstance(unity_payload, dict) and unity_payload.get("status") == 0:
                raise UnifiedCaptureError(
                    "Unity FrameDebugger capture failed: {}".format(
                        unity_payload.get("msg") or "unknown error"
                    ),
                    code="frame_debugger_capture_failed",
                    stage="frame_debugger_captured",
                    details={"result": unity_payload},
                )
            self._transition("frame_debugger_captured", on_stage)

            gpu_document = _extract_document(gpu_payload, kind="gpu")
            unity_document = _extract_document(unity_payload, kind="unity")
            gpu_summary = validate_gpu_capture_document(gpu_document)
            unity_summary = summarize_frame_debugger_document(unity_document)
            self._transition("validating_normal_match", on_stage)
            sync = {
                "mode": UNIFIED_SYNC_MODE_NORMAL,
                "status": UNIFIED_SYNC_STATUS_UNVERIFIED,
                "reason": str(reason or NORMAL_SYNC_REASON),
                "helper": {
                    "available": False,
                    "paused": False,
                    "step_count": 0,
                    "step_confirmed": False,
                },
                "unity": unity_summary,
                "gpu": gpu_summary,
            }
        except UnifiedCaptureError as exc:
            self._transition("failed", on_stage)
            exc.details.setdefault("capture_token", token)
            exc.details["stages"] = list(self.stages)
            raise
        except Exception as exc:
            self._transition("failed", on_stage)
            message = str(exc).strip() or "{}: {}".format(
                type(exc).__name__, "unified capture failed"
            )
            error = UnifiedCaptureError(
                message,
                code="unified_capture_failed",
                stage=self.state,
                details={
                    "exception": type(exc).__name__,
                    "capture_token": token,
                    "stages": list(self.stages),
                },
            )
            raise error from exc

        self._transition("archived", on_stage)
        return {
            "status": 1,
            "capture_token": token,
            "stages": list(self.stages),
            "sync": sync,
            "unity": {
                "document": unity_document,
                "result": unity_payload if isinstance(unity_payload, dict) else {},
                "summary": unity_summary,
            },
            "gpu": {
                "document": gpu_document,
                "result": gpu_payload if isinstance(gpu_payload, dict) else {},
                "summary": gpu_summary,
            },
        }
