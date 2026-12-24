"""Test helpers for writing synthetic capture.pccap + capture.json pairs."""
from __future__ import annotations

import json
import struct
from pathlib import Path

from perfcattle.gpu.schema import (
    CAPTURE_API_CODES,
    CAPTURE_BINARY_FILENAME,
    CAPTURE_BINARY_MAGIC,
    CAPTURE_SIDECAR_FILENAME,
    RECORD_TYPE_END,
    RECORD_TYPE_EVENT,
    RECORD_TYPE_RESOURCE,
    RECORD_TYPE_WARNING,
)


def encode_capture_binary(
    document,
    *,
    api_code=None,
    format_version=None,
    end_complete=None,
    omit_end=False,
    truncate=None,
    trailing=b"",
):
    """Encode a document as a v1 ``capture.pccap`` byte string.

    Optional keyword arguments intentionally produce corrupt variants for
    negative tests (stale/truncated captures, mismatched sidecars).
    """
    api = document.get("api")
    if api_code is None:
        api_code = CAPTURE_API_CODES.get(api, 1)
    if format_version is None:
        format_version = document.get("format_version", 1)
    payload = bytearray(CAPTURE_BINARY_MAGIC)
    payload.extend(struct.pack("<II", int(format_version), int(api_code)))

    def append_record(record_type, body):
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        payload.extend(struct.pack("<II", record_type, len(encoded)))
        payload.extend(encoded)

    for resource in document.get("resources") or []:
        append_record(RECORD_TYPE_RESOURCE, resource)
    for event in document.get("events") or []:
        append_record(RECORD_TYPE_EVENT, event)
    for warning in document.get("warnings") or []:
        append_record(RECORD_TYPE_WARNING, {"message": warning})
    if not omit_end:
        complete = (
            document.get("complete", False)
            if end_complete is None
            else end_complete
        )
        append_record(RECORD_TYPE_END, {"complete": bool(complete)})
    data = bytes(payload) + bytes(trailing or b"")
    if truncate is not None:
        data = data[: max(0, len(data) - int(truncate))]
    return data


def write_capture_files(
    directory: Path,
    document,
    *,
    binary=True,
    binary_bytes=None,
    replay=None,
    sidecar=True,
):
    """Write capture files into ``directory`` and return the directory."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if binary:
        if binary_bytes is None:
            binary_bytes = encode_capture_binary(document)
        (directory / CAPTURE_BINARY_FILENAME).write_bytes(binary_bytes)
    if sidecar:
        (directory / CAPTURE_SIDECAR_FILENAME).write_text(
            json.dumps(document, indent=2), encoding="utf-8"
        )
    if replay is not None:
        (directory / "replay.json").write_text(
            json.dumps({**document, "replay": replay}, indent=2),
            encoding="utf-8",
        )
    return directory
