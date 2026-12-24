import os
from flask import Blueprint, request, send_file, jsonify
from logzero import logger
from perfcattle.application import PerfCattleService
from perfcattle.application.service import (
    build_log_compare_handlers,
    build_log_data_handlers,
    clear_collector_sessions as _clear_collector_sessions,
    parse_process as _parse_process,
    remove_report_scenes,
    report_metadata,
)
from perfcattle.core.platform import Platform
from perfcattle.device.manager import Devices
from perfcattle.report.manager import ReportStore
from perfcattle.tools.http_utils import Method
from perfcattle.collector.network import Network
from perfcattle.collector.base import Target
from perfcattle.collector.ios_perf import IOSPerformance
from perfcattle.service.unity_capture import unity_capture
from perfcattle.tools.recording import Scrcpy

report_api = Blueprint("report_api", __name__)
d = Devices()
f = ReportStore()
method = Method()
service = PerfCattleService(devices=d, store=f, unity=unity_capture)


def _service():
    service.devices = d
    service.store = f
    service.unity = unity_capture
    return service

COMPARE_LOG_FILES = {
    "cpu_system": "cpu_sys.log",
    "mem_swap": "mem_swap.log",
    "battery_temp": "battery_tem.log",
    "battery_current": "battery_current.log",
    "battery_voltage": "battery_voltage.log",
    "battery_power": "battery_power.log",
    "jank": "jank.log",
    "disk_used": "disk_used.log",
    "disk_free": "disk_free.log",
    "file_read": "file_read.log",
    "file_write": "file_write.log",
}


def _log_data_handlers(platform, scene):
    return build_log_data_handlers(f, platform, scene)


def _log_compare_handlers(platform, scene1, scene2):
    return build_log_compare_handlers(f, platform, scene1, scene2)


def _report_metadata(scene):
    return report_metadata(f, scene)


def _request_scenes():
    scenes = []
    for source in (request.form, request.args):
        scenes.extend(source.getlist("scenes"))
        scenes.extend(source.getlist("scenes[]"))
        scene = source.get("scene")
        if scene:
            scenes.append(scene)

    result = []
    seen = set()
    for scene in scenes:
        scene = str(scene).strip()
        if not scene or scene in seen:
            continue
        seen.add(scene)
        result.append(scene)
    return result


def _remove_report_scenes(scenes):
    return remove_report_scenes(f, scenes)


@report_api.route("/apm/create/report", methods=["post", "get"])
def makeReport():
    """Create test report records"""
    platform = method._request(request, "platform")
    app = method._request(request, "app")
    model = method._request(request, "model")
    devices = method._request(request, "devices")
    wifi_switch = method._request(request, "wifi_switch")
    record_switch = method._request(request, "record_switch")
    thermal_switch = method._request(request, "thermal_switch")
    process = method._request(request, "process")
    cores = method._request(request, "cores")
    try:
        _service().finalize_report(
            platform=platform,
            device=devices,
            package=app,
            process=process or "",
            model=model,
            cores=cores,
            wifi=False if wifi_switch == "false" else True,
            record=False if record_switch == "false" else True,
            thermal=False if thermal_switch == "false" else True,
            process_start=(
                method._request(request, "process_start") or ""
                if platform == Platform.iOS else ""
            ),
            network_process=(
                request.values.get("network_process", "")
                if platform == Platform.iOS else ""
            ),
            network_process_start=(
                request.values.get("network_process_start", "")
                if platform == Platform.iOS else ""
            ),
        )
        result = {"status": 1}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/edit/report", methods=["post", "get"])
def editReport():
    """Edit test report records"""
    old_scene = str(method._request(request, "old_scene") or "").strip()
    new_scene = str(method._request(request, "new_scene") or "").strip()
    report_dir = os.path.abspath(f.report_dir)
    # 先规范化再检查，保证校验的名字与真正重命名使用的名字一致。
    new_scene = (
        new_scene.replace("/", "_")
        .replace("\\", "_")
        .replace(" ", "")
        .replace("&", "_")
    )
    if not old_scene or not new_scene or new_scene in (".", ".."):
        result = {"status": 0, "msg": "invalid scene name"}
    elif old_scene == new_scene:
        result = {"status": 0, "msg": "scene not changed"}
    else:
        source = os.path.abspath(os.path.join(report_dir, old_scene))
        target = os.path.abspath(os.path.join(report_dir, new_scene))
        if (
            os.path.dirname(source) != report_dir
            or os.path.dirname(target) != report_dir
            or source == report_dir
            or target == report_dir
        ):
            result = {"status": 0, "msg": "invalid scene name"}
        elif not os.path.isdir(source):
            result = {"status": 0, "msg": "scene not found"}
        elif os.path.normcase(source) != os.path.normcase(target) and os.path.exists(
            target
        ):
            result = {"status": 0, "msg": "scene existed"}
        else:
            try:
                os.rename(source, target)
                result = {"status": 1}
            except Exception as e:
                logger.exception(e)
                result = {"status": 0, "msg": str(e)}
    return result


def _optional_int_arg(name):
    value = request.values.get(name)
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError("{} must be an integer".format(name))


@report_api.route("/apm/export/report", methods=["post", "get"])
def exportReport():
    platform = method._request(request, "platform")
    scene = method._request(request, "scene")
    try:
        result = _service().package_report(
            platform=platform,
            scene=scene,
            max_frames=_optional_int_arg("unity_frames"),
            top_markers=_optional_int_arg("unity_top_markers"),
            slow_frames=_optional_int_arg("unity_slow_frames"),
        )
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/export/compare", methods=["post", "get"])
def exportCompareReport():
    """Export a comparison bundle with every report's original files."""
    scenes = _request_scenes()
    platform = request.values.get("platform")
    try:
        result = f.export_compare(
            platform=platform,
            scenes=scenes,
            max_frames=_optional_int_arg("unity_frames"),
            top_markers=_optional_int_arg("unity_top_markers"),
            slow_frames=_optional_int_arg("unity_slow_frames"),
        )
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/export/html/compare", methods=["post", "get"])
def exportCompareHtml():
    """Generate a self-contained comparison HTML (charts embedded)."""
    scenes = _request_scenes()
    platform = request.values.get("platform")
    lan = request.values.get("lan")
    try:
        path = f.make_compare_html(platform, scenes, lan=lan)
        result = {"status": 1, "msg": "success", "path": path}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/export/html/android", methods=["post", "get"])
def exportAndroidHtml():
    scene = method._request(request, "scene")
    cpu_app = method._request(request, "cpu_app")
    cpu_sys = method._request(request, "cpu_sys")
    mem_total = method._request(request, "mem_total")
    mem_peak = method._request(request, "mem_peak")
    mem_swap = method._request(request, "mem_swap")
    fps = method._request(request, "fps")
    frame_stability = method._request(request, "frame_stability")
    jank = method._request(request, "jank")
    level = method._request(request, "level")
    temperature = method._request(request, "temperature")
    net_send = method._request(request, "net_send")
    net_recv = method._request(request, "net_recv")
    file_read = method._request(request, "file_read")
    file_write = method._request(request, "file_write")
    thermal_cpu_avg = method._request(request, "thermal_cpu_avg")
    thermal_gpu_avg = method._request(request, "thermal_gpu_avg")
    gpu = method._request(request, "gpu")
    try:
        fps_log = f.getFpsLog(Platform.Android, scene)
        gpu_stats = f.getGpuStatsLog(Platform.Android, scene)
        unity_stats = f.getUnityStatsLog(Platform.Android, scene)
        unity_correlation = f.getUnityCorrelationLog(Platform.Android, scene)
        summary_dict = {
            **_report_metadata(scene),
            "cpu_app": cpu_app,
            "cpu_sys": cpu_sys,
            "mem_total": mem_total,
            "mem_peak": mem_peak,
            "mem_swap": mem_swap,
            "fps": fps,
            "frame_stability": frame_stability,
            "jank": jank,
            "level": level,
            "tem": temperature,
            "net_send": net_send,
            "net_recv": net_recv,
            "file_read": file_read or 0,
            "file_write": file_write or 0,
            "thermal_cpu_avg": thermal_cpu_avg or 0,
            "thermal_gpu_avg": thermal_gpu_avg or 0,
            "gpu": gpu,
            "cpu_charts": f.getCpuLog(Platform.Android, scene),
            "mem_charts": f.getMemLog(Platform.Android, scene),
            "mem_detail_charts": f.getMemDetailLog(Platform.Android, scene),
            "thermal_charts": f.getThermalLog(Platform.Android, scene),
            "net_charts": f.getFlowLog(Platform.Android, scene),
            "file_io_charts": f.getFileIOLog(Platform.Android, scene),
            "battery_charts": f.getBatteryLog(Platform.Android, scene),
            "fps_charts": fps_log["fps"],
            "jank_charts": fps_log["jank"],
            "gpu_charts": f.getGpuLog(Platform.Android, scene),
            "gpu_stats": gpu_stats["avg"],
            "gpu_stats_charts": gpu_stats["charts"],
            "unity_stats": unity_stats["avg"],
            "unity_stats_charts": unity_stats["charts"],
            "unity_correlation_charts": unity_correlation["charts"],
            "time_range": f.scene_time_range(scene),
        }
        path = f.make_android_html(scene, summary_dict)
        result = {"status": 1, "msg": "success", "path": path}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/export/html/ios", methods=["post", "get"])
def exportiOSHtml():
    scene = method._request(request, "scene")
    cpu_app = method._request(request, "cpu_app")
    cpu_sys = method._request(request, "cpu_sys")
    mem_total = method._request(request, "mem_total")
    mem_peak = method._request(request, "mem_peak")
    gpu = method._request(request, "gpu")
    fps = method._request(request, "fps")
    frame_stability = method._request(request, "frame_stability")
    temperature = method._request(request, "temperature")
    current = method._request(request, "current")
    voltage = method._request(request, "voltage")
    power = method._request(request, "power")
    net_send = method._request(request, "net_send")
    net_recv = method._request(request, "net_recv")
    try:
        summary_dict = {
            **_report_metadata(scene),
            "cpu_app": cpu_app,
            "cpu_sys": cpu_sys,
            "mem_total": mem_total,
            "mem_peak": mem_peak,
            "gpu": gpu,
            "fps": fps,
            "frame_stability": frame_stability,
            "tem": temperature,
            "current": current,
            "voltage": voltage,
            "power": power,
            "net_send": net_send,
            "net_recv": net_recv,
            "cpu_charts": f.getCpuLog(Platform.iOS, scene),
            "mem_charts": f.getMemLog(Platform.iOS, scene),
            "net_charts": f.getFlowLog(Platform.iOS, scene),
            "battery_charts": f.getBatteryLog(Platform.iOS, scene),
            "fps_charts": f.getFpsLog(Platform.iOS, scene),
            "gpu_charts": f.getGpuLog(Platform.iOS, scene),
        }
        path = f.make_ios_html(scene, summary_dict)
        result = {"status": 1, "msg": "success", "path": path}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/log", methods=["post", "get"])
def getLogData():
    """Get apm detailed data"""
    scene = method._request(request, "scene")
    target = method._request(request, "target")
    platform = method._request(request, "platform")
    try:
        handler = _log_data_handlers(platform, scene).get(target)
        result = handler() if handler else {"status": 0, "msg": "no target found"}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/log/compare", methods=["post", "get"])
def getLogCompareData():
    """Get apm detailed data"""
    scene1 = method._request(request, "scene1")
    scene2 = method._request(request, "scene2")
    target = method._request(request, "target")
    platform = method._request(request, "platform")
    try:
        if target in COMPARE_LOG_FILES:
            result = f.getLogCompare(scene1, scene2, COMPARE_LOG_FILES[target])
        else:
            handler = _log_compare_handlers(platform, scene1, scene2).get(target)
            result = handler() if handler else {"status": 0, "msg": "no target found"}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/log/compare_multi", methods=["post", "get"])
def getLogCompareMultiData():
    """Return one target's log data for 2-8 compared scenes."""
    scenes = _request_scenes()
    target = method._request(request, "target")
    platform = method._request(request, "platform")
    try:
        if not 2 <= len(scenes) <= 8:
            raise ValueError("scenes must contain 2-8 reports")
        payload = []
        for scene in scenes:
            handler = _log_data_handlers(platform, scene).get(target)
            if handler is None:
                raise ValueError("no target found: {}".format(target))
            payload.append({"scene": scene, "data": handler()})
        result = {"status": 1, "target": target, "scenes": payload}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/log/pk", methods=["post", "get"])
def getpkLogData():
    """Get apm detailed data"""
    scene = method._request(request, "scene")
    target1 = method._request(request, "target1")
    target2 = method._request(request, "target2")
    try:
        first = f.readLog(scene=scene, filename=f"{target1}.log")[0]
        second = f.readLog(scene=scene, filename=f"{target2}.log")[0]
        result = {"status": 1, "first": first, "second": second}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/remove/report", methods=["post", "get"])
def removeReport():
    """Remove test report record"""
    try:
        scenes = _request_scenes()
        if not scenes:
            raise ValueError("scene is required")
        removed, failed = _remove_report_scenes(scenes)
        result = {
            "status": 0 if failed else 1,
            "removed": removed,
            "failed": failed,
        }
        if failed:
            result["msg"] = "; ".join(
                f"{item['scene']}: {item['msg']}" for item in failed
            )
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@report_api.route("/apm/video/<scene>", methods=["GET"])
def get_video(scene):
    """Stream video file for analysis page"""
    video_path = os.path.join(f.report_dir, scene, "record.mp4")
    if not os.path.exists(video_path):
        return jsonify({"error": "Video not found"}), 404
    return send_file(video_path, mimetype="video/mp4", conditional=True)
