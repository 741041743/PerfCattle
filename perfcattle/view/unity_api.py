# -*- coding: utf-8 -*-
"""Unity Profiler / MemoryProfiler 采集接口。"""
import io
import json
import os
import re
import zipfile

from flask import Blueprint, request, send_file, render_template, Response
from logzero import logger

from perfcattle.application import PerfCattleService
from perfcattle.core.platform import Platform
from perfcattle.device.manager import Devices
from perfcattle.report.manager import ReportStore
from perfcattle.service.unity_capture import unity_capture
from perfcattle.unity.frame_assets import screenshot_data_uri
from perfcattle.unity.hotspots import HotspotError, get_hotspot_reader
from perfcattle.unity.profiles import (
    default_areas,
    supported_areas,
    supported_versions,
)
from perfcattle.unity.snapshot_parser import SnapshotParseError, parse_snapshot
from perfcattle.report.captures import SUFFIXES, capture_path, capture_folder, capture_data, list_captures

unity_api = Blueprint("unity_api", __name__)
d = Devices()
f = ReportStore()
service = PerfCattleService(devices=d, store=f, unity=unity_capture)


def _service():
    service.devices = d
    service.store = f
    service.unity = unity_capture
    return service


def _arg(name, default=""):
    return request.values.get(name, default)


def _bool_arg(name, default=False):
    value = _arg(name, None)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _optional_bool_arg(name):
    if name not in request.values:
        return None
    return _bool_arg(name)


def _areas_arg():
    """Read ``areas`` as a JSON array, comma list, or repeated form field.

    Missing parameter -> ``None`` (keep the player default). An explicit empty
    value -> ``[]`` (disable all categories).
    """
    if "areas" not in request.values and "areas[]" not in request.values:
        return None
    raw = request.values.getlist("areas") + request.values.getlist("areas[]")
    if len(raw) == 1:
        text = raw[0].strip()
        if text.startswith("["):
            try:
                raw = json.loads(text)
            except ValueError:
                raise ValueError("areas must be a JSON array or comma list")
        else:
            raw = text.split(",")
    result = []
    for item in raw:
        item = str(item).strip()
        if item and item not in result:
            result.append(item)
    return result


@unity_api.route("/apm/unity/versions", methods=["post", "get"])
def unityVersions():
    """list Unity versions the protocol layer can attach to"""
    return {
        "status": 1,
        "versions": supported_versions(),
        "areas": supported_areas(),
        "default_areas": default_areas(),
        "default_deep_profiling": False,
    }


@unity_api.route("/apm/unity/start", methods=["post", "get"])
def unityStart():
    """attach to a Unity player and start capturing profiler data"""
    platform = _arg("platform")
    device = _arg("device")
    pkgname = _arg("pkgname")
    process = _arg("process")
    try:
        if platform != Platform.Android:
            result = {
                "status": 1,
                "available": False,
                "msg": "unity capture supports android only",
            }
        else:
            areas = _areas_arg()
            deep_profiling = _bool_arg("deep_profiling", False)
            deviceId = d.getIdbyDevice(device, platform)
            pid = process.split(":")[0] if process and ":" in process else (process or None)
            result = unity_capture.start(
                deviceId,
                pkgname,
                pid=pid,
                deep_profiling=deep_profiling,
                areas=areas,
                record=_bool_arg("record", True),
            )
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "available": False, "msg": str(e)}
    return result


@unity_api.route("/apm/unity/arm", methods=["post", "get"])
def unityArm():
    """arm background auto-connect while the Unity switch is on"""
    params, error = _unity_target_params()
    if error:
        return error
    try:
        return unity_capture.arm(fresh=_bool_arg("fresh", False), **params)
    except Exception as e:
        logger.exception(e)
        return {
            "status": 0,
            "available": False,
            "arming": False,
            "msg": str(e),
        }


@unity_api.route("/apm/unity/disarm", methods=["post", "get"])
def unityDisarm():
    """stop background auto-connect (optionally close the capture)"""
    try:
        return unity_capture.disarm(
            stop=_bool_arg("stop", False),
            discard=_bool_arg("discard", False),
            idle_only=_bool_arg("idle_only", False),
        )
    except Exception as e:
        logger.exception(e)
        return {"status": 0, "available": False, "msg": str(e)}


@unity_api.route("/apm/unity/wait", methods=["post", "get"])
def unityWait():
    """wait until Unity is connected, or return the last failure reason"""
    params, error = _unity_target_params()
    if error:
        return error
    timeout = _arg("timeout") or "15"
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = 15.0
    try:
        unity_capture.arm(fresh=_bool_arg("fresh", False), **params)
        return unity_capture.wait_connected(timeout)
    except Exception as e:
        logger.exception(e)
        return {
            "status": 0,
            "available": False,
            "msg": str(e),
        }


def _unity_target_params():
    """Parse the target arguments shared by arm/wait."""
    platform = _arg("platform")
    if platform != Platform.Android:
        return None, {
            "status": 1,
            "available": False,
            "arming": False,
            "msg": "unity capture supports android only",
        }
    device = _arg("device")
    pkgname = _arg("pkgname")
    if not device or not pkgname:
        return None, {
            "status": 0,
            "available": False,
            "arming": False,
            "msg": "select a device and app first",
        }
    process = _arg("process")
    pid = process.split(":")[0] if process and ":" in process else (process or None)
    raw_device_id = re.sub(r"\(.*?\)|\{.*?\}|\[.*?\]", "", device).strip()
    try:
        deviceId = d.getIdbyDevice(device, platform)
    except Exception as e:
        # The device may be disconnected right now. Keep the serial so the
        # background retry can attach as soon as it reconnects.
        if not raw_device_id:
            logger.exception(e)
            return None, {
                "status": 0,
                "available": False,
                "arming": False,
                "msg": str(e) or "device lookup failed",
            }
        logger.debug(
            "unity auto-connect waiting for device %s: %s", raw_device_id, e
        )
        deviceId = raw_device_id
    try:
        areas = _areas_arg()
    except ValueError as e:
        return None, {
            "status": 0,
            "available": False,
            "arming": False,
            "msg": str(e),
        }
    return {
        "deviceId": deviceId,
        "pkgName": pkgname,
        "pid": pid,
        "deep_profiling": _bool_arg("deep_profiling", False),
        "areas": areas,
        "record": _bool_arg("record", False),
    }, None


@unity_api.route("/apm/unity/options", methods=["post", "get"])
def unityOptions():
    """change Deep Profiling / Profiler Modules on the live connection"""
    try:
        result = unity_capture.apply_options(
            deep_profiling=_optional_bool_arg("deep_profiling"),
            areas=_areas_arg(),
        )
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@unity_api.route("/apm/unity/snapshot", methods=["post", "get"])
def unitySnapshot():
    """ask the Unity player for a MemoryProfiler snapshot and store it"""
    try:
        flags = _arg("flags", "").strip()
        kwargs = {}
        if flags:
            kwargs["flags"] = flags
        result = unity_capture.snapshot(**kwargs)
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@unity_api.route("/apm/unity/snapshot/summary", methods=["post", "get"])
def unitySnapshotSummary():
    """Parse a new-format .snap in a report scene without Unity."""
    path = capture_path(f.report_dir, _arg('scene'), _arg('file'))
    if not path or not path.name.lower().endswith(SUFFIXES['memory']):
        return {'status': 0, 'msg': 'file not found'}, 404
    try:
        top_n = int(_arg("top_n", "50") or 50)
        result = parse_snapshot(path, top_n=top_n)
    except Exception as e:
        logger.exception(e)
        return {"status": 0, "msg": str(e)}
    result["status"] = 1
    return result


@unity_api.route("/apm/unity/frame-debugger/capture", methods=["post", "get"])
def unityFrameDebuggerCapture():
    """Capture Unity FrameDebugger player messages into the current report."""
    try:
        timeout = float(_arg("timeout", 10))
        frames = None
        if "frames" in request.values:
            try:
                frames = int(_arg("frames"))
            except ValueError:
                return {"status": 0, "msg": "frames must be an integer"}
        return _service().capture_unity_frame(frames=frames, timeout=timeout)
    except Exception as e:
        logger.exception(e)
        return {"status": 0, "msg": str(e)}


@unity_api.route("/apm/unity/stop", methods=["post", "get"])
def unityStop():
    """stop the Unity capture and finish the streamed files"""
    try:
        result = unity_capture.stop()
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@unity_api.route("/apm/unity/status", methods=["post", "get"])
def unityStatus():
    return _service().unity_status()


@unity_api.route("/apm/unity/stats", methods=["post", "get"])
def unityStats():
    """live Unity counters for the game panel (helper backend only)"""
    try:
        return unity_capture.stats()
    except Exception as e:
        logger.exception(e)
        return {
            "status": 0,
            "available": False,
            "reason": "stats_failed",
            "msg": str(e),
        }


def _unity_raw_path(scene):
    root = os.path.abspath(f.report_dir)
    if not scene:
        return None
    folder = os.path.abspath(os.path.join(root, scene, "unity"))
    path = os.path.abspath(os.path.join(folder, "profiler.raw"))
    if not path.startswith(os.path.abspath(root) + os.sep):
        return None
    if not os.path.isfile(path):
        return None
    return path


@unity_api.route("/apm/unity/frames", methods=["post", "get"])
def unityFrames():
    """list frames available in an archived Unity profiler.raw"""
    path = _unity_raw_path(_arg("scene"))
    if not path:
        return {"status": 0, "msg": "profiler.raw not found"}
    try:
        reader = get_hotspot_reader(path)
        return {"status": 1, "frames": reader.frames()}
    except HotspotError as e:
        return {"status": 0, "msg": str(e)}
    except Exception as e:
        logger.exception(e)
        return {"status": 0, "msg": str(e)}


@unity_api.route("/apm/unity/frame", methods=["post", "get"])
def unityFrame():
    """return Timeline / Hierarchy / Raw Hierarchy data for one frame"""
    path = _unity_raw_path(_arg("scene"))
    if not path:
        return {"status": 0, "msg": "profiler.raw not found"}
    try:
        frame = int(_arg("frame") or 0)
    except ValueError:
        return {"status": 0, "msg": "frame must be an integer"}
    try:
        reader = get_hotspot_reader(path)
        return reader.frame(frame, _arg("thread") or "main")
    except HotspotError as e:
        return {"status": 0, "msg": str(e)}
    except Exception as e:
        logger.exception(e)
        return {"status": 0, "msg": str(e)}


@unity_api.route("/apm/unity/files", methods=["post", "get"])
def unityFiles():
    """list raw files captured for a scene"""
    scene = _arg('scene')
    folder = capture_folder(f.report_dir, scene)
    files = []
    if folder:
        for path in sorted(folder.iterdir()):
            if capture_path(f.report_dir, scene, path.name):
                files.append({'name': path.name, 'size': path.stat().st_size})
    return {'status': 1, 'files': files}


@unity_api.route('/apm/unity/download', methods=['post', 'get'])
def unityDownload():
    path = capture_path(f.report_dir, _arg('scene'), _arg('file'))
    if not path:
        return {'status': 0, 'msg': 'file not found'}, 404
    return send_file(str(path), as_attachment=True, download_name=path.name)


@unity_api.get('/apm/unity/captures')
def unityCaptures():
    kind = _arg('kind')
    if kind not in SUFFIXES:
        return {'status': 0, 'msg': 'Invalid capture kind'}, 400
    return {'status': 1, 'items': list_captures(f.report_dir, kind)}


@unity_api.get('/apm/unity/captures/<action>')
def unityCaptureDetail(action):
    scene = _arg('scene')
    path = capture_path(f.report_dir, scene, _arg('file'))
    if (action not in ('view', 'data', 'export') or not path or
            not path.name.lower().endswith(SUFFIXES['memory'] + SUFFIXES['frame'])):
        return {'status': 0, 'msg': 'file not found'}, 404
    try:
        kind, data = capture_data(path)
    except (ValueError, OSError, IndexError, OverflowError, SnapshotParseError) as exc:
        logger.warning('Cannot open capture %s: %s', path.name, exc)
        return {'status': 0, 'msg': '无法解析采集文件，请检查版本或文件完整性 / Invalid capture'}, 422
    if action == 'data':
        return data
    offline = action == 'export'
    if offline and kind == 'frame':
        folder = path.parent

        def _embed_preview(meta, budget):
            if not isinstance(meta, dict):
                return budget
            filename = meta.get('file')
            if (
                not filename
                or "/" in filename
                or "\\" in filename
                or ":" in filename
                or chr(0) in filename
            ):
                return budget
            candidate = folder / filename
            if not candidate.is_file() or candidate.is_symlink():
                return budget
            try:
                png = candidate.read_bytes()
            except OSError:
                return budget
            if budget and len(png) > budget:
                return budget
            meta['data_uri'] = screenshot_data_uri(png)
            return budget - len(png) if budget else 0

        budget = 12 * 1024 * 1024
        bid = data.get('preview') if isinstance(data, dict) else None
        if isinstance(bid, dict) and bid.get('file'):
            budget = _embed_preview(bid, budget)
        for event in data.get('events') or []:
            if isinstance(event, dict) and isinstance(event.get('preview'), dict):
                budget = _embed_preview(event['preview'], budget)
                if budget <= 0:
                    break
    html = render_template('capture_detail.html', payload=data, name=path.name,
                           scene=scene, kind=kind, offline=offline, lan=_arg('lan', 'cn'))
    if offline:
        return send_file(io.BytesIO(html.encode('utf-8')), mimetype='text/html',
                         as_attachment=True, download_name=path.name + '.html')
    return Response(html, mimetype='text/html')


@unity_api.route("/apm/unity/helper", methods=["post", "get"])
def unityHelper():
    """download the drop-in Unity helper scripts"""
    base = os.path.join(
        os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "assets", "unity"
    )
    repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name in ("PerfCattleCapture.cs", "PerfCattleCaptureRunner.cs", "README.md"):
            path = os.path.join(base, name)
            if os.path.exists(path):
                bundle.write(path, name)
        doc = os.path.join(repo_root, "docs", "UNITY_CAPTURE.md")
        if os.path.exists(doc):
            bundle.write(doc, "UNITY_CAPTURE.md")
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name="perfcattle-unity-capture.zip",
        mimetype="application/zip",
    )
