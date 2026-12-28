# -*- coding: utf-8 -*-
"""Tests for strict Android unified frame validation and coordinator."""
from __future__ import annotations

import json
import pytest

from perfcattle.unity.unified_capture import (
    StrictUnifiedCapture,
    UNIFIED_FRAME_FORMAT,
    UNIFIED_SYNC_MODE,
    UNIFIED_SYNC_STATUS,
    UnifiedCaptureError,
    build_unified_frame_document,
    validate_frame_debugger_document,
    validate_gpu_capture_document,
)


def _frame_document(**overrides):
    doc = {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "frame_hash": 424242,
        "event_count": 2,
        "detail_count": 2,
        "details_complete": True,
        "events": [
            {"index": 0, "name": "Camera.Render", "type_name": "Clear", "detail": {"type": "clear"}},
            {"index": 1, "name": "Draw Mesh", "type_name": "Draw", "detail": {"type": "draw"}},
        ],
    }
    doc.update(overrides)
    return doc


def _gpu_document(**overrides):
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "gles",
        "adapter": {"vendor_id": 0, "device_id": 0, "description": "Adreno"},
        "frame": {"index": 7, "begin_ns": 1000, "end_ns": 4000},
        "resources": [{"id": 1, "kind": "buffer", "name": "buf"}],
        "events": [
            {"index": 0, "kind": "draw", "name": "glDrawArrays", "timestamp_ns": 2000, "details": {}},
            {"index": 1, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 4000, "details": {}},
        ],
        "warnings": [],
        "complete": True,
    }
    doc.update(overrides)
    return doc


# ------------------------------------------------------------ validation


def test_validate_frame_debugger_accepts_complete_document():
    summary = validate_frame_debugger_document(_frame_document())
    assert summary == {
        "frame_hash": 424242,
        "event_count": 2,
        "detail_count": 2,
        "details_complete": True,
    }


@pytest.mark.parametrize(
    "overrides, code",
    [
        ({"frame_hash": None}, "unity_frame_hash_missing"),
        ({"details_complete": False}, "frame_debugger_details_incomplete"),
        ({"detail_count": 1}, "frame_debugger_details_incomplete"),
        ({"events": []}, "unity_events_missing"),
        ({"events": [{"index": 0, "detail": None}]}, "frame_debugger_details_incomplete"),
        ({"format": "other"}, "unity_document_invalid"),
    ],
)
def test_validate_frame_debugger_rejects_incomplete_frames(overrides, code):
    with pytest.raises(UnifiedCaptureError) as excinfo:
        validate_frame_debugger_document(_frame_document(**overrides))
    assert excinfo.value.code == code
    assert excinfo.value.stage == "validate_unity"


def test_validate_gpu_accepts_single_complete_frame():
    summary = validate_gpu_capture_document(_gpu_document())
    assert summary["frame_index"] == 7
    assert summary["frame_count"] == 1
    assert summary["complete"] is True
    assert summary["end_event"] == "present"


def test_validate_gpu_rejects_missing_and_multiple_presents():
    missing = _gpu_document(
        events=[{"index": 0, "kind": "draw", "name": "glDrawArrays", "timestamp_ns": 2000, "details": {}}]
    )
    with pytest.raises(UnifiedCaptureError) as excinfo:
        validate_gpu_capture_document(missing)
    assert excinfo.value.code == "gpu_frame_end_missing"

    multiple = _gpu_document(
        events=[
            {"index": 0, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 3000, "details": {}},
            {"index": 1, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 4000, "details": {}},
        ]
    )
    with pytest.raises(UnifiedCaptureError) as excinfo:
        validate_gpu_capture_document(multiple)
    assert excinfo.value.code == "gpu_frame_not_single"


def test_validate_gpu_rejects_incomplete_or_invalid_document():
    with pytest.raises(UnifiedCaptureError) as excinfo:
        validate_gpu_capture_document(_gpu_document(complete=False))
    assert excinfo.value.code == "gpu_capture_incomplete"

    with pytest.raises(UnifiedCaptureError) as excinfo:
        validate_gpu_capture_document(_gpu_document(api="metal"))
    assert excinfo.value.code == "gpu_capture_invalid"

    with pytest.raises(UnifiedCaptureError) as excinfo:
        validate_gpu_capture_document(_gpu_document(frame={"index": 7, "begin_ns": 5000, "end_ns": 6000}))
    assert excinfo.value.code == "gpu_frame_bounds_invalid"


def test_validate_gpu_rejects_timings_from_another_frame():
    doc = _gpu_document()
    doc["events"].insert(
        0,
        {
            "index": 2,
            "kind": "gpu_timings",
            "name": "gpu_timings",
            "timestamp_ns": 3500,
            "details": {"frame": 8, "results": []},
        },
    )
    with pytest.raises(UnifiedCaptureError) as excinfo:
        validate_gpu_capture_document(doc)
    assert excinfo.value.code == "gpu_frame_not_single"


def test_build_unified_frame_document_has_expected_shape():
    doc = build_unified_frame_document(
        capture_token="abc123",
        api="vulkan",
        package="com.example.game",
        device="serial-1",
        unity_summary=validate_frame_debugger_document(_frame_document()),
        gpu_summary=validate_gpu_capture_document(_gpu_document(api="vulkan")),
        unity_paths={"json": "unity/u.json", "raw": "unity/u.raw"},
        gpu_paths={"capture_json": "gpu/u/capture.json"},
        created_at="2026-12-28T10:00:00",
    )
    assert doc["format"] == UNIFIED_FRAME_FORMAT
    assert doc["schema_version"] == 1
    assert doc["capture_token"] == "abc123"
    assert doc["platform"] == "android"
    assert doc["sync"]["mode"] == UNIFIED_SYNC_MODE
    assert doc["sync"]["status"] == UNIFIED_SYNC_STATUS
    assert doc["sync"]["helper"] == {
        "available": True,
        "paused": True,
        "step_count": 1,
        "step_confirmed": True,
    }
    assert doc["sync"]["unity"]["frame_hash"] == 424242
    assert doc["sync"]["gpu"]["frame_index"] == 7
    assert doc["unity"]["json"] == "unity/u.json"
    assert doc["gpu"]["capture_json"] == "gpu/u/capture.json"
    assert "correlation" in doc["analysis"]


# ------------------------------------------------------------ coordinator


class _UnityAdapter:
    def __init__(self, *, available=True, step_result=True, document=None, capture_error=None, resume_error=None):
        self.available = available
        self.step_result = step_result
        self.document = _frame_document() if document is None else document
        self.capture_error = capture_error
        self.resume_error = resume_error
        self.calls = []
        self.resume_count = 0

    def helper_available(self):
        self.calls.append("helper_available")
        return {"available": self.available, "reason": "" if self.available else "no helper"}

    def pause(self, timeout=8):
        self.calls.append("pause")
        return True

    def step(self, frames=1, timeout=8):
        self.calls.append(("step", frames))
        return self.step_result

    def resume(self, timeout=8):
        self.calls.append("resume")
        self.resume_count += 1
        if self.resume_error is not None:
            raise self.resume_error
        return True

    def capture_frame_debugger(self, timeout=10):
        self.calls.append("capture_frame_debugger")
        if self.capture_error is not None:
            raise self.capture_error
        return {"status": 1, "json_file": "unused.json", "document": self.document}


class _GpuAdapter:
    def __init__(self, *, document=None):
        self.document = _gpu_document() if document is None else document
        self.calls = []

    def trigger(self, timeout=8):
        self.calls.append("trigger")
        return {"ok": True}

    def wait(self, timeout=30):
        self.calls.append("wait")
        return {"json_path": "unused.json", "document": self.document}


def test_coordinator_success_runs_single_step_transaction():
    unity = _UnityAdapter()
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(
        unity, gpu, token_factory=lambda: "token-1"
    )
    stages = []

    result = coordinator.run(timeout=5.0, on_stage=stages.append)

    assert unity.calls == [
        "helper_available",
        "pause",
        ("step", 1),
        "capture_frame_debugger",
        "resume",
    ]
    assert gpu.calls == ["trigger", "wait"]
    assert result["status"] == 1
    assert result["capture_token"] == "token-1"
    assert result["sync"]["status"] == "exact"
    assert result["sync"]["unity"]["frame_hash"] == 424242
    assert result["sync"]["gpu"]["frame_index"] == 7
    assert result["restore"] == {"helper_resumed": True, "errors": []}
    assert stages == [
        "validating",
        "gpu_armed",
        "unity_paused",
        "frame_step_started",
        "frame_step_confirmed",
        "gpu_captured",
        "frame_debugger_captured",
        "validating_exact_match",
        "archived",
    ]


def test_coordinator_rejects_missing_helper_without_pausing():
    unity = _UnityAdapter(available=False)
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "helper_unavailable"
    assert excinfo.value.stage == "validating"
    assert unity.calls == ["helper_available"]
    assert gpu.calls == []
    assert coordinator.state == "failed"


def test_coordinator_resumes_when_step_not_confirmed():
    unity = _UnityAdapter(step_result=False)
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "step_not_confirmed"
    assert "resume" in unity.calls
    assert gpu.calls == []
    assert excinfo.value.details["helper_resume_attempted"] is True


def test_coordinator_rejects_multi_frame_gpu_capture_and_resumes():
    bad_doc = _gpu_document(
        events=[
            {"index": 0, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 3000, "details": {}},
            {"index": 1, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 4000, "details": {}},
        ]
    )
    unity = _UnityAdapter()
    gpu = _GpuAdapter(document=bad_doc)
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "gpu_frame_not_single"
    assert unity.resume_count == 1


def test_coordinator_rejects_incomplete_frame_debugger_and_resumes():
    incomplete = _frame_document(details_complete=False, detail_count=1)
    unity = _UnityAdapter(document=incomplete)
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "frame_debugger_details_incomplete"
    assert unity.resume_count == 1


def test_coordinator_resumes_after_capture_exception():
    unity = _UnityAdapter(capture_error=RuntimeError("protocol dropped"))
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "strict_capture_failed"
    assert excinfo.value.details["exception"] == "RuntimeError"
    assert unity.resume_count == 1


def test_coordinator_reports_resume_failure_after_successful_validation():
    unity = _UnityAdapter(resume_error=RuntimeError("socket closed"))
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "helper_resume_failed"
    assert excinfo.value.details["helper_resume_errors"] == ["socket closed"]


def test_coordinator_keeps_primary_error_when_resume_also_fails():
    unity = _UnityAdapter(step_result=False, resume_error=RuntimeError("socket closed"))
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "step_not_confirmed"
    assert excinfo.value.details["helper_resume_errors"] == ["socket closed"]


# ------------------------------------------------------------ normal mode


def test_summarize_frame_debugger_document_allows_incomplete_details():
    from perfcattle.unity.unified_capture import summarize_frame_debugger_document

    summary = summarize_frame_debugger_document(
        _frame_document(details_complete=False, detail_count=1)
    )
    assert summary["frame_hash"] == 424242
    assert summary["event_count"] == 2
    assert summary["detail_count"] == 1
    assert summary["details_complete"] is False


def test_normal_unified_capture_collects_incomplete_frame_debugger():
    from perfcattle.unity.unified_capture import (
        NORMAL_SYNC_REASON,
        NormalUnifiedCapture,
        UNIFIED_SYNC_MODE_NORMAL,
        UNIFIED_SYNC_STATUS_UNVERIFIED,
    )

    class Unity(object):
        def __init__(self):
            self.calls = []

        def capture_frame_debugger(self, timeout=10):
            self.calls.append(timeout)
            return {
                "status": 1,
                "document": _frame_document(
                    details_complete=False, detail_count=1
                ),
            }

    unity = Unity()
    gpu = _GpuAdapter()
    coordinator = NormalUnifiedCapture(
        unity, gpu, token_factory=lambda: "normal-token"
    )
    stages = []

    result = coordinator.run(
        timeout=2.0, frame_debugger_timeout=1.5, on_stage=stages.append
    )

    assert unity.calls == [1.5]
    assert gpu.calls == ["trigger", "wait"]
    assert result["capture_token"] == "normal-token"
    assert result["sync"]["mode"] == UNIFIED_SYNC_MODE_NORMAL
    assert result["sync"]["status"] == UNIFIED_SYNC_STATUS_UNVERIFIED
    assert result["sync"]["reason"] == NORMAL_SYNC_REASON
    assert result["sync"]["helper"]["available"] is False
    assert result["sync"]["unity"]["details_complete"] is False
    assert result["sync"]["gpu"]["frame_index"] == 7
    assert stages == [
        "validating",
        "gpu_captured",
        "frame_debugger_captured",
        "validating_normal_match",
        "archived",
    ]


def test_normal_unified_capture_still_requires_single_complete_gpu_frame():
    from perfcattle.unity.unified_capture import NormalUnifiedCapture

    bad_doc = _gpu_document(
        events=[
            {"index": 0, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 3000, "details": {}},
            {"index": 1, "kind": "present", "name": "eglSwapBuffers", "timestamp_ns": 4000, "details": {}},
        ]
    )
    unity = _UnityAdapter()
    gpu = _GpuAdapter(document=bad_doc)
    coordinator = NormalUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "gpu_frame_not_single"


def test_unified_capture_error_falls_back_to_code_when_message_empty():
    error = UnifiedCaptureError("", code="helper_pause_failed", stage="unity_paused")
    assert str(error) == "helper_pause_failed failed at unity_paused"


def test_coordinator_reports_exception_type_when_message_empty():
    class EmptyErrorUnity(_UnityAdapter):
        def pause(self, timeout=8):
            self.calls.append("pause")
            raise TimeoutError()

    unity = EmptyErrorUnity()
    gpu = _GpuAdapter()
    coordinator = StrictUnifiedCapture(unity, gpu)

    with pytest.raises(UnifiedCaptureError) as excinfo:
        coordinator.run()

    assert excinfo.value.code == "strict_capture_failed"
    assert "TimeoutError" in str(excinfo.value)
    assert excinfo.value.stage == "unity_paused"
