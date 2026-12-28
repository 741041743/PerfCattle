# -*- coding: utf-8 -*-
"""Tests for strict unified frame archive, listing and loading."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from perfcattle.report.unified_frames import (
    archive_unified_frame,
    list_unified_captures,
    list_unified_report_captures,
    load_unified_frame,
    write_failure_diagnostics,
)
from perfcattle.unity.unified_capture import (
    UnifiedCaptureError,
    validate_frame_debugger_document,
    validate_gpu_capture_document,
)
from tests.gpu_capture_helpers import write_capture_files


def _frame_document():
    return {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "frame_hash": 424242,
        "event_count": 1,
        "detail_count": 1,
        "details_complete": True,
        "events": [
            {
                "index": 0,
                "name": "Draw Mesh",
                "type_name": "Draw",
                "detail": {"type": "draw"},
            }
        ],
        "preview": {"file": "unified_frame_tok.screenshot.png", "width": 2, "height": 2},
    }


def _gpu_document():
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "vulkan",
        "adapter": {"vendor_id": 0, "device_id": 0, "description": "Adreno"},
        "frame": {"index": 7, "begin_ns": 1000, "end_ns": 4000},
        "resources": [{"id": 1, "kind": "buffer", "name": "buf"}],
        "events": [
            {"index": 0, "kind": "draw", "name": "vkCmdDraw", "timestamp_ns": 2000, "details": {}},
            {"index": 1, "kind": "present", "name": "QueuePresentKHR", "timestamp_ns": 4000, "details": {}},
        ],
        "warnings": [],
        "complete": True,
    }


def _make_sources(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    raw = staging / "unified_frame_tok.frame-debugger.raw"
    raw.write_bytes(b"raw")
    doc = _frame_document()
    js = staging / "unified_frame_tok.frame-debugger.json"
    js.write_text(json.dumps(doc), encoding="utf-8")
    shot = staging / "unified_frame_tok.screenshot.png"
    shot.write_bytes(b"png")

    scene = tmp_path / "report" / "scene1"
    gpu_dir = scene / "gpu" / "unified_frame_tok"
    gpu_doc = _gpu_document()
    write_capture_files(gpu_dir, gpu_doc, replay={"supported": False})

    unity_result = {
        "status": 1,
        "file": str(raw),
        "json_file": str(js),
        "assets": [{"name": shot.name, "size": 3}],
    }
    gpu_entry = {"name": "unified_frame_tok"}
    sync = {
        "mode": "strict_single_step",
        "status": "exact",
        "helper": {"available": True, "paused": True, "step_count": 1, "step_confirmed": True},
        "unity": validate_frame_debugger_document(doc),
        "gpu": validate_gpu_capture_document(gpu_doc),
    }
    return scene, unity_result, gpu_entry, sync


def test_archive_list_load_unified_frame(tmp_path):
    scene, unity_result, gpu_entry, sync = _make_sources(tmp_path)

    entry = archive_unified_frame(
        scene,
        capture_token="tok",
        unity_result=unity_result,
        gpu_entry=gpu_entry,
        sync=sync,
        api="vulkan",
        package="com.example.game",
        device="serial-1",
        created_at="2026-12-28T10:00:00",
    )

    assert entry["name"] == "unified_frame_tok.json"
    assert entry["complete"] is True
    index_path = scene / "unified" / "unified_frame_tok.json"
    assert index_path.is_file()
    assert (scene / "unity" / "unified_frame_tok.frame-debugger.raw").is_file()
    assert (scene / "unity" / "unified_frame_tok.frame-debugger.json").is_file()
    assert (scene / "unity" / "unified_frame_tok.screenshot.png").is_file()

    index = json.loads(index_path.read_text(encoding="utf-8"))
    assert index["format"] == "perfcattle-unified-frame"
    assert index["sync"]["status"] == "exact"
    assert index["unity"]["json"] == "unity/unified_frame_tok.frame-debugger.json"
    assert index["unity"]["raw"] == "unity/unified_frame_tok.frame-debugger.raw"
    assert index["unity"]["screenshot"] == "unity/unified_frame_tok.screenshot.png"
    assert index["gpu"]["capture_json"] == "gpu/unified_frame_tok/capture.json"
    assert index["gpu"]["capture_binary"] == "gpu/unified_frame_tok/capture.pccap"
    assert index["gpu"]["replay"] == "gpu/unified_frame_tok/replay.json"

    listed = list_unified_report_captures(scene)
    assert [item["name"] for item in listed] == ["unified_frame_tok.json"]
    assert listed[0]["kind"] == "unified"
    assert listed[0]["frame_hash"] == 424242
    assert listed[0]["gpu_frame_index"] == 7

    loaded = load_unified_frame(scene, "unified_frame_tok.json")
    assert loaded["capture_token"] == "tok"

    rows = list_unified_captures(tmp_path / "report")
    assert len(rows) == 1
    assert rows[0]["scene"] == "scene1"
    assert rows[0]["name"] == "unified_frame_tok.json"


def test_archive_rejects_missing_unity_asset_without_writing_index(tmp_path):
    scene, unity_result, gpu_entry, sync = _make_sources(tmp_path)
    Path(unity_result["file"]).unlink()

    with pytest.raises(UnifiedCaptureError) as excinfo:
        archive_unified_frame(
            scene,
            capture_token="tok",
            unity_result=unity_result,
            gpu_entry=gpu_entry,
            sync=sync,
            api="vulkan",
            package="com.example.game",
            device="serial-1",
        )

    assert excinfo.value.code == "unified_asset_missing"
    assert not (scene / "unified" / "unified_frame_tok.json").exists()


def test_archive_rejects_missing_gpu_artifact(tmp_path):
    scene, unity_result, gpu_entry, sync = _make_sources(tmp_path)
    (scene / "gpu" / "unified_frame_tok" / "capture.pccap").unlink()

    with pytest.raises(UnifiedCaptureError) as excinfo:
        archive_unified_frame(
            scene,
            capture_token="tok",
            unity_result=unity_result,
            gpu_entry=gpu_entry,
            sync=sync,
            api="vulkan",
            package="com.example.game",
            device="serial-1",
        )

    assert excinfo.value.code == "unified_asset_missing"


def test_load_rejects_traversal_and_corrupt_sync(tmp_path):
    scene, unity_result, gpu_entry, sync = _make_sources(tmp_path)
    archive_unified_frame(
        scene,
        capture_token="tok",
        unity_result=unity_result,
        gpu_entry=gpu_entry,
        sync=sync,
        api="vulkan",
        package="com.example.game",
        device="serial-1",
    )

    with pytest.raises(UnifiedCaptureError):
        load_unified_frame(scene, "../evil.json")

    index_path = scene / "unified" / "unified_frame_tok.json"
    document = json.loads(index_path.read_text(encoding="utf-8"))
    document["sync"]["status"] = "bogus"
    index_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(UnifiedCaptureError) as excinfo:
        load_unified_frame(scene, "unified_frame_tok.json")
    assert excinfo.value.code == "unified_index_invalid"
    assert list_unified_report_captures(scene) == []


def test_archive_and_load_unverified_normal_unified_frame(tmp_path):
    scene, unity_result, gpu_entry, sync = _make_sources(tmp_path)
    incomplete = _frame_document()
    incomplete.update({"details_complete": False, "detail_count": 0})
    # Incomplete normal-mode FrameDebugger document is allowed.
    Path(unity_result["json_file"]).write_text(
        json.dumps(incomplete), encoding="utf-8"
    )
    normal_sync = {
        "mode": "normal_trigger_window",
        "status": "unverified",
        "reason": "PerfCattle Helper unavailable; same-frame identity is not proven",
        "helper": {
            "available": False,
            "paused": False,
            "step_count": 0,
            "step_confirmed": False,
        },
        "unity": {
            "frame_hash": 424242,
            "event_count": 1,
            "detail_count": 0,
            "details_complete": False,
        },
        "gpu": sync["gpu"],
    }

    entry = archive_unified_frame(
        scene,
        capture_token="tok_normal",
        unity_result=unity_result,
        gpu_entry=gpu_entry,
        sync=normal_sync,
        api="vulkan",
        package="com.example.game",
        device="serial-1",
    )

    index = json.loads(
        (scene / "unified" / entry["name"]).read_text(encoding="utf-8")
    )
    assert index["sync"]["mode"] == "normal_trigger_window"
    assert index["sync"]["status"] == "unverified"
    assert index["sync"]["reason"] == normal_sync["reason"]
    listed = list_unified_report_captures(scene)
    assert len(listed) == 1
    assert listed[0]["sync_status"] == "unverified"
    assert listed[0]["mode"] == "normal_trigger_window"
    loaded = load_unified_frame(scene, entry["name"])
    assert loaded["sync"]["status"] == "unverified"


def test_load_rejects_missing_referenced_artifact(tmp_path):
    scene, unity_result, gpu_entry, sync = _make_sources(tmp_path)
    archive_unified_frame(
        scene,
        capture_token="tok",
        unity_result=unity_result,
        gpu_entry=gpu_entry,
        sync=sync,
        api="vulkan",
        package="com.example.game",
        device="serial-1",
    )
    (scene / "gpu" / "unified_frame_tok" / "capture.pccap").unlink()

    with pytest.raises(UnifiedCaptureError) as excinfo:
        load_unified_frame(scene, "unified_frame_tok.json")
    assert excinfo.value.code == "unified_asset_missing"


def test_failure_diagnostics_are_not_listed_as_unified(tmp_path):
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    path = write_failure_diagnostics(
        report_dir,
        "bad/token",
        {"code": "gpu_frame_not_single", "stage": "validate_gpu", "message": "multiple frames"},
    )
    saved = Path(path)
    assert saved.is_file()
    assert saved.parent.parent.name == "unified_failures"
    payload = json.loads(saved.read_text(encoding="utf-8"))
    assert payload["code"] == "gpu_frame_not_single"
    assert list_unified_captures(report_dir) == []
