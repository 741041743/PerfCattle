# -*- encoding: utf-8 -*-
"""Archive layout and manifest helpers for GPU captures inside report scenes.

Layout::

    <report_dir>/<scene>/
        result.json
        gpu/
            manifest.json
            <capture_name>/
                capture.pccap
                capture.json
                replay.json          (optional)
                thumbnail.png        (optional backbuffer preview)

Manifest entries are relative to the scene directory and validated again on
read so a hand-edited manifest cannot escape ``gpu/``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import time
from pathlib import Path

from logzero import logger

from perfcattle.gpu.schema import (
    CAPTURE_BINARY_FILENAME,
    CAPTURE_FORMAT,
    CAPTURE_FORMAT_VERSION,
    CAPTURE_SIDECAR_FILENAME,
    THUMBNAIL_FILENAMES,
    THUMBNAIL_PNG_FILENAME,
    THUMBNAIL_RGBA_FILENAME,
    capture_thumbnail_info,
    load_capture_json,
    summarize_capture,
    validate_capture_files,
)
from perfcattle.unity.frame_assets import encode_png

GPU_DIRNAME = "gpu"
MANIFEST_FILENAME = "manifest.json"
MANIFEST_VERSION = 1
REPLAY_FILENAME = "replay.json"

_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_RESERVED_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {"COM{}".format(index) for index in range(1, 10)}
    | {"LPT{}".format(index) for index in range(1, 10)}
)


def _is_reserved_device_name(name: str) -> bool:
    """True for Windows reserved device names (with or without extension)."""
    stem = str(name or "").split(".", 1)[0].strip().upper()
    return stem in _RESERVED_DEVICE_NAMES


def sanitize_component(value, fallback="capture") -> str:
    """Return a path-safe single path component derived from ``value``."""
    text = str(value or "").strip()
    text = _SAFE_COMPONENT_RE.sub("_", text)
    text = text.strip("._-")
    if not text or text in (".", "..") or _is_reserved_device_name(text):
        return fallback
    return text[:80]


def is_safe_component(name) -> bool:
    if not isinstance(name, str):
        return False
    if not name or name in (".", ".."):
        return False
    if any(char in name for char in "/\\:\0"):
        return False
    if _is_reserved_device_name(name):
        return False
    return True


def scene_path(scene_dir) -> Path:
    return Path(os.path.abspath(str(scene_dir)))


def gpu_root(scene_dir) -> Path:
    return scene_path(scene_dir) / GPU_DIRNAME


def manifest_path(scene_dir) -> Path:
    return gpu_root(scene_dir) / MANIFEST_FILENAME


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    checker = getattr(os.path, "isjunction", None)
    if checker is not None:
        try:
            return bool(checker(str(path)))
        except OSError:
            return True
    return False


def load_manifest(scene_dir) -> dict:
    path = manifest_path(scene_dir)
    try:
        if not path.is_file() or path.is_symlink():
            return {"version": MANIFEST_VERSION, "captures": []}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"version": MANIFEST_VERSION, "captures": []}
    if not isinstance(data, dict):
        return {"version": MANIFEST_VERSION, "captures": []}
    captures = data.get("captures")
    if not isinstance(captures, list):
        captures = []
    manifest = dict(data)
    manifest["version"] = manifest.get("version", MANIFEST_VERSION)
    manifest["captures"] = [entry for entry in captures if isinstance(entry, dict)]
    return manifest


def write_manifest(scene_dir, manifest: dict) -> Path:
    root = gpu_root(scene_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = root / MANIFEST_FILENAME
    payload = dict(manifest or {})
    payload["version"] = payload.get("version", MANIFEST_VERSION)
    payload["captures"] = list(payload.get("captures") or [])
    temp = root / (MANIFEST_FILENAME + ".tmp")
    try:
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temp, path)
    except Exception:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise
    return path


def unique_capture_name(scene_dir, base: str) -> str:
    stem = sanitize_component(base)
    root = gpu_root(scene_dir)
    candidate = stem
    counter = 2
    while True:
        target = root / candidate
        if not target.exists() and not target.is_symlink():
            return candidate
        candidate = "{}_{}".format(stem, counter)
        counter += 1


def capture_dir_path(scene_dir, name) -> Path | None:
    if not is_safe_component(name):
        return None
    root = gpu_root(scene_dir)
    candidate = root / name
    try:
        root_real = os.path.realpath(str(root))
        candidate_real = os.path.realpath(str(candidate))
    except OSError:
        return None
    if os.path.normcase(os.path.dirname(candidate_real)) != os.path.normcase(root_real):
        return None
    if _is_link(candidate):
        return None
    return candidate


def resolve_capture_file(scene_dir, name) -> Path | None:
    """Return the GPU capture JSON file for ``name`` inside ``gpu/`` or None.

    ``replay.json`` is preferred when present because it carries both the
    capture schema fields and the replay summary/warnings/thumbnail metadata.
    """
    directory = capture_dir_path(scene_dir, name)
    if directory is None or not directory.is_dir():
        return None
    for filename in (REPLAY_FILENAME, CAPTURE_SIDECAR_FILENAME):
        candidate = directory / filename
        try:
            if not candidate.is_file() or candidate.is_symlink():
                continue
            root_real = os.path.realpath(str(gpu_root(scene_dir)))
            candidate_real = os.path.realpath(str(candidate))
        except OSError:
            continue
        if os.path.normcase(os.path.dirname(candidate_real)) != os.path.normcase(
            os.path.realpath(str(directory))
        ):
            continue
        if not candidate_real.startswith(root_real + os.sep):
            continue
        return candidate
    return None


def resolve_thumbnail_path(capture_dir, metadata) -> Path | None:
    """Resolve ``metadata['file']`` safely inside ``capture_dir``.

    Returns the thumbnail path only when the file name is one of the supported
    thumbnail filenames (``thumbnail.rgba`` / ``thumbnail.png``), is a regular
    non-symlink file, and resolves directly inside the capture directory.
    Traversal names and symlink escapes return ``None``.
    """
    if not isinstance(metadata, dict):
        return None
    name = metadata.get("file")
    if name not in THUMBNAIL_FILENAMES:
        return None
    root = Path(os.path.abspath(str(capture_dir)))
    if not root.is_dir():
        return None
    candidate = root / name
    try:
        if not candidate.is_file() or _is_link(candidate):
            return None
        root_real = os.path.realpath(str(root))
        candidate_real = os.path.realpath(str(candidate))
    except OSError:
        return None
    if os.path.normcase(os.path.dirname(candidate_real)) != os.path.normcase(
        root_real
    ):
        return None
    return candidate


def _directory_size(directory: Path) -> int:
    total = 0
    try:
        for path in directory.iterdir():
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


def _lightweight_entry_from_directory(
    scene_dir, name: str, raw_manifest=None
) -> dict | None:
    """Directory/manifest-only capture summary (never reads capture.pccap)."""
    directory = capture_dir_path(scene_dir, name)
    if directory is None or not directory.is_dir():
        return None
    raw = raw_manifest if isinstance(raw_manifest, dict) else {}

    def _non_empty_file(path: Path) -> bool:
        try:
            return (
                path.is_file()
                and not path.is_symlink()
                and path.stat().st_size > 0
            )
        except OSError:
            return False

    binary_ok = _non_empty_file(directory / CAPTURE_BINARY_FILENAME)
    sidecar_ok = _non_empty_file(directory / CAPTURE_SIDECAR_FILENAME)
    raw_errors = raw.get("validation_errors")
    errors = [
        str(item) for item in raw_errors if item
    ] if isinstance(raw_errors, list) else []
    if not binary_ok:
        errors.append(
            "capture binary missing or empty: {}".format(
                directory / CAPTURE_BINARY_FILENAME
            )
        )
    if not sidecar_ok:
        errors.append(
            "capture sidecar missing or empty: {}".format(
                directory / CAPTURE_SIDECAR_FILENAME
            )
        )
    files_ok = binary_ok and sidecar_ok
    manifest_declares_complete = bool(raw and "complete" in raw)
    verified = bool(
        files_ok and manifest_declares_complete and not errors
    )
    manifest_valid = (
        (raw.get("valid") is not False)
        and not (isinstance(raw_errors, list) and raw_errors)
    )
    valid = bool(files_ok and manifest_valid and not errors)
    summary = (
        dict(raw.get("summary"))
        if isinstance(raw.get("summary"), dict)
        else {}
    )
    thumbnail = raw.get("thumbnail")
    has_thumbnail = bool(
        raw.get("has_thumbnail") is True and isinstance(thumbnail, dict)
    )
    if summary:
        summary["has_thumbnail"] = has_thumbnail
        summary["thumbnail"] = dict(thumbnail) if has_thumbnail else None
    if (directory / CAPTURE_SIDECAR_FILENAME).is_file():
        relative = "{}/{}/{}".format(
            GPU_DIRNAME, name, CAPTURE_SIDECAR_FILENAME
        )
    elif (directory / REPLAY_FILENAME).is_file():
        relative = "{}/{}/{}".format(
            GPU_DIRNAME, name, REPLAY_FILENAME
        )
    else:
        relative = "{}/{}".format(GPU_DIRNAME, name)
    entry = {
        "name": name,
        "size": _directory_size(directory),
        "kind": "gpu",
        "path": relative,
        "api": str(raw.get("api") or summary.get("api") or ""),
        "created_at": str(raw.get("created_at") or ""),
        "summary": summary,
        "event_count": raw.get(
            "event_count", summary.get("event_count", 0)
        ),
        "resource_count": raw.get(
            "resource_count", summary.get("resource_count", 0)
        ),
        "has_replay": (directory / REPLAY_FILENAME).is_file(),
        "valid": valid,
        "validation_errors": errors,
        "verified": verified,
        "has_thumbnail": has_thumbnail,
        "thumbnail": dict(thumbnail) if has_thumbnail else None,
    }
    if not files_ok or manifest_declares_complete:
        entry["complete"] = bool(valid and raw.get("complete") is True)
    for key in (
        "exe",
        "args",
        "verification",
        "replay_error",
        "warnings",
    ):
        if raw.get(key) not in (None, "", []):
            entry[key] = raw[key]
    return entry


def _entry_from_directory(
    scene_dir, name: str, *, lightweight: bool = False, raw_manifest=None
) -> dict | None:
    if lightweight:
        return _lightweight_entry_from_directory(scene_dir, name, raw_manifest)
    directory = capture_dir_path(scene_dir, name)
    if directory is None or not directory.is_dir():
        return None
    json_path = None
    for filename in (REPLAY_FILENAME, CAPTURE_SIDECAR_FILENAME):
        candidate = directory / filename
        if candidate.is_file() and not candidate.is_symlink():
            json_path = candidate
            break
    summary = {}
    document = {}
    if json_path is not None:
        try:
            document = load_capture_json(json_path)
            summary = summarize_capture(document)
        except Exception:
            document = {}
            summary = {}
    sidecar_document = None
    sidecar_file = directory / CAPTURE_SIDECAR_FILENAME
    if sidecar_file.is_file() and not sidecar_file.is_symlink():
        try:
            sidecar_document = load_capture_json(sidecar_file)
        except Exception:
            sidecar_document = None
    validation_errors = validate_capture_files(
        directory, sidecar_document if isinstance(sidecar_document, dict) else None
    )
    verified_complete = bool(
        isinstance(sidecar_document, dict)
        and sidecar_document.get("complete") is True
        and not validation_errors
    )
    if not verified_complete and isinstance(summary, dict) and summary:
        summary = dict(summary)
        summary["complete"] = False
    meta_document = (
        sidecar_document if isinstance(sidecar_document, dict) else document
    )
    verification_text = ""
    replay_error_text = ""
    entry_warnings: list[str] = []
    if isinstance(meta_document, dict):
        raw_verification = meta_document.get("verification")
        if isinstance(raw_verification, str):
            verification_text = raw_verification
        raw_replay_error = meta_document.get("replay_error")
        if isinstance(raw_replay_error, str):
            replay_error_text = raw_replay_error
        replay_meta = meta_document.get("replay")
        if isinstance(replay_meta, dict) and replay_meta.get("supported") is False:
            error_value = replay_meta.get("error")
            if isinstance(error_value, str) and error_value and not replay_error_text:
                replay_error_text = error_value
        raw_warnings = meta_document.get("warnings")
        if isinstance(raw_warnings, list):
            entry_warnings = [
                str(item) for item in raw_warnings if isinstance(item, str) and item
            ]
    if isinstance(summary, dict) and summary and (verification_text or replay_error_text):
        summary = dict(summary)
        if verification_text:
            summary["verification"] = verification_text
        if replay_error_text:
            summary["replay_error"] = replay_error_text
    if (directory / CAPTURE_SIDECAR_FILENAME).is_file():
        relative = "{}/{}/{}".format(GPU_DIRNAME, name, CAPTURE_SIDECAR_FILENAME)
    elif json_path is not None:
        relative = "{}/{}/{}".format(GPU_DIRNAME, name, json_path.name)
    else:
        relative = "{}/{}".format(GPU_DIRNAME, name)
    try:
        created_at = time.strftime(
            "%Y-%m-%d %H:%M:%S",
            time.localtime((directory / CAPTURE_SIDECAR_FILENAME).stat().st_mtime),
        )
    except OSError:
        created_at = ""
    # Only report a thumbnail when both valid metadata and the referenced file
    # are present in the capture directory.
    thumbnail = None
    for candidate_document in (meta_document, document):
        info = capture_thumbnail_info(candidate_document)
        if info is None:
            continue
        if resolve_thumbnail_path(directory, info) is not None:
            thumbnail = info
            break
    if isinstance(summary, dict) and summary:
        summary = dict(summary)
        summary["has_thumbnail"] = thumbnail is not None
        summary["thumbnail"] = dict(thumbnail) if thumbnail is not None else None
    entry = {
        "name": name,
        "size": _directory_size(directory),
        "kind": "gpu",
        "path": relative,
        "api": summary.get("api") or document.get("api") or "",
        "complete": verified_complete,
        "created_at": created_at,
        "summary": summary,
        "event_count": summary.get("event_count", 0),
        "resource_count": summary.get("resource_count", 0),
        "has_replay": (directory / REPLAY_FILENAME).is_file(),
        "valid": not validation_errors,
        "validation_errors": list(validation_errors),
    }
    if verification_text:
        entry["verification"] = verification_text
    if replay_error_text:
        entry["replay_error"] = replay_error_text
    if entry_warnings:
        entry["warnings"] = entry_warnings
    entry["has_thumbnail"] = thumbnail is not None
    entry["thumbnail"] = thumbnail
    return entry


def list_gpu_report_captures(
    scene_dir, *, lightweight: bool = False
) -> list[dict]:
    """Return ``ReportData.captures``-shaped entries for GPU captures.

    ``lightweight=True`` reads only directory metadata and the manifest (never
    the capture binary/sidecar contents) so report-list scans stay cheap.  Full
    validation remains the default for detail loading.
    """
    manifest = load_manifest(scene_dir)
    manifest_entries = {}
    entries: list[dict] = []
    seen = set()
    for raw in manifest.get("captures", []):
        name = raw.get("name")
        if is_safe_component(name) and name not in manifest_entries:
            manifest_entries[name] = raw
    for raw in manifest.get("captures", []):
        name = raw.get("name")
        if not is_safe_component(name) or name in seen:
            continue
        directory = capture_dir_path(scene_dir, name)
        if directory is None or not directory.is_dir():
            continue
        built = _entry_from_directory(
            scene_dir,
            name,
            lightweight=lightweight,
            raw_manifest=raw,
        )
        if built is None:
            continue
        # Preserve manifest metadata when present, but never let a stale
        # manifest claim a capture is complete when its files do not validate.
        for key in ("created_at", "exe", "args"):
            if raw.get(key) not in (None, "") and not built.get(key):
                built[key] = raw[key]
        if not built.get("api") and raw.get("api"):
            built["api"] = raw["api"]
        built["name"] = name
        built["path"] = "{}/{}/{}".format(
            GPU_DIRNAME, name, CAPTURE_SIDECAR_FILENAME
        ) if (directory / CAPTURE_SIDECAR_FILENAME).is_file() else built["path"]
        entries.append(built)
        seen.add(name)
    # Fallback: discover capture directories even when the manifest is absent.
    root = gpu_root(scene_dir)
    try:
        children = sorted(root.iterdir()) if root.is_dir() else []
    except OSError:
        children = []
    for child in children:
        if child.name in seen:
            continue
        if not child.is_dir() or _is_link(child):
            continue
        if not is_safe_component(child.name):
            continue
        built = _entry_from_directory(
            scene_dir,
            child.name,
            lightweight=lightweight,
            raw_manifest=manifest_entries.get(child.name),
        )
        if built is not None:
            entries.append(built)
            seen.add(child.name)
    return entries


def _read_summary(scene_dir, name: str, capture) -> dict:
    if isinstance(getattr(capture, "summary", None), dict) and capture.summary:
        return dict(capture.summary)
    json_path = getattr(capture, "json_path", "")
    for path in (json_path,):
        if path:
            try:
                document = load_capture_json(path)
                return summarize_capture(document)
            except Exception:
                pass
    directory = capture_dir_path(scene_dir, name)
    if directory is not None and directory.is_dir():
        for filename in (REPLAY_FILENAME, CAPTURE_SIDECAR_FILENAME):
            candidate = directory / filename
            if candidate.is_file():
                try:
                    return summarize_capture(load_capture_json(candidate))
                except Exception:
                    pass
    return {}


def _merge_warnings(existing, extra) -> list:
    merged = []
    if isinstance(existing, (list, tuple)):
        for item in existing:
            text = str(item)
            if text and text not in merged:
                merged.append(text)
    if isinstance(extra, (list, tuple)):
        for item in extra:
            text = str(item)
            if text and text not in merged:
                merged.append(text)
    return merged


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a sibling temp file + atomic replace."""
    target = Path(path)
    temp = target.with_name(target.name + ".tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, target)
    except Exception:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via a sibling temp file + atomic replace."""
    target = Path(path)
    temp = target.with_name(target.name + ".tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, target)
    except Exception:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return (width, height) from a structurally valid PNG, or None.

    Validates the PNG signature, chunk bounds and the presence of a leading
    13-byte IHDR and trailing empty IEND chunk, so corrupt or truncated data
    with only a forged header is rejected.
    """
    signature = b"\x89PNG\r\n\x1a\n"
    if len(data) < len(signature) + 12 or data[:8] != signature:
        return None
    width = None
    height = None
    offset = 8
    first_chunk = True
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        chunk_type = data[offset + 4 : offset + 8]
        data_start = offset + 8
        chunk_end = data_start + length + 4  # chunk data + CRC
        if chunk_end > len(data):
            return None
        if first_chunk:
            if chunk_type != b"IHDR" or length != 13:
                return None
            width, height = struct.unpack(
                ">II", data[data_start : data_start + 8]
            )
            if width <= 0 or height <= 0:
                return None
            first_chunk = False
        if chunk_type == b"IEND":
            if length != 0 or width is None or height is None:
                return None
            if chunk_end != len(data):
                return None
            return width, height
        offset = chunk_end
    return None


def _resolve_thumbnail_source(source: Path, metadata: dict | None) -> Path | None:
    """Return a safe, non-symlink thumbnail file inside ``source`` or None."""
    candidates: list[str] = []
    if isinstance(metadata, dict):
        file_name = metadata.get("file")
        if file_name not in THUMBNAIL_FILENAMES:
            return None
        candidates.append(file_name)
    else:
        candidates.extend((THUMBNAIL_RGBA_FILENAME, THUMBNAIL_PNG_FILENAME))
    try:
        source_real = os.path.realpath(str(source))
    except OSError:
        return None
    for name in candidates:
        candidate = source / name
        try:
            if not candidate.is_file() or _is_link(candidate):
                continue
            candidate_real = os.path.realpath(str(candidate))
        except OSError:
            continue
        if os.path.normcase(os.path.dirname(candidate_real)) != os.path.normcase(
            source_real
        ):
            continue
        return candidate
    return None


def _archive_thumbnail(
    source: Path, dest_dir: Path, fallback_metadata=None
) -> dict | None:
    """Copy/convert a capture thumbnail into ``dest_dir`` as thumbnail.png.

    Returns normalized thumbnail metadata (``file: thumbnail.png``,
    ``format: png``) or None when no usable thumbnail exists. Errors never
    fail the archive; the capture simply remains thumbnail-less.
    """
    metadata = None
    sidecar = source / CAPTURE_SIDECAR_FILENAME
    if sidecar.is_file() and not sidecar.is_symlink():
        try:
            metadata = capture_thumbnail_info(load_capture_json(sidecar))
        except Exception:
            metadata = None
    if metadata is None:
        replay = source / REPLAY_FILENAME
        if replay.is_file() and not replay.is_symlink():
            try:
                metadata = capture_thumbnail_info(load_capture_json(replay))
            except Exception:
                metadata = None
    if metadata is None and isinstance(fallback_metadata, dict):
        metadata = capture_thumbnail_info({"thumbnail": fallback_metadata})

    source_file = _resolve_thumbnail_source(source, metadata)
    if source_file is None:
        return None
    try:
        raw = source_file.read_bytes()
    except OSError:
        logger.debug("failed to read GPU thumbnail %s", source_file, exc_info=True)
        return None

    source_format = ""
    if source_file.suffix.lower() == ".png":
        source_format = "png"
    elif source_file.suffix.lower() == ".rgba":
        source_format = "rgba8"
    elif isinstance(metadata, dict):
        source_format = str(metadata.get("format") or "")
    if not source_format:
        source_format = "png" if _png_dimensions(raw) is not None else "rgba8"

    dest_file = dest_dir / THUMBNAIL_PNG_FILENAME
    if source_format == "rgba8":
        width = metadata.get("width") if isinstance(metadata, dict) else None
        height = metadata.get("height") if isinstance(metadata, dict) else None
        if not isinstance(width, int) or isinstance(width, bool) or width <= 0:
            return None
        if not isinstance(height, int) or isinstance(height, bool) or height <= 0:
            return None
        needed = width * height * 4
        if needed > 64 * 1024 * 1024 or len(raw) < needed:
            return None
        try:
            png_bytes = encode_png(raw[:needed], width, height)
        except (MemoryError, ValueError):
            return None
    elif source_format == "png":
        png_bytes = raw
        dims = _png_dimensions(png_bytes)
        if dims is None:
            logger.warning(
                "GPU thumbnail %s is not a valid PNG; skipping", source_file
            )
            return None
        width, height = dims
        if isinstance(metadata, dict):
            meta_width = metadata.get("width")
            meta_height = metadata.get("height")
            if (meta_width, meta_height) != dims:
                logger.warning(
                    "GPU thumbnail %s metadata dimensions %sx%s do not match "
                    "PNG dimensions %sx%s; using PNG dimensions",
                    source_file,
                    meta_width,
                    meta_height,
                    width,
                    height,
                )
    else:
        return None

    try:
        _atomic_write_bytes(dest_file, png_bytes)
    except OSError:
        logger.debug("failed to write archived GPU thumbnail %s", dest_file, exc_info=True)
        return None
    return {
        "file": THUMBNAIL_PNG_FILENAME,
        "width": int(width),
        "height": int(height),
        "format": "png",
    }


def _update_archived_thumbnail_metadata(dest_dir: Path, metadata: dict | None) -> bool:
    """Sync archived capture.json/replay.json top-level ``thumbnail`` metadata.

    Returns False when an existing metadata document could not be updated.
    """
    updated_all = True
    for filename in (CAPTURE_SIDECAR_FILENAME, REPLAY_FILENAME):
        path = dest_dir / filename
        if not path.is_file() or path.is_symlink():
            continue
        try:
            document = load_capture_json(path)
        except Exception:
            logger.warning(
                "failed to read archived GPU thumbnail metadata in %s",
                path,
                exc_info=True,
            )
            if metadata is not None:
                updated_all = False
            continue
        if not isinstance(document, dict):
            if metadata is not None:
                updated_all = False
            continue
        current = document.get("thumbnail")
        if metadata is None:
            if "thumbnail" not in document:
                continue
            updated = dict(document)
            updated.pop("thumbnail", None)
        else:
            if current == metadata:
                continue
            updated = dict(document)
            updated["thumbnail"] = dict(metadata)
        try:
            _atomic_write_text(
                path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n"
            )
        except OSError:
            logger.warning(
                "failed to update archived GPU thumbnail metadata in %s",
                path,
                exc_info=True,
            )
            updated_all = False
    return updated_all


def _update_sidecar_warnings(sidecar: Path, extra_warnings) -> None:
    """Persist extra capture warnings into an archived ``capture.json`` sidecar."""
    if not extra_warnings or not sidecar.is_file() or sidecar.is_symlink():
        return
    try:
        document = load_capture_json(sidecar)
    except Exception:
        return
    if not isinstance(document, dict):
        return
    existing = document.get("warnings")
    merged = _merge_warnings(existing, extra_warnings)
    if merged == existing:
        return
    updated = dict(document)
    updated["warnings"] = merged
    try:
        _atomic_write_text(
            sidecar,
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError:
        logger.warning(
            "failed to persist capture warnings into %s", sidecar, exc_info=True
        )


def _update_sidecar_replay_failure(
    sidecar: Path, *, verification: str, replay_error: str
) -> None:
    """Persist replay-only failure metadata into an archived sidecar.

    The sidecar and binary stay ``complete: true`` (the capture itself is
    structurally valid); the failure is recorded as an explicit verification
    marker, error field, replay metadata and warning so consumers can open the
    capture and show why replay export is unavailable.
    """
    marker = verification or ("replay_failed" if replay_error else "")
    if not marker and not replay_error:
        return
    if not sidecar.is_file() or sidecar.is_symlink():
        return
    try:
        document = load_capture_json(sidecar)
    except Exception:
        return
    if not isinstance(document, dict):
        return
    updated = dict(document)
    if marker:
        updated["verification"] = marker
    if replay_error:
        updated["replay_error"] = replay_error
        replay_meta = updated.get("replay")
        if not isinstance(replay_meta, dict):
            replay_meta = {}
        else:
            replay_meta = dict(replay_meta)
        if replay_meta.get("supported") is not False:
            replay_meta["supported"] = False
        if replay_meta.get("error") != replay_error:
            replay_meta["error"] = replay_error
        updated["replay"] = replay_meta
    if updated == document:
        return
    try:
        _atomic_write_text(
            sidecar,
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError:
        logger.warning(
            "failed to persist replay failure metadata into %s",
            sidecar,
            exc_info=True,
        )


def archive_gpu_capture(
    scene_dir,
    capture,
    *,
    name=None,
    replay_document=None,
    exe=None,
    args=None,
    extra=None,
) -> dict:
    """Copy a capture directory under ``<scene>/gpu/<name>/`` and update manifest."""
    source = Path(os.path.abspath(str(capture.capture_dir)))
    if not source.is_dir():
        raise ValueError("GPU capture directory not found: {}".format(source))
    if replay_document is None:
        replay_document = getattr(capture, "replay", None)
    scene = scene_path(scene_dir)
    if not scene.is_dir():
        raise ValueError("report scene directory not found: {}".format(scene))
    root = gpu_root(scene)
    root.mkdir(parents=True, exist_ok=True)
    base = name if name else "gpu_{}".format(time.strftime("%Y%m%d_%H%M%S"))
    dest_name = unique_capture_name(scene, base)
    dest_dir = root / dest_name
    dest_dir.mkdir(parents=True, exist_ok=False)
    try:
        copied_any = False
        for filename in (
            CAPTURE_BINARY_FILENAME,
            CAPTURE_SIDECAR_FILENAME,
            REPLAY_FILENAME,
        ):
            src = source / filename
            try:
                if src.is_file() and not src.is_symlink():
                    shutil.copy2(src, dest_dir / filename)
                    copied_any = True
            except OSError:
                logger.debug("failed to copy GPU capture file %s", src, exc_info=True)
        replay_path = getattr(capture, "replay_path", "") or ""
        capture_warnings = getattr(capture, "warnings", None)
        extra_warnings = _merge_warnings([], capture_warnings)
        if replay_document is None and replay_path:
            src = Path(str(replay_path))
            try:
                if src.is_file() and not src.is_symlink():
                    shutil.copy2(src, dest_dir / REPLAY_FILENAME)
                    copied_any = True
            except OSError:
                logger.debug("failed to copy GPU replay file %s", src, exc_info=True)
        if replay_document is not None:
            if isinstance(replay_document, dict) and not isinstance(
                replay_document.get("replay"), dict
            ):
                # Accept a bare replay section by wrapping it in a valid
                # capture document so replay.json can be loaded/validated.
                base_document = None
                sidecar = dest_dir / CAPTURE_SIDECAR_FILENAME
                if sidecar.is_file():
                    try:
                        candidate = load_capture_json(sidecar)
                        if isinstance(candidate, dict):
                            base_document = dict(candidate)
                    except Exception:
                        base_document = None
                if base_document is None:
                    base_document = {
                        "format": CAPTURE_FORMAT,
                        "format_version": CAPTURE_FORMAT_VERSION,
                        "api": getattr(capture, "api", "") or "d3d11",
                        "adapter": {
                            "vendor_id": 0,
                            "device_id": 0,
                            "description": "",
                        },
                        "frame": {"index": 0, "begin_ns": 0, "end_ns": 0},
                        "resources": list(
                            getattr(capture, "resources", []) or []
                        ),
                        "events": list(getattr(capture, "events", []) or []),
                        "warnings": list(getattr(capture, "warnings", []) or []),
                        "complete": bool(getattr(capture, "complete", False)),
                    }
                replay_document = {
                    **base_document,
                    "replay": dict(replay_document),
                }
            if isinstance(replay_document, dict) and extra_warnings:
                replay_document = {
                    **replay_document,
                    "warnings": _merge_warnings(
                        replay_document.get("warnings"), extra_warnings
                    ),
                }
            _atomic_write_text(
                dest_dir / REPLAY_FILENAME,
                json.dumps(replay_document, ensure_ascii=False, indent=2) + "\n",
            )
        _update_sidecar_warnings(
            dest_dir / CAPTURE_SIDECAR_FILENAME, extra_warnings
        )
        replay_error_text = str(
            getattr(capture, "replay_error", "") or ""
        ).strip()
        verification_text = str(
            getattr(capture, "verification", "") or ""
        ).strip()
        if replay_error_text or verification_text:
            _update_sidecar_replay_failure(
                dest_dir / CAPTURE_SIDECAR_FILENAME,
                verification=verification_text,
                replay_error=replay_error_text,
            )
        if not getattr(capture, "complete", False):
            sidecar_path = dest_dir / CAPTURE_SIDECAR_FILENAME
            if sidecar_path.is_file() and not sidecar_path.is_symlink():
                try:
                    sidecar_doc = load_capture_json(sidecar_path)
                    if sidecar_doc.get("complete") is not False:
                        updated_doc = dict(sidecar_doc)
                        updated_doc["complete"] = False
                        error_text = str(
                            getattr(capture, "error", "") or ""
                        ).strip()
                        if error_text:
                            updated_doc["warnings"] = _merge_warnings(
                                updated_doc.get("warnings"), [error_text]
                            )
                        _atomic_write_text(
                            sidecar_path,
                            json.dumps(
                                updated_doc, ensure_ascii=False, indent=2
                            ) + "\n",
                        )
                except Exception:
                    logger.debug(
                        "failed to mark archived capture incomplete",
                        exc_info=True,
                    )
        if not copied_any and not (dest_dir / REPLAY_FILENAME).is_file():
            raise ValueError(
                "GPU capture directory has no capture files: {}".format(source)
            )
        # Frame-scoped Adreno hardware counters (optional): stored next to the
        # capture and mirrored into the manifest entry so reports keep the
        # per-frame GPU data without re-parsing the event stream.
        frame_counters = (
            (extra or {}).get("frame_gpu_counters")
            if isinstance(extra, dict)
            else None
        )
        if isinstance(frame_counters, dict) and frame_counters:
            try:
                _atomic_write_text(
                    dest_dir / "gpu_counters.json",
                    json.dumps(frame_counters, ensure_ascii=False, indent=2)
                    + "\n",
                )
            except Exception:
                logger.debug(
                    "failed to write gpu_counters.json for %s", dest_name,
                    exc_info=True,
                )
        validation_errors = validate_capture_files(dest_dir)
        archived_thumbnail = None
        if not validation_errors:
            archived_thumbnail = _archive_thumbnail(
                source, dest_dir, getattr(capture, "thumbnail", None)
            )
            if archived_thumbnail is not None:
                if not _update_archived_thumbnail_metadata(
                    dest_dir, archived_thumbnail
                ):
                    # Never leave a thumbnail.png without matching metadata
                    # (or a stale rgba metadata reference) in the archive.
                    logger.warning(
                        "failed to sync thumbnail metadata for archived "
                        "capture %s; discarding %s",
                        dest_name,
                        THUMBNAIL_PNG_FILENAME,
                    )
                    thumbnail_file = dest_dir / THUMBNAIL_PNG_FILENAME
                    try:
                        if (
                            thumbnail_file.is_file()
                            and not thumbnail_file.is_symlink()
                        ):
                            thumbnail_file.unlink()
                    except OSError:
                        logger.warning(
                            "failed to remove archived GPU thumbnail %s",
                            thumbnail_file,
                            exc_info=True,
                        )
                    _update_archived_thumbnail_metadata(dest_dir, None)
                    archived_thumbnail = None
            else:
                _update_archived_thumbnail_metadata(dest_dir, None)
        else:
            # Invalid captures are archived without a preview, matching the
            # existing "valid captures only" policy for derived assets.
            _update_archived_thumbnail_metadata(dest_dir, None)
        summary = _read_summary(scene, dest_name, capture)
        if not summary and (dest_dir / CAPTURE_SIDECAR_FILENAME).is_file():
            try:
                summary = summarize_capture(
                    load_capture_json(dest_dir / CAPTURE_SIDECAR_FILENAME)
                )
            except Exception:
                summary = {}
        if isinstance(summary, dict) and summary:
            capture_warnings = getattr(capture, "warnings", None)
            if isinstance(capture_warnings, (list, tuple)):
                summary = dict(summary)
                try:
                    recorded = int(summary.get("warning_count") or 0)
                except (TypeError, ValueError):
                    recorded = 0
                summary["warning_count"] = max(recorded, len(capture_warnings))
        if isinstance(summary, dict) and (summary or archived_thumbnail):
            summary = dict(summary)
            summary["has_thumbnail"] = archived_thumbnail is not None
            summary["thumbnail"] = (
                dict(archived_thumbnail) if archived_thumbnail else None
            )
        api = (
            getattr(capture, "api", "")
            or summary.get("api")
            or ""
        )
        if validation_errors:
            if isinstance(summary, dict) and summary:
                summary = dict(summary)
                summary["complete"] = False
            summary["validation_errors"] = list(validation_errors)
        if isinstance(summary, dict) and summary and (
            verification_text or replay_error_text
        ):
            summary = dict(summary)
            if verification_text:
                summary["verification"] = verification_text
            if replay_error_text:
                summary["replay_error"] = replay_error_text
        complete = bool(
            not validation_errors
            and getattr(capture, "complete", False)
            and summary.get("complete", False)
        )
        created_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        if (dest_dir / CAPTURE_SIDECAR_FILENAME).is_file():
            relative_path = "{}/{}/{}".format(
                GPU_DIRNAME, dest_name, CAPTURE_SIDECAR_FILENAME
            )
        elif (dest_dir / REPLAY_FILENAME).is_file():
            relative_path = "{}/{}/{}".format(
                GPU_DIRNAME, dest_name, REPLAY_FILENAME
            )
        else:
            relative_path = "{}/{}".format(GPU_DIRNAME, dest_name)
        entry = {
            "name": dest_name,
            "kind": "gpu",
            "path": relative_path,
            "api": str(api or ""),
            "complete": complete,
            "valid": not validation_errors,
            "validation_errors": list(validation_errors),
            "created_at": created_at,
            "exe": str(exe if exe is not None else (getattr(capture, "exe", "") or "")),
            "args": str(args if args is not None else (getattr(capture, "args", "") or "")),
            "session_id": getattr(capture, "session_id", 0) or 0,
            "event_count": summary.get("event_count", 0),
            "resource_count": summary.get("resource_count", 0),
            "warning_count": summary.get("warning_count", len(getattr(capture, "warnings", []) or [])),
            "summary": summary,
            "has_replay": (dest_dir / REPLAY_FILENAME).is_file(),
            "has_thumbnail": archived_thumbnail is not None,
            "thumbnail": dict(archived_thumbnail) if archived_thumbnail else None,
        }
        merged_warnings = _merge_warnings(
            getattr(capture, "warnings", None),
            summary.get("warnings") if isinstance(summary, dict) else None,
        )
        if verification_text:
            entry["verification"] = verification_text
        if replay_error_text:
            entry["replay_error"] = replay_error_text
        if merged_warnings:
            entry["warnings"] = merged_warnings
        if isinstance(extra, dict):
            entry.update(extra)
        if isinstance(frame_counters, dict) and frame_counters:
            entry["has_frame_counters"] = True
        manifest = load_manifest(scene)
        manifest.setdefault("captures", []).append(entry)
        write_manifest(scene, manifest)
        return entry
    except Exception:
        try:
            if dest_dir.is_dir():
                shutil.rmtree(dest_dir, ignore_errors=True)
        except OSError:
            pass
        raise


def merge_gpu_captures(source_scene_dir, dest_scene_dir) -> tuple[int, list[str]]:
    """Move GPU captures from ``source_scene_dir`` into ``dest_scene_dir``.

    Returns ``(moved, failed)`` where ``failed`` lists the source capture names
    left behind because moving them raised :class:`OSError`. Successfully moved
    captures are recorded in the destination manifest even when others fail so
    a later retry never re-moves them.
    """
    source = scene_path(source_scene_dir)
    dest = scene_path(dest_scene_dir)
    source_root = gpu_root(source)
    if not source_root.is_dir() or _is_link(source_root):
        return 0, []
    dest_root = gpu_root(dest)
    dest_root.mkdir(parents=True, exist_ok=True)
    source_manifest = load_manifest(source)
    names = []
    for raw in source_manifest.get("captures", []):
        name = raw.get("name")
        if is_safe_component(name) and (source_root / name).is_dir():
            names.append(name)
    if not names:
        try:
            names = [
                child.name
                for child in sorted(source_root.iterdir())
                if child.is_dir() and not _is_link(child) and is_safe_component(child.name)
            ]
        except OSError:
            names = []
    dest_manifest = load_manifest(dest)
    existing = {entry.get("name") for entry in dest_manifest.get("captures", [])}
    moved = 0
    failed: list[str] = []
    for name in names:
        src_dir = capture_dir_path(source, name)
        if src_dir is None or not src_dir.is_dir():
            continue
        stem = sanitize_component(name)
        new_name = stem
        counter = 2
        while new_name in existing or (dest_root / new_name).exists():
            new_name = "{}_{}".format(stem, counter)
            counter += 1
        dest_dir = dest_root / new_name
        try:
            shutil.move(str(src_dir), str(dest_dir))
        except OSError:
            logger.warning("failed to move GPU capture %s into %s", name, dest, exc_info=True)
            failed.append(name)
            continue
        existing.add(new_name)
        moved += 1
        raw_entry = next(
            (entry for entry in source_manifest.get("captures", []) if entry.get("name") == name),
            None,
        )
        if raw_entry is not None:
            entry = dict(raw_entry)
            entry["name"] = new_name
            if (dest_dir / CAPTURE_SIDECAR_FILENAME).is_file():
                entry["path"] = "{}/{}/{}".format(
                    GPU_DIRNAME, new_name, CAPTURE_SIDECAR_FILENAME
                )
            elif (dest_dir / REPLAY_FILENAME).is_file():
                entry["path"] = "{}/{}/{}".format(
                    GPU_DIRNAME, new_name, REPLAY_FILENAME
                )
            else:
                entry["path"] = "{}/{}".format(GPU_DIRNAME, new_name)
            dest_manifest.setdefault("captures", []).append(entry)
        else:
            built = _entry_from_directory(dest, new_name)
            if built is not None:
                dest_manifest.setdefault("captures", []).append(built)
    if moved:
        write_manifest(dest, dest_manifest)
    return moved, failed
