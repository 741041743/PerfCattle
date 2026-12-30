# -*- coding: utf-8 -*-
"""Archive, list and load strict unified frames within one report scene.

Layout inside ``<scene_dir>``::

    unity/unified_frame_<token>.frame-debugger.raw
    unity/unified_frame_<token>.frame-debugger.json
    unity/unified_frame_<token>.screenshot.png (optional)
    unity/unified_frame_<token>.event_0001.png (optional)
    gpu/<capture>/capture.pccap
    gpu/<capture>/capture.json
    unified/unified_frame_<token>.json

The unified index references the original Unity and GPU artifacts by relative
path. Failed transactions must not call :func:`archive_unified_frame`; they use
:func:`write_failure_diagnostics` instead.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
from pathlib import Path

from logzero import logger

from perfcattle.unity.unified_capture import (
    UNIFIED_DIRNAME,
    UNIFIED_FAILURE_FILENAME,
    UNIFIED_FRAME_FORMAT,
    UNIFIED_INDEX_PREFIX,
    UNIFIED_INDEX_SUFFIX,
    UNIFIED_SYNC_STATUS,
    UNIFIED_SYNC_STATUS_UNVERIFIED,
    UNIFIED_SYNC_STATUSES,
    UnifiedCaptureError,
    summarize_frame_debugger_document,
    validate_frame_debugger_document,
    validate_gpu_capture_document,
    reanalyze_unified_frame,
)

_UNIFIED_NAME_RE = re.compile(r"^unified_frame_[A-Za-z0-9._-]+\.json$")
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _is_safe_name(name):
    return (
        isinstance(name, str)
        and bool(_UNIFIED_NAME_RE.match(name))
        and ".." not in name
        and "/" not in name
        and "\\" not in name
    )


def _is_within(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False
    return True


def _atomic_write(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n",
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


def _read_json(path):
    if Path(path).is_symlink():
        raise UnifiedCaptureError(
            "unified frame path is a symlink: {}".format(path),
            code="unified_index_invalid",
            stage="load",
        )
    with open(path, "r", encoding="utf-8-sig") as fp:
        data = json.load(fp)
    if not isinstance(data, dict):
        raise UnifiedCaptureError(
            "unified frame document must be a JSON object",
            code="unified_index_invalid",
            stage="load",
        )
    return data


def _copy_asset(src, dest_dir, expected_names):
    src = Path(src)
    if not src.is_file() or src.is_symlink():
        raise UnifiedCaptureError(
            "unified frame asset is missing: {}".format(src),
            code="unified_asset_missing",
            stage="archive",
            details={"file": str(src)},
        )
    dest = Path(dest_dir) / src.name
    if src.resolve() != dest.resolve():
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src), str(dest))
    expected_names.add(dest.name)
    return dest


def _rel(scene_dir, path):
    return os.path.relpath(str(path), str(scene_dir)).replace(os.sep, "/")


def archive_unified_frame(
    scene_dir,
    *,
    capture_token,
    unity_result,
    gpu_entry,
    sync,
    api,
    package,
    device,
    created_at=None,
):
    """Copy Unity artifacts and write the unified index for one strict capture.

    ``gpu_entry`` is the existing GPU archive entry (``name`` is the capture
    directory under ``gpu/``). Raises :class:`UnifiedCaptureError` when any
    referenced artifact is missing; no index is written in that case.
    """
    scene_dir = Path(scene_dir)
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir(parents=True, exist_ok=True)

    unity_result = unity_result if isinstance(unity_result, dict) else {}
    raw_src = unity_result.get("file")
    json_src = unity_result.get("json_file")
    if not raw_src or not json_src:
        raise UnifiedCaptureError(
            "Unity FrameDebugger result is missing raw/json paths",
            code="unified_asset_missing",
            stage="archive",
        )
    copied = set()
    raw_path = _copy_asset(raw_src, unity_dir, copied)
    json_path = _copy_asset(json_src, unity_dir, copied)
    screenshot_name = ""
    for asset in unity_result.get("assets") or []:
        name = asset.get("name") if isinstance(asset, dict) else None
        if not name:
            continue
        src = Path(os.path.dirname(str(raw_src))) / name
        dest = _copy_asset(src, unity_dir, copied)
        lowered = dest.name.lower()
        if lowered.endswith(".screenshot.png"):
            screenshot_name = dest.name

    unity_document = _read_json(json_path)
    gpu_name = (gpu_entry or {}).get("name") if isinstance(gpu_entry, dict) else ""
    if not gpu_name or ".." in str(gpu_name) or "/" in str(gpu_name) or "\\" in str(gpu_name):
        raise UnifiedCaptureError(
            "GPU capture archive entry is missing a valid name",
            code="unified_asset_missing",
            stage="archive",
        )
    gpu_dir = scene_dir / "gpu" / str(gpu_name)
    gpu_json = gpu_dir / "capture.json"
    gpu_binary = gpu_dir / "capture.pccap"
    for required in (gpu_json, gpu_binary):
        if not required.is_file() or required.is_symlink():
            raise UnifiedCaptureError(
                "GPU archive artifact is missing: {}".format(required),
                code="unified_asset_missing",
                stage="archive",
                details={"file": str(required)},
            )
    gpu_document = _read_json(gpu_json)
    gpu_summary = validate_gpu_capture_document(gpu_document)

    if not isinstance(sync, dict) or sync.get("status") not in UNIFIED_SYNC_STATUSES:
        raise UnifiedCaptureError(
            "unified index requires a supported sync status ({}); got {!r}".format(
                ", ".join(UNIFIED_SYNC_STATUSES),
                sync.get("status") if isinstance(sync, dict) else None,
            ),
            code="unified_index_invalid",
            stage="archive",
        )
    status = str(sync.get("status"))
    if status == UNIFIED_SYNC_STATUS:
        unity_summary = validate_frame_debugger_document(unity_document)
    else:
        unity_summary = summarize_frame_debugger_document(unity_document)

    unity_paths = {
        "json": _rel(scene_dir, json_path),
        "raw": _rel(scene_dir, raw_path),
    }
    if screenshot_name:
        unity_paths["screenshot"] = _rel(scene_dir, unity_dir / screenshot_name)
    gpu_paths = {
        "capture_json": _rel(scene_dir, gpu_json),
        "capture_binary": _rel(scene_dir, gpu_binary),
    }
    replay_path = gpu_dir / "replay.json"
    if replay_path.is_file() and not replay_path.is_symlink():
        gpu_paths["replay"] = _rel(scene_dir, replay_path)
    thumbnail_path = gpu_dir / "thumbnail.png"
    if thumbnail_path.is_file() and not thumbnail_path.is_symlink():
        gpu_paths["thumbnail"] = _rel(scene_dir, thumbnail_path)

    index_name = "{}{}{}".format(
        UNIFIED_INDEX_PREFIX, capture_token, UNIFIED_INDEX_SUFFIX
    )
    default_mode = (
        "strict_single_step"
        if status == UNIFIED_SYNC_STATUS
        else "normal_trigger_window"
    )
    sync_document = {
        "mode": str(sync.get("mode") or default_mode),
        "status": status,
        "helper": dict(sync.get("helper") or {}),
        "unity": dict(sync.get("unity") or unity_summary),
        "gpu": dict(sync.get("gpu") or gpu_summary),
    }
    if sync.get("reason"):
        sync_document["reason"] = str(sync.get("reason"))
    index_document = {
        "format": UNIFIED_FRAME_FORMAT,
        "schema_version": 1,
        "capture_token": str(capture_token),
        "platform": "android",
        "api": str(api or ""),
        "device": str(device or ""),
        "package": str(package or ""),
        "created_at": created_at
        or datetime.datetime.now().isoformat(timespec="seconds"),
        "sync": sync_document,
        "unity": unity_paths,
        "gpu": gpu_paths,
        "analysis": {
            "correlation": {
                "status": "timeline_only",
                "reason": "no verified per-event mapping between Unity events and GPU API calls",
            }
        },
    }
    index_document = reanalyze_unified_frame(
        index_document, unity_document, gpu_document
    )
    index_path = scene_dir / UNIFIED_DIRNAME / index_name
    _atomic_write(index_path, index_document)
    return {
        "name": index_name,
        "path": _rel(scene_dir, index_path),
        "size": index_path.stat().st_size,
        "complete": True,
        "api": str(api or ""),
        "unified": index_document,
    }


def _entry_for(scene_dir, path):
    try:
        stat = path.stat()
        document = _read_json(path)
    except (OSError, ValueError, UnifiedCaptureError):
        return None
    if not isinstance(document, dict) or document.get("format") != UNIFIED_FRAME_FORMAT:
        return None
    sync = document.get("sync") if isinstance(document.get("sync"), dict) else {}
    status = sync.get("status")
    if status not in UNIFIED_SYNC_STATUSES:
        return None
    unity = sync.get("unity") if isinstance(sync.get("unity"), dict) else {}
    gpu = sync.get("gpu") if isinstance(sync.get("gpu"), dict) else {}
    return {
        "name": path.name,
        "size": stat.st_size,
        "kind": "unified",
        "path": "{}/{}".format(UNIFIED_DIRNAME, path.name),
        "app": document.get("package") or "",
        "device": document.get("device") or "",
        "api": document.get("api") or "",
        "capture_token": document.get("capture_token") or "",
        "frame_hash": unity.get("frame_hash"),
        "gpu_frame_index": gpu.get("frame_index"),
        "captured_at": document.get("created_at") or "",
        "sync_status": status,
        "mode": sync.get("mode") or "",
        "summary": {
            "api": document.get("api") or "",
            "event_count": gpu.get("event_count"),
            "draw_calls": unity.get("detail_count"),
            "frame_hash": unity.get("frame_hash"),
            "gpu_frame_index": gpu.get("frame_index"),
            "sync_status": status,
            "mode": sync.get("mode") or "",
        },
    }


def list_unified_report_captures(scene_dir):
    """Return report capture entries for strict unified frames in ``scene_dir``."""
    root = Path(scene_dir) / UNIFIED_DIRNAME
    try:
        children = sorted(root.iterdir()) if root.is_dir() else []
    except OSError:
        return []
    entries = []
    for child in children:
        if child.is_symlink() or not child.is_file():
            continue
        if not _is_safe_name(child.name):
            continue
        entry = _entry_for(scene_dir, child)
        if entry is not None:
            entries.append(entry)
    return entries


def list_unified_captures(report_dir):
    """Return ``list_captures``-shaped rows for strict unified frames at root."""
    root = Path(report_dir)
    try:
        scenes = sorted(root.iterdir()) if root.is_dir() else []
    except OSError:
        return []
    rows = []
    for scene in scenes:
        if not scene.is_dir() or scene.is_symlink():
            continue
        for entry in list_unified_report_captures(scene):
            rows.append(
                {
                    "scene": scene.name,
                    "name": entry["name"],
                    "size": entry["size"],
                    "kind": "unified",
                    "captured_at": entry.get("captured_at") or "",
                    "summary": entry.get("summary") or {},
                    "app": entry.get("app") or "",
                    "device": entry.get("device") or "",
                    "api": entry.get("api") or "",
                    "sync_status": entry.get("sync_status") or "",
                    "mode": entry.get("mode") or "",
                }
            )
    return sorted(rows, key=lambda row: row.get("captured_at") or "", reverse=True)


def resolve_unified_file(scene_dir, name):
    """Resolve ``unified/<name>`` safely inside ``scene_dir``."""
    if not _is_safe_name(name):
        return None
    root = (Path(scene_dir) / UNIFIED_DIRNAME).resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file() or path.is_symlink():
        return None
    return path


def load_unified_frame(scene_dir, name):
    """Load and verify the unified index and all referenced artifacts."""
    scene_dir = Path(scene_dir).resolve()
    path = resolve_unified_file(scene_dir, name)
    if path is None:
        raise UnifiedCaptureError(
            "unified frame not found: {}".format(name),
            code="unified_index_missing",
            stage="load",
        )
    document = _read_json(path)
    if document.get("format") != UNIFIED_FRAME_FORMAT:
        raise UnifiedCaptureError(
            "unexpected unified frame format: {!r}".format(document.get("format")),
            code="unified_index_invalid",
            stage="load",
        )
    sync = document.get("sync")
    status = sync.get("status") if isinstance(sync, dict) else None
    if not isinstance(sync, dict) or status not in UNIFIED_SYNC_STATUSES:
        raise UnifiedCaptureError(
            "unified frame sync status is not supported: {!r}".format(status),
            code="unified_index_invalid",
            stage="load",
        )
    unity = document.get("unity")
    gpu = document.get("gpu")
    if not isinstance(unity, dict) or not isinstance(gpu, dict):
        raise UnifiedCaptureError(
            "unified frame is missing Unity or GPU artifact references",
            code="unified_index_invalid",
            stage="load",
        )
    for rel in list(unity.values()) + list(gpu.values()):
        if not isinstance(rel, str) or not rel:
            continue
        target = (scene_dir / rel).resolve()
        if not _is_within(target, scene_dir) or not target.is_file() or target.is_symlink():
            raise UnifiedCaptureError(
                "unified frame artifact is missing or outside the scene: {}".format(rel),
                code="unified_asset_missing",
                stage="load",
                details={"file": rel},
            )
    unity_doc = _read_json(scene_dir / unity["json"])
    gpu_doc = _read_json(scene_dir / gpu["capture_json"])
    if status == UNIFIED_SYNC_STATUS:
        validate_frame_debugger_document(unity_doc)
    else:
        summarize_frame_debugger_document(unity_doc)
    validate_gpu_capture_document(gpu_doc)
    return reanalyze_unified_frame(document, unity_doc, gpu_doc)


def write_failure_diagnostics(report_dir, capture_token, failure, artifacts=None):
    """Persist diagnostics for a failed strict transaction (not listed as unified)."""
    token = _SAFE_TOKEN_RE.sub("_", str(capture_token or "failure")) or "failure"
    directory = Path(report_dir) / "unified_failures" / token
    directory.mkdir(parents=True, exist_ok=True)
    payload = failure if isinstance(failure, dict) else {"message": str(failure)}
    payload = dict(payload)
    payload.setdefault("capture_token", str(capture_token or ""))
    payload.setdefault("recorded_at", datetime.datetime.now().isoformat(timespec="seconds"))
    if artifacts:
        payload["artifacts"] = {
            str(key): str(value) for key, value in artifacts.items() if value
        }
    path = directory / UNIFIED_FAILURE_FILENAME
    _atomic_write(path, payload)
    logger.info("unified capture failure diagnostics saved: %s", path)
    return str(path)
