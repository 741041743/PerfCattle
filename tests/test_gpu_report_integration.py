# -*- encoding: utf-8 -*-
"""Integration tests for the exported D3D11 capture/replay JSON document.

The fixture ``tests/fixtures/gpu_d3d11_expected.json`` is produced
deterministically by the native exporter from a synthetic capture (7
resources, 4 events clear/draw/dispatch/present, frame 1000..13345 ns).
Regenerate it with:

    cmake --build native/build
    PERFCATTLE_FIXTURE_DIR=tests/fixtures \\
      native/build/test_replay.exe --gtest_filter=*GeneratesExpectedFixture*

The exported file keeps every schema v1 capture field at top level (so
``validate_capture`` accepts it) and adds a top-level ``replay`` object:

    "replay": {
      "supported": false,
      "summary": {
        "api": "d3d11",
        "complete": true,
        "event_count": 4,
        "events_by_kind": {"clear": 1, "dispatch": 1, "draw": 1, "present": 1},
        "resource_count": 7,
        "resources_by_kind": {
          "buffer": 2, "rtv": 1, "shader": 2, "swapchain": 1, "texture2d": 1
        },
        "draw_calls": 1,
        "dispatches": 1,
        "frame_duration_ns": 12345,
        "warning_count": 0
      },
      "unsupported": ["gpu_command_replay", "render_target_thumbnail_readback"],
      "warnings": [
        "D3D11 GPU command replay is not supported for capture format v1; "
        "exporting captured events and resources only"
      ],
      "thumbnail": null
    }
"""

from __future__ import annotations

import copy
import json
import struct
import subprocess
from pathlib import Path

import pytest

from perfcattle.gpu.schema import (
    CAPTURE_BINARY_FILENAME,
    CAPTURE_SIDECAR_FILENAME,
    load_capture_json,
    summarize_capture,
    validate_capture,
)

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "gpu_d3d11_expected.json"
NATIVE_CLI = (
    Path(__file__).resolve().parent.parent / "native" / "build" / "gpu_replay.exe"
)
UNSUPPORTED_REPLAY_WARNING = (
    "D3D11 GPU command replay is not supported for capture format v1; "
    "exporting captured events and resources only"
)


def _load_fixture() -> dict:
    return load_capture_json(FIXTURE_PATH)


def test_fixture_validates_and_summary_matches_replay():
    doc = _load_fixture()
    assert validate_capture(doc) == []

    summary = summarize_capture(doc)
    replay = doc["replay"]

    assert replay["supported"] is False
    replay_summary = replay["summary"]
    assert replay_summary["api"] == summary["api"] == "d3d11"
    assert replay_summary["complete"] is summary["complete"] is True
    assert replay_summary["event_count"] == summary["event_count"] == 4
    assert replay_summary["events_by_kind"] == summary["event_counts"] == {
        "clear": 1,
        "dispatch": 1,
        "draw": 1,
        "present": 1,
    }
    assert replay_summary["resource_count"] == summary["resource_count"] == 7
    assert replay_summary["resources_by_kind"] == summary["resource_counts"] == {
        "buffer": 2,
        "rtv": 1,
        "shader": 2,
        "swapchain": 1,
        "texture2d": 1,
    }
    assert replay_summary["draw_calls"] == summary["draw_count"] == 1
    assert replay_summary["dispatches"] == summary["dispatch_count"] == 1
    assert replay_summary["frame_duration_ns"] == summary["frame_duration_ns"] == 12345
    assert replay_summary["warning_count"] == summary["warning_count"] == 0

    assert doc["warnings"] == []
    assert doc["complete"] is True
    assert doc["format"] == "perfcattle-gpu-capture"
    assert doc["format_version"] == 1
    assert doc["adapter"] == {
        "vendor_id": 0x10DE,
        "device_id": 0x2484,
        "description": "Synthetic GPU",
    }
    assert doc["frame"] == {"index": 7, "begin_ns": 1000, "end_ns": 13345}


def test_fixture_replay_contract_declares_unsupported_replay():
    replay = _load_fixture()["replay"]

    assert isinstance(replay["warnings"], list)
    assert replay["warnings"]
    assert UNSUPPORTED_REPLAY_WARNING in replay["warnings"]
    assert isinstance(replay["unsupported"], list)
    assert "gpu_command_replay" in replay["unsupported"]
    assert "render_target_thumbnail_readback" in replay["unsupported"]
    assert "thumbnail" in replay
    assert replay["thumbnail"] is None


def test_unknown_extra_replay_fields_are_tolerated():
    doc = copy.deepcopy(_load_fixture())
    doc["replay"]["future_field"] = {"nested": [1, 2, 3]}
    doc["replay"]["summary"]["future_count"] = 42
    doc["future_top_level"] = {"anything": True}

    assert validate_capture(doc) == []
    summary = summarize_capture(doc)
    assert summary["event_count"] == 4
    assert summary["resource_count"] == 7


def _write_synthetic_capture_dir(directory: Path) -> None:
    """Write a capture.pccap + capture.json pair matching the fixture."""
    doc = copy.deepcopy(_load_fixture())
    doc.pop("replay", None)
    directory.mkdir(parents=True, exist_ok=True)

    payload = bytearray(b"PCGPUCAP")
    payload += struct.pack("<II", 1, 1)  # format version, api code d3d11

    def append_record(record_type: int, body: dict) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        payload.extend(struct.pack("<II", record_type, len(encoded)))
        payload.extend(encoded)

    for resource in doc["resources"]:
        append_record(1, resource)
    for event in doc["events"]:
        append_record(2, event)
    for warning in doc["warnings"]:
        append_record(3, {"message": warning})
    append_record(4, {"complete": doc["complete"]})

    (directory / CAPTURE_BINARY_FILENAME).write_bytes(bytes(payload))
    (directory / CAPTURE_SIDECAR_FILENAME).write_text(
        json.dumps(doc, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.skipif(
    not NATIVE_CLI.exists(), reason="native gpu_replay.exe is not built"
)
def test_native_cli_export_matches_fixture_contract(tmp_path):
    """Environment-dependent end-to-end check; skipped without a native build."""
    capture_dir = tmp_path / "capture"
    _write_synthetic_capture_dir(capture_dir)
    out_path = tmp_path / "exported" / "gpu_d3d11_expected.json"

    completed = subprocess.run(
        [str(NATIVE_CLI), "--input", str(capture_dir), "--json", str(out_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""

    stdout = json.loads(completed.stdout)
    assert stdout["json"] == str(out_path)
    assert stdout["complete"] is True
    assert stdout["events"] == 4
    assert stdout["replay_supported"] is False

    exported = load_capture_json(out_path)
    assert validate_capture(exported) == []
    fixture = _load_fixture()
    assert exported["replay"]["summary"] == fixture["replay"]["summary"]
    assert exported["replay"]["supported"] is False
    assert exported["replay"]["warnings"]
    assert exported["replay"]["thumbnail"] is None
    assert exported["replay"]["unsupported"] == fixture["replay"]["unsupported"]
    assert summarize_capture(exported)["draw_count"] == 1
