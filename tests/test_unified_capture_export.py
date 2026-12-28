# -*- coding: utf-8 -*-
"""Report export includes strict unified frame artifacts."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

from perfcattle.report.manager import ReportStore
from perfcattle.report.package_export import ReportPackageExporter
from perfcattle.report.unified_frames import archive_unified_frame
from perfcattle.unity.unified_capture import (
    validate_frame_debugger_document,
    validate_gpu_capture_document,
)
from tests.gpu_capture_helpers import write_capture_files
from tests.test_compare_export import _write_report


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


def _add_unified(scene_dir, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    raw = staging / "unified_frame_tok.frame-debugger.raw"
    raw.write_bytes(b"raw")
    doc = _frame_document()
    js = staging / "unified_frame_tok.frame-debugger.json"
    js.write_text(json.dumps(doc), encoding="utf-8")
    shot = staging / "unified_frame_tok.screenshot.png"
    shot.write_bytes(b"png")
    gpu_doc = _gpu_document()
    write_capture_files(
        scene_dir / "gpu" / "unified_frame_tok",
        gpu_doc,
        replay={"supported": False},
    )
    sync = {
        "mode": "strict_single_step",
        "status": "exact",
        "helper": {"available": True, "paused": True, "step_count": 1, "step_confirmed": True},
        "unity": validate_frame_debugger_document(doc),
        "gpu": validate_gpu_capture_document(gpu_doc),
    }
    archive_unified_frame(
        scene_dir,
        capture_token="tok",
        unity_result={
            "status": 1,
            "file": str(raw),
            "json_file": str(js),
            "assets": [{"name": shot.name, "size": 3}],
        },
        gpu_entry={"name": "unified_frame_tok"},
        sync=sync,
        api="vulkan",
        package="com.example.game",
        device="serial-1",
        created_at="2026-12-28T10:00:00",
    )


def test_export_zip_contains_unified_index_and_assets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report").mkdir()
    store = ReportStore()
    report_dir = tmp_path / "report"
    scene_dir = _write_report(
        report_dir, "unified_scene", platform="Android", model="unity", unity_stats=False
    )
    _add_unified(scene_dir, tmp_path)

    exporter = ReportPackageExporter(log_io=store)
    result = exporter.export("Android", "unified_scene")

    assert result["package"] is True
    assert result["unified_files"] == ["unified/unified_frame_tok.json"]
    root = "unified_scene_export/"
    with zipfile.ZipFile(result["path"]) as bundle:
        names = set(bundle.namelist())
        expected = {
            "unified/unified_frame_tok.json",
            "unity/unified_frame_tok.frame-debugger.raw",
            "unity/unified_frame_tok.frame-debugger.json",
            "unity/unified_frame_tok.screenshot.png",
            "gpu/unified_frame_tok/capture.json",
            "gpu/unified_frame_tok/capture.pccap",
            "gpu/unified_frame_tok/replay.json",
        }
        for relative in expected:
            assert root + relative in names, relative
        manifest = json.loads(bundle.read(root + "manifest.json").decode("utf-8"))
        paths = {entry["path"] for entry in manifest["files"]}
        for relative in expected:
            assert root + relative in paths, relative
        readme = bundle.read(root + "EXPORT_README.txt").decode("utf-8")
        assert "严格综合帧索引" in readme
        assert "unified/unified_frame_tok.json" in readme
