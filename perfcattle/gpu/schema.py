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
      "complete": true,
      "thumbnail": {"file": "thumbnail.rgba", "width": 480, "height": 270,
                    "format": "rgba8"}
    }

``thumbnail`` is optional (old captures omit it). Raw RGBA8 files are stored
top-down, 4 bytes per pixel; archived captures convert them to ``thumbnail.png``
and update ``format`` to ``"png"``.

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
import struct
from pathlib import Path
from typing import Any

from perfcattle.gpu.analysis import capture_draw_analysis

CAPTURE_FORMAT = "perfcattle-gpu-capture"
CAPTURE_FORMAT_VERSION = 1
SUPPORTED_APIS = ("d3d11", "vulkan", "gles", "d3d12")
CAPTURE_BINARY_FILENAME = "capture.pccap"
CAPTURE_SIDECAR_FILENAME = "capture.json"
CAPTURE_BINARY_MAGIC = b"PCGPUCAP"
CAPTURE_BINARY_HEADER_SIZE = 16
CAPTURE_API_CODES = {"d3d11": 1, "vulkan": 2, "gles": 3, "d3d12": 4}
CAPTURE_API_NAMES = {code: name for name, code in CAPTURE_API_CODES.items()}
THUMBNAIL_RGBA_FILENAME = "thumbnail.rgba"
THUMBNAIL_PNG_FILENAME = "thumbnail.png"
THUMBNAIL_FILENAMES = (THUMBNAIL_RGBA_FILENAME, THUMBNAIL_PNG_FILENAME)
THUMBNAIL_FORMATS = ("rgba8", "png")
THUMBNAIL_MAX_WIDTH = 480
RECORD_TYPE_RESOURCE = 1
RECORD_TYPE_EVENT = 2
RECORD_TYPE_WARNING = 3
RECORD_TYPE_END = 4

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


def _validate_thumbnail(document: dict, errors: list[str]) -> None:
    if "thumbnail" not in document:
        return
    thumbnail = document["thumbnail"]
    if thumbnail is None:
        # Tolerate an explicit null as "no thumbnail" for forward compatibility.
        return
    if not isinstance(thumbnail, dict):
        errors.append(
            f"thumbnail must be a JSON object, got {type(thumbnail).__name__}"
        )
        return
    _check_str(thumbnail, "file", "thumbnail.file", errors, allow_empty=False)
    _check_int(
        thumbnail, "width", "thumbnail.width", errors, minimum=1,
        maximum=UINT32_MAX,
    )
    _check_int(
        thumbnail, "height", "thumbnail.height", errors, minimum=1,
        maximum=UINT32_MAX,
    )
    _check_str(
        thumbnail, "format", "thumbnail.format", errors, allow_empty=False
    )
    fmt = thumbnail.get("format")
    if isinstance(fmt, str) and fmt and fmt not in THUMBNAIL_FORMATS:
        errors.append(
            "thumbnail.format must be one of {}; got {!r}".format(
                ", ".join(THUMBNAIL_FORMATS), fmt
            )
        )


def capture_thumbnail_info(document: Any) -> dict | None:
    """Return normalized thumbnail metadata for ``document`` or ``None``.

    Only the schema fields (file/width/height/format) are returned; unknown
    extra fields are ignored. Malformed or absent metadata returns ``None``.
    """
    if not isinstance(document, dict):
        return None
    thumbnail = document.get("thumbnail")
    if not isinstance(thumbnail, dict):
        return None
    file_name = thumbnail.get("file")
    width = thumbnail.get("width")
    height = thumbnail.get("height")
    fmt = thumbnail.get("format")
    if not isinstance(file_name, str) or not file_name:
        return None
    if not _is_int(width) or width <= 0 or width > UINT32_MAX:
        return None
    if not _is_int(height) or height <= 0 or height > UINT32_MAX:
        return None
    if not isinstance(fmt, str) or fmt not in THUMBNAIL_FORMATS:
        return None
    return {
        "file": file_name,
        "width": width,
        "height": height,
        "format": fmt,
    }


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
    _validate_thumbnail(document, errors)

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
    thumbnail_info = capture_thumbnail_info(document)
    draw_analysis = capture_draw_analysis(events, resources)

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
        "has_thumbnail": thumbnail_info is not None,
        "thumbnail": thumbnail_info,
        **draw_analysis,
    }


# ---------------------------------------------------------------------------
# Binary capture (capture.pccap) validation
# ---------------------------------------------------------------------------

def parse_capture_binary(data) -> dict:
    """Parse and validate a ``capture.pccap`` byte buffer.

    Returns a dictionary with ``errors`` (empty means the framing is valid),
    ``warnings`` (forward-compatibility skips), the header ``api`` /
    ``format_version``, and ``complete`` (true only when the framing is valid
    and a complete end record is present). Never raises for malformed data.
    """
    info = {
        "valid": False,
        "format_version": None,
        "api": None,
        "complete": False,
        "saw_end": False,
        "end_complete": None,
        "record_count": 0,
        "errors": [],
        "warnings": [],
    }
    errors = info["errors"]
    if not isinstance(data, (bytes, bytearray)):
        errors.append(
            "capture binary must be bytes, got {}".format(type(data).__name__)
        )
        return info
    raw = bytes(data)
    if len(raw) < len(CAPTURE_BINARY_MAGIC):
        errors.append(
            "capture binary header is truncated ({} of 16 bytes)".format(len(raw))
        )
        return info
    if not raw.startswith(CAPTURE_BINARY_MAGIC):
        errors.append("invalid capture binary magic (expected PCGPUCAP)")
        return info
    if len(raw) < CAPTURE_BINARY_HEADER_SIZE:
        errors.append(
            "capture binary header is truncated ({} of 16 bytes)".format(len(raw))
        )
        return info
    version, api_code = struct.unpack_from(
        "<II", raw, len(CAPTURE_BINARY_MAGIC)
    )
    info["format_version"] = version
    if version != CAPTURE_FORMAT_VERSION:
        errors.append(
            "unsupported capture binary format version {} (supported: {})".format(
                version, CAPTURE_FORMAT_VERSION
            )
        )
    api_name = CAPTURE_API_NAMES.get(api_code)
    if api_name is None:
        errors.append("unsupported capture binary api code {}".format(api_code))
    info["api"] = api_name

    offset = CAPTURE_BINARY_HEADER_SIZE
    total = len(raw)
    while True:
        if offset >= total:
            errors.append(
                "capture binary ends without an end record (offset {})".format(
                    offset
                )
            )
            break
        if total - offset < 8:
            errors.append(
                "capture binary record header is truncated at offset {} "
                "({} bytes available)".format(offset, total - offset)
            )
            break
        record_type, payload_length = struct.unpack_from("<II", raw, offset)
        record_offset = offset
        offset += 8
        available = total - offset
        if payload_length > available:
            errors.append(
                "capture binary record payload is truncated at offset {} "
                "(type {}, needs {} bytes, {} available)".format(
                    record_offset, record_type, payload_length, available
                )
            )
            break
        payload = raw[offset : offset + payload_length]
        offset += payload_length
        if record_type == RECORD_TYPE_END:
            info["saw_end"] = True
            end_complete = None
            try:
                decoded = json.loads(
                    payload.decode("utf-8"), parse_constant=_reject_constant
                )
            except (UnicodeDecodeError, ValueError):
                decoded = None
            if (
                isinstance(decoded, dict)
                and isinstance(decoded.get("complete"), bool)
            ):
                end_complete = decoded["complete"]
                info["end_complete"] = end_complete
            else:
                errors.append(
                    "invalid end record at offset {}".format(record_offset)
                )
            if offset < total:
                errors.append(
                    "capture binary has trailing data after the end record "
                    "at offset {}".format(offset)
                )
            break
        info["record_count"] += 1
        if record_type in (
            RECORD_TYPE_RESOURCE,
            RECORD_TYPE_EVENT,
            RECORD_TYPE_WARNING,
        ):
            try:
                record = json.loads(
                    payload.decode("utf-8"), parse_constant=_reject_constant
                )
            except (UnicodeDecodeError, ValueError):
                record = None
            if not isinstance(record, dict):
                errors.append(
                    "record at offset {} (type {}) does not contain a JSON "
                    "object".format(record_offset, record_type)
                )
                continue
            if record_type == RECORD_TYPE_WARNING and not isinstance(
                record.get("message"), str
            ):
                errors.append(
                    "invalid warning record at offset {}".format(record_offset)
                )
        else:
            info["warnings"].append(
                "skipped unknown record type {} at offset {}".format(
                    record_type, record_offset
                )
            )
    info["valid"] = not errors
    info["complete"] = (
        info["valid"] and info["saw_end"] and info["end_complete"] is True
    )
    return info


def read_capture_binary(path) -> dict:
    """Validate ``capture.pccap`` at ``path`` (file or capture directory)."""
    resolved = Path(path)
    if resolved.is_dir():
        resolved = resolved / CAPTURE_BINARY_FILENAME
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        return {
            "valid": False,
            "format_version": None,
            "api": None,
            "complete": False,
            "saw_end": False,
            "end_complete": None,
            "record_count": 0,
            "errors": [
                "capture binary is missing or unreadable '{}': {}".format(
                    resolved, exc
                )
            ],
            "warnings": [],
            "path": str(resolved),
        }
    info = parse_capture_binary(raw)
    info["path"] = str(resolved)
    return info


def validate_capture_pair(
    binary_info: dict,
    document,
    *,
    expected_api=None,
) -> list[str]:
    """Validate an already-parsed binary info dict against a sidecar document."""
    errors: list[str] = []
    if not isinstance(document, dict):
        return ["capture sidecar must be a JSON object"]
    errors.extend(validate_capture(document))
    if expected_api is not None and document.get("api") != expected_api:
        errors.append(
            "capture sidecar api {!r} does not match expected api {!r}".format(
                document.get("api"), expected_api
            )
        )
    if not isinstance(binary_info, dict):
        errors.append("capture binary info must be a dictionary")
        return errors
    for error in binary_info.get("errors") or []:
        errors.append("capture binary: {}".format(error))
    if binary_info.get("valid"):
        if binary_info.get("format_version") != document.get("format_version"):
            errors.append(
                "capture binary format_version {!r} does not match sidecar "
                "format_version {!r}".format(
                    binary_info.get("format_version"),
                    document.get("format_version"),
                )
            )
        if binary_info.get("api") != document.get("api"):
            errors.append(
                "capture binary api {!r} does not match sidecar api {!r}".format(
                    binary_info.get("api"), document.get("api")
                )
            )
        sidecar_complete = document.get("complete") is True
        binary_complete = binary_info.get("complete") is True
        if sidecar_complete and not binary_complete:
            errors.append(
                "capture sidecar reports complete=true but capture binary "
                "does not contain a complete end record"
            )
        elif not sidecar_complete and binary_complete:
            errors.append(
                "capture binary end record reports complete=true but capture "
                "sidecar reports complete=false"
            )
    deduped = []
    for error in errors:
        if error not in deduped:
            deduped.append(error)
    return deduped


def validate_capture_files(
    directory,
    document=None,
    *,
    expected_api=None,
    require_sidecar=True,
) -> list[str]:
    """Validate a capture directory's binary + JSON sidecar consistency.

    Returns a list of human-readable errors (empty means the pair is valid).
    An incomplete capture (``complete: false`` and/or a matching incomplete
    end record) is structurally valid; callers check ``document['complete']``
    to decide whether it can be treated as a finished capture.
    """
    root = Path(directory)
    if not root.is_dir():
        return ["capture directory not found: {}".format(root)]
    if document is None:
        try:
            document = load_capture_json(root)
        except FileNotFoundError:
            return ["capture sidecar missing: {}".format(
                root / CAPTURE_SIDECAR_FILENAME
            )]
        except (CaptureSchemaError, OSError, ValueError) as exc:
            return ["failed to load capture sidecar: {}".format(exc)]
    if not isinstance(document, dict):
        return ["capture sidecar must be a JSON object"]

    binary_info = read_capture_binary(root / CAPTURE_BINARY_FILENAME)
    errors = validate_capture_pair(
        binary_info, document, expected_api=expected_api
    )
    if require_sidecar and not (root / CAPTURE_SIDECAR_FILENAME).is_file():
        errors.append(
            "capture sidecar missing: {}".format(
                root / CAPTURE_SIDECAR_FILENAME
            )
        )
    return errors


def is_capture_complete(directory, document=None, *, expected_api=None) -> bool:
    """True only when the sidecar claims complete AND files validate."""
    root = Path(directory)
    if document is None:
        try:
            document = load_capture_json(root)
        except (CaptureSchemaError, FileNotFoundError, OSError, ValueError):
            return False
    if not isinstance(document, dict) or document.get("complete") is not True:
        return False
    return not validate_capture_files(
        root, document, expected_api=expected_api
    )
