# -*- encoding: utf-8 -*-
"""Schema v1 validation and summary helpers for PerfCattle GPU captures.

The document shape matches ``native/gpu_engine/capture/capture_schema.h`` and
the ``capture.json`` sidecar written by ``CaptureWriter::finish()``:

    {
      "format": "perfcattle-gpu-capture",
      "format_version": 1,
      "api": "d3d11",
      "adapter": {"vendor_id": 0, "device_id": 0, "description": ""},
      "frame": {"index": 0, "begin_ns": 0, "end_ns": 0},
      "resources": [],
      "events": [],
      "warnings": [],
      "complete": true
    }

Forward compatibility: unknown/extra fields at any level are ignored by
``validate_capture`` and preserved untouched in the document. A capture with
``complete: false`` is structurally valid (it describes a capture state, not a
schema violation); callers that require a finished capture should check the
``complete`` flag themselves (``summarize_capture`` reports it).

Frame ordering (``end_ns < begin_ns``) is likewise not a schema error;
``summarize_capture`` reports ``frame_duration_ns`` as ``None`` when the frame
bounds are not usable.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CAPTURE_FORMAT = "perfcattle-gpu-capture"
CAPTURE_FORMAT_VERSION = 1
SUPPORTED_APIS = ("d3d11", "vulkan", "gles", "d3d12")
CAPTURE_BINARY_FILENAME = "capture.pccap"
CAPTURE_SIDECAR_FILENAME = "capture.json"

UINT32_MAX = 0xFFFFFFFF
UINT64_MAX = 0xFFFFFFFFFFFFFFFF

_REQUIRED_TOP_LEVEL_FIELDS = (
    "format",
    "format_version",
    "api",
    "adapter",
    "frame",
    "resources",
    "events",
    "warnings",
    "complete",
)


class CaptureSchemaError(ValueError):
    """Raised when a GPU capture document violates the schema."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_int(
    obj: dict,
    key: str,
    path: str,
    errors: list[str],
    *,
    required: bool = True,
    minimum: int = 0,
    maximum: int = UINT64_MAX,
) -> None:
    if key not in obj:
        if required:
            errors.append(f"missing required field: {path}")
        return
    value = obj[key]
    if not _is_int(value):
        errors.append(f"{path} must be an integer, got {type(value).__name__}")
    elif value < minimum:
        errors.append(f"{path} must be >= {minimum}, got {value}")
    elif value > maximum:
        errors.append(f"{path} must be <= {maximum}, got {value}")


def _check_str(
    obj: dict,
    key: str,
    path: str,
    errors: list[str],
    *,
    required: bool = True,
    allow_empty: bool = True,
) -> None:
    if key not in obj:
        if required:
            errors.append(f"missing required field: {path}")
        return
    value = obj[key]
    if not isinstance(value, str):
        errors.append(f"{path} must be a string, got {type(value).__name__}")
    elif not allow_empty and value == "":
        errors.append(f"{path} must not be empty")


def _check_optional_object(
    obj: dict, key: str, path: str, errors: list[str]
) -> None:
    if key in obj and not isinstance(obj[key], dict):
        errors.append(
            f"{path} must be a JSON object, got {type(obj[key]).__name__}"
        )


def _validate_adapter(document: dict, errors: list[str]) -> None:
    if "adapter" not in document:
        return
    adapter = document["adapter"]
    if not isinstance(adapter, dict):
        errors.append(
            f"adapter must be a JSON object, got {type(adapter).__name__}"
        )
        return
    _check_int(
        adapter, "vendor_id", "adapter.vendor_id", errors, maximum=UINT32_MAX
    )
    _check_int(
        adapter, "device_id", "adapter.device_id", errors, maximum=UINT32_MAX
    )
    _check_str(adapter, "description", "adapter.description", errors)


def _validate_frame(document: dict, errors: list[str]) -> None:
    if "frame" not in document:
        return
    frame = document["frame"]
    if not isinstance(frame, dict):
        errors.append(f"frame must be a JSON object, got {type(frame).__name__}")
        return
    _check_int(frame, "index", "frame.index", errors, maximum=UINT32_MAX)
    _check_int(frame, "begin_ns", "frame.begin_ns", errors, maximum=UINT64_MAX)
    _check_int(frame, "end_ns", "frame.end_ns", errors, maximum=UINT64_MAX)


def _validate_resource(resource: Any, index: int, errors: list[str]) -> None:
    prefix = f"resources[{index}]"
    if not isinstance(resource, dict):
        errors.append(f"{prefix} must be a JSON object")
        return
    _check_int(resource, "id", f"{prefix}.id", errors, maximum=UINT32_MAX)
    _check_str(resource, "kind", f"{prefix}.kind", errors, allow_empty=False)
    _check_str(resource, "name", f"{prefix}.name", errors, required=False)
    _check_str(resource, "format", f"{prefix}.format", errors, required=False)
    for key in ("width", "height", "depth", "stride"):
        _check_int(
            resource, key, f"{prefix}.{key}", errors, required=False,
            maximum=UINT32_MAX,
        )
    _check_int(
        resource, "length", f"{prefix}.length", errors, required=False,
        maximum=UINT64_MAX,
    )
    _check_optional_object(resource, "details", f"{prefix}.details", errors)


def _validate_event(event: Any, index: int, errors: list[str]) -> None:
    prefix = f"events[{index}]"
    if not isinstance(event, dict):
        errors.append(f"{prefix} must be a JSON object")
        return
    _check_int(event, "index", f"{prefix}.index", errors, maximum=UINT32_MAX)
    _check_str(event, "kind", f"{prefix}.kind", errors, allow_empty=False)
    _check_int(
        event, "timestamp_ns", f"{prefix}.timestamp_ns", errors,
        maximum=UINT64_MAX,
    )
    _check_str(event, "name", f"{prefix}.name", errors, required=False)
    _check_optional_object(event, "details", f"{prefix}.details", errors)


def validate_capture(document: Any) -> list[str]:
    """Return a list of human-readable schema errors (empty means valid)."""
    if not isinstance(document, dict):
        return [
            f"capture document must be a JSON object, got "
            f"{type(document).__name__}"
        ]

    errors: list[str] = []
    for field in _REQUIRED_TOP_LEVEL_FIELDS:
        if field not in document:
            errors.append(f"missing required field: {field}")

    if "format" in document:
        value = document["format"]
        if not isinstance(value, str):
            errors.append(
                f"format must be a string, got {type(value).__name__}"
            )
        elif value != CAPTURE_FORMAT:
            errors.append(
                f"format must be '{CAPTURE_FORMAT}', got {value!r}"
            )

    if "format_version" in document:
        value = document["format_version"]
        if not _is_int(value):
            errors.append(
                f"format_version must be an integer, got {type(value).__name__}"
            )
        elif value != CAPTURE_FORMAT_VERSION:
            errors.append(
                f"unsupported format_version {value} "
                f"(supported: {CAPTURE_FORMAT_VERSION})"
            )

    if "api" in document:
        value = document["api"]
        if not isinstance(value, str):
            errors.append(f"api must be a string, got {type(value).__name__}")
        elif value not in SUPPORTED_APIS:
            errors.append(
                f"api must be one of {', '.join(SUPPORTED_APIS)}; got {value!r}"
            )

    _validate_adapter(document, errors)
    _validate_frame(document, errors)

    if "resources" in document:
        resources = document["resources"]
        if not isinstance(resources, list):
            errors.append(
                f"resources must be a list, got {type(resources).__name__}"
            )
        else:
            for index, resource in enumerate(resources):
                _validate_resource(resource, index, errors)

    if "events" in document:
        events = document["events"]
        if not isinstance(events, list):
            errors.append(f"events must be a list, got {type(events).__name__}")
        else:
            for index, event in enumerate(events):
                _validate_event(event, index, errors)

    if "warnings" in document:
        warnings = document["warnings"]
        if not isinstance(warnings, list):
            errors.append(
                f"warnings must be a list, got {type(warnings).__name__}"
            )
        else:
            for index, warning in enumerate(warnings):
                if not isinstance(warning, str):
                    errors.append(
                        f"warnings[{index}] must be a string, got "
                        f"{type(warning).__name__}"
                    )

    if "complete" in document and not isinstance(document["complete"], bool):
        errors.append(
            f"complete must be a boolean, got "
            f"{type(document['complete']).__name__}"
        )

    return errors


def require_valid_capture(document: Any) -> None:
    """Raise CaptureSchemaError if ``validate_capture(document)`` is non-empty."""
    errors = validate_capture(document)
    if errors:
        raise CaptureSchemaError(
            "invalid GPU capture document: " + "; ".join(errors)
        )


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-standard JSON constant not allowed: {value}")


def load_capture_json(path) -> dict:
    """Load the capture JSON sidecar from a file or capture directory.

    If ``path`` is a directory, ``<path>/capture.json`` is read. Invalid JSON,
    non-standard constants, non-UTF-8 data, non-object documents, and read
    errors raise CaptureSchemaError. A missing file raises FileNotFoundError.
    """
    resolved = Path(path)
    if resolved.is_dir():
        resolved = resolved / CAPTURE_SIDECAR_FILENAME

    try:
        raw = resolved.read_bytes()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise CaptureSchemaError(
            f"failed to read capture JSON '{resolved}': {exc}"
        ) from exc

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CaptureSchemaError(
            f"capture JSON '{resolved}' is not valid UTF-8: {exc}"
        ) from exc

    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except ValueError as exc:
        raise CaptureSchemaError(
            f"invalid capture JSON in '{resolved}': {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise CaptureSchemaError(
            f"capture JSON in '{resolved}' must be a JSON object, got "
            f"{type(data).__name__}"
        )
    return data


def _count_by_kind(items: list, key: str = "kind") -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        if isinstance(item, dict):
            kind = item.get(key)
            if isinstance(kind, str):
                counts[kind] = counts.get(kind, 0) + 1
    return counts


def summarize_capture(document: Any) -> dict:
    """Return counts and frame metadata for a capture document."""
    if not isinstance(document, dict):
        raise CaptureSchemaError(
            f"capture document must be a JSON object, got "
            f"{type(document).__name__}"
        )

    resources = document.get("resources")
    if not isinstance(resources, list):
        resources = []
    events = document.get("events")
    if not isinstance(events, list):
        events = []
    warnings = document.get("warnings")
    if not isinstance(warnings, list):
        warnings = []

    event_counts = _count_by_kind(events)
    resource_counts = _count_by_kind(resources)

    frame = document.get("frame")
    frame_index: Any = None
    frame_duration_ns: Any = None
    if isinstance(frame, dict):
        index = frame.get("index")
        if _is_int(index) and index >= 0:
            frame_index = index
        begin_ns = frame.get("begin_ns")
        end_ns = frame.get("end_ns")
        if (
            _is_int(begin_ns)
            and _is_int(end_ns)
            and begin_ns >= 0
            and end_ns >= begin_ns
        ):
            frame_duration_ns = end_ns - begin_ns

    return {
        "format": document.get("format"),
        "format_version": document.get("format_version"),
        "api": document.get("api"),
        "complete": document.get("complete") is True,
        "frame_index": frame_index,
        "frame_duration_ns": frame_duration_ns,
        "event_count": len(events),
        "event_counts": event_counts,
        "draw_count": event_counts.get("draw", 0),
        "dispatch_count": event_counts.get("dispatch", 0),
        "resource_count": len(resources),
        "resource_counts": resource_counts,
        "warning_count": len(warnings),
    }
