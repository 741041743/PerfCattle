import datetime
import json
import requests
from flask import Blueprint, request, g
from logzero import logger
from perfcattle import __version__
from perfcattle.application import PerfCattleService
from perfcattle.application.samplers import (
    empty_memory_detail,
    parse_process,
    read_gpu_stats,
    read_memory_detail,
    sample_battery,
    sample_cpu,
    sample_cpu_core,
    sample_disk,
    sample_energy,
    sample_file_io,
    sample_fps,
    sample_gpu,
    sample_gpu_stats,
    sample_memory,
    sample_memory_detail,
    sample_network,
    sample_thermal,
    target_collector_kwargs,
)
from perfcattle.core.platform import Platform
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.device.manager import Devices
from perfcattle.report.manager import ReportStore
from perfcattle.tools.http_utils import Method
from perfcattle.collector.cpu import CPU
from perfcattle.collector.memory import Memory
from perfcattle.collector.network import Network
from perfcattle.collector.fps import FPS
from perfcattle.collector.battery import Battery
from perfcattle.collector.gpu import GPU
from perfcattle.collector.gpu_stats import create_gpu_stats
from perfcattle.collector.energy import Energy
from perfcattle.collector.disk import Disk
from perfcattle.collector.file_io import FileIO
from perfcattle.collector.thermal import ThermalSensor
from perfcattle.collector.base import Target
from perfcattle.collector.ios_perf import IOSPerformance, IOSRecoveryExhausted
from perfcattle.collector.pk import CPU_PK, MEM_PK, Flow_PK, FileIO_PK, FPS_PK
from perfcattle.service.unity_capture import unity_capture

apm_api = Blueprint("apm_api", __name__)

d = Devices()
f = ReportStore()
method = Method()
service = PerfCattleService(devices=d, store=f, unity=unity_capture)


def _service():
    """Bind the shared facade to this module's (patchable) collaborators."""
    service.devices = d
    service.store = f
    service.unity = unity_capture
    return service

# 采集失败的明细每秒都会重复一次（例如 GPU 节点无权限）。同一设备同一原因
# 只在日志里展开一次，其余降到 debug，避免把运行日志刷爆。
_SAMPLE_ERROR_SEEN = {}
_SAMPLE_ERROR_REPEAT_SECONDS = 300


def log_sample_error(scope, device, error):
    key = (scope, device, str(error))
    now = datetime.datetime.now()
    last = _SAMPLE_ERROR_SEEN.get(key)
    _SAMPLE_ERROR_SEEN[key] = now
    if last is not None and (now - last).total_seconds() < _SAMPLE_ERROR_REPEAT_SECONDS:
        logger.debug("%s sampling failed on %s: %s", scope, device, error)
        return
    logger.warning("%s sampling failed on %s: %s", scope, device, error)


def _ios_sampling_error(exc):
    return {"status": 0, "msg": str(exc), "retryable": not isinstance(exc, IOSRecoveryExhausted)}


@apm_api.before_request
def _begin_ios_sample():
    if request.values.get("platform") == Platform.iOS and request.path in (
        "/apm/cpu", "/apm/mem", "/apm/fps", "/apm/gpu", "/apm/network",
        "/apm/battery", "/apm/disk", "/apm/energy",
    ):
        try:
            IOSPerformance.begin_request(
                request.values.get("process", ""), request.values.get("process_start", ""),
                request.values.get("network_process", ""), request.values.get("network_process_start", ""),
            )
            g.ios_sample_active = True
        except RuntimeError as exc:
            return {"status": 0, "msg": str(exc), "retryable": False}


@apm_api.teardown_request
def _end_ios_sample(error):
    if g.pop("ios_sample_active", False):
        IOSPerformance.end_request()


def _request_optional(name):
    if name in request.form:
        return request.form[name]
    if name in request.args:
        return request.args[name]
    return None


def _request_bool(name, default=False):
    value = _request_optional(name)
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _pk_context(model, pkgname, device):
    if model not in ("2-devices", "2-app"):
        return None

    pkg_names = [pkgname] if model == "2-devices" else pkgname.split(",")
    devices = device.split(",")
    device_id1 = d.getIdbyDevice(devices[0], Platform.Android)
    device_id2 = d.getIdbyDevice(devices[1], Platform.Android)
    return pkg_names, device_id1, device_id2


@apm_api.route("/apm/settings", methods=["post", "get"])
def setSettings():
    """Persist APM settings to local file."""
    values = request.form if request.method == "POST" else request.args
    if not values:
        return {"status": 1, "settings": ApmSettingsCache.load()}
    return {"status": 1, "settings": ApmSettingsCache.save(values)}


@apm_api.route("/apm/selection", methods=["post", "get"])
def apmSelection():
    """Persist APM target selection to local file."""
    try:
        if request.method == "GET":
            return {"status": 1, "cache": _service().load_selection()}

        platform = request.form.get("platform") or request.args.get("platform")
        device = request.form.get("device") or request.args.get("device")
        package_name = _request_optional("packageName")
        process_name = _request_optional("processName")
        if not platform or not device:
            return {"status": 1, "cache": _service().load_selection()}
        if package_name is not None and not str(package_name).strip():
            return {"status": 1, "cache": _service().load_selection()}
        cache = _service().save_selection(
            platform=platform,
            device=device,
            package_name=package_name,
            process_name=process_name,
            ios_targets=(json.loads(request.values["iosTargets"])
                         if platform == Platform.iOS and "iosTargets" in request.values
                         else None),
        )
        return {"status": 1, "cache": cache}
    except Exception as e:
        logger.exception(e)
        return {"status": 0, "msg": str(e)}


@apm_api.route("/perfcattle/version", methods=["post", "get"])
def version():
    try:
        pypi = json.loads(
            requests.get(url="https://pypi.org/pypi/perfcattle/json", timeout=3).text
        )
        latest = (pypi.get("info") or {}).get("version")
        if not latest:
            # Package absent from PyPI or an unexpected payload: not an error.
            return {"status": 0, "msg": "version unavailable"}
        result = {
            "status": 1,
            "lastest_version": latest,
            "current_version": __version__,
        }
    except Exception as e:
        logger.debug(e)
        result = {"status": 0, "msg": str(e)}
    return result


@apm_api.route("/apm/initialize", methods=["post", "get"])
def initialize():
    """initialize apm env"""
    try:
        _service().initialize()
        result = {"status": 1, "msg": "initialize env success"}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result


@apm_api.route("/apm/cpu", methods=["post", "get"])
def getCpuRate():
    """get process cpu rate"""
    model = method._request(request, "model")
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    try:
        pk_context = _pk_context(model, pkgname, device)
        if pk_context:
            pkgNameList, deviceId1, deviceId2 = pk_context
            cpu = CPU_PK(
                pkgNameList=pkgNameList, deviceId1=deviceId1, deviceId2=deviceId2
            )
            first, second = cpu.getAndroidCpuRate()
            result = {"status": 1, "first": first, "second": second}
        else:
            process = method._request(request, "process")
            deviceId = d.getIdbyDevice(device, platform)
            values = sample_cpu(
                pkgname, deviceId, platform, process, cpu_cls=CPU
            )
            result = {
                "status": 1,
                "appCpuRate": values["appCpuRate"],
                "systemCpuRate": values["systemCpuRate"],
            }
    except Exception as e:
        logger.error("get cpu failed")
        logger.exception(e)
        if platform == Platform.iOS:
            return _ios_sampling_error(e)
        result = {
            "status": 1,
            "appCpuRate": 0,
            "systemCpuRate": 0,
            "first": 0,
            "second": 0,
        }
    return result


@apm_api.route("/apm/corecpu", methods=["post", "get"])
def getCoreCpuRate():
    """get process cpu core rate"""
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    cores = method._request(request, "cores")
    process = method._request(request, "process")
    try:
        cores = int(cores)
        deviceId = d.getIdbyDevice(device, platform)
        values = sample_cpu_core(
            pkgname, deviceId, platform, process, cores=cores, cpu_cls=CPU
        )
        result = {"status": 1, "coreCpuRate": values["coreCpuRate"]}
    except Exception as e:
        logger.error("get core cpu failed")
        logger.exception(e)
        try:
            count = int(cores)
        except (TypeError, ValueError):
            count = 0
        result = {
            "status": 1,
            "coreCpuRate": [0 for _ in range(max(count, 0))],
        }
    return result


@apm_api.route("/apm/mem", methods=["post", "get"])
def getMemory():
    """get memery data"""
    model = method._request(request, "model")
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    try:
        pk_context = _pk_context(model, pkgname, device)
        if pk_context:
            pkgNameList, deviceId1, deviceId2 = pk_context
            mem = MEM_PK(
                pkgNameList=pkgNameList, deviceId1=deviceId1, deviceId2=deviceId2
            )
            first, second = mem.getProcessMemory()
            result = {"status": 1, "first": first, "second": second}
        else:
            process = method._request(request, "process")
            deviceId = d.getIdbyDevice(device, platform)
            values = sample_memory(
                pkgname, deviceId, platform, process, memory_cls=Memory
            )
            result = {
                "status": 1,
                "totalPass": values["totalPass"],
                "swapPass": values["swapPass"],
            }
    except Exception as e:
        logger.error("get memory data failed")
        logger.exception(e)
        if platform == Platform.iOS:
            return _ios_sampling_error(e)
        result = {
            "status": 1,
            "totalPass": 0,
            "nativePass": 0,
            "dalvikPass": 0,
            "first": 0,
            "second": 0,
        }
    return result


@apm_api.route("/apm/mem/detail", methods=["post", "get"])
def getMemoryDetail():
    """get memery detail data"""
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    process = method._request(request, "process")
    try:
        deviceId = d.getIdbyDevice(device, platform)
        values = sample_memory_detail(
            pkgname, deviceId, platform, process, memory_cls=Memory
        )
        result = {
            "status": 1,
            "available": values["available"],
            "memory_detail": values["memory_detail"],
        }
    except Exception as e:
        logger.error("get memory detail data failed")
        logger.exception(e)
        result = {
            "status": 1,
            "available": False,
            "memory_detail": empty_memory_detail(),
            "msg": str(e),
        }
    return result


@apm_api.route("/apm/set/network", methods=["post", "get"])
def setNetWorkData():
    """set network data"""
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    wifi_switch = method._request(request, "wifi_switch")
    type = method._request(request, "type")
    process = method._request(request, "process")
    try:
        wifi = False if wifi_switch == "false" else True
        deviceId = d.getIdbyDevice(device, platform)
        network = Network.getObject(
            **target_collector_kwargs(pkgname, deviceId, platform, process)
        )
        data = network.setAndroidNet(wifi=wifi)
        if data[0] is not None and data[1] is not None:
            f.record_net(type, data[0], data[1])
        result = {"status": 1, "msg": "set network data success"}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": "set network data failed"}
    return result


@apm_api.route("/apm/network", methods=["post", "get"])
def getNetWorkData():
    """get network data"""
    model = method._request(request, "model")
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    wifi_switch = method._request(request, "wifi_switch")
    try:
        wifi = False if wifi_switch == "false" else True
        pk_context = _pk_context(model, pkgname, device)
        if pk_context:
            pkgNameList, deviceId1, deviceId2 = pk_context
            network = Flow_PK(
                pkgNameList=pkgNameList, deviceId1=deviceId1, deviceId2=deviceId2
            )
            first, second = network.getNetWorkData()
            result = {"status": 1, "first": first, "second": second}
        else:
            process = method._request(request, "process")
            deviceId = d.getIdbyDevice(device, platform)
            values = sample_network(
                pkgname, deviceId, platform, process, wifi=wifi,
                network_cls=Network, no_log=False,
            )
            result = {
                "status": 1,
                "upflow": values["upflow"],
                "downflow": values["downflow"],
                "source": values["source"],
                "scope": values["scope"],
                "sample_time": values["sample_time"],
                "fallback_reason": values["fallback_reason"],
            }
    except Exception as e:
        logger.error("get network data failed")
        logger.exception(e)
        if platform == Platform.iOS:
            return _ios_sampling_error(e)
        result = {
            "status": 1,
            "upflow": None,
            "downflow": None,
            "first": None,
            "second": None,
            "source": None,
            "scope": None,
            "sample_time": None,
            "fallback_reason": str(e),
        }
    return result


@apm_api.route("/apm/set/file_io", methods=["post", "get"])
def setFileIOData():
    """set file io baseline"""
    model = _request_optional("model") or "normal"
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    process = _request_optional("process") or ""
    try:
        pk_context = _pk_context(model, pkgname, device)
        if pk_context:
            pkgNameList, deviceId1, deviceId2 = pk_context
            file_io = FileIO_PK(pkgNameList, deviceId1, deviceId2)
            file_io.setAndroidFileIO()
        else:
            deviceId = d.getIdbyDevice(device, platform)
            file_io = FileIO.getObject(
                **target_collector_kwargs(pkgname, deviceId, platform, process)
            )
            file_io.setAndroidFileIO()
        result = {
            "status": 1,
            "msg": "set file io data success",
            "source": getattr(file_io, "last_source", None),
            "scope": getattr(file_io, "last_scope", None),
        }
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": "set file io data failed"}
    return result


@apm_api.route("/apm/file_io", methods=["post", "get"])
def getFileIOData():
    """get process file read/write delta"""
    model = _request_optional("model") or "normal"
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    process = _request_optional("process") or ""
    try:
        pk_context = _pk_context(model, pkgname, device)
        if pk_context:
            pkgNameList, deviceId1, deviceId2 = pk_context
            file_io = FileIO_PK(pkgNameList, deviceId1, deviceId2)
            first, second = file_io.getFileIOData()
            result = {
                "status": 1,
                "first_read": first[0],
                "first_write": first[1],
                "second_read": second[0],
                "second_write": second[1],
                "first_sample_time": file_io.last_sample_times[0],
                "second_sample_time": file_io.last_sample_times[1],
            }
        else:
            deviceId = d.getIdbyDevice(device, platform)
            values = sample_file_io(
                pkgname, deviceId, platform, process, file_io_cls=FileIO,
                no_log=False,
            )
            result = {
                "status": 1,
                "read": values["read"],
                "write": values["write"],
                "sample_time": values["sample_time"],
                "source": values["source"],
                "scope": values["scope"],
                "fallback_reason": values["fallback_reason"],
            }
    except Exception as e:
        logger.error("get file io data failed")
        logger.exception(e)
        result = {
            "status": 1,
            "read": None,
            "write": None,
            "first_read": None,
            "first_write": None,
            "second_read": None,
            "second_write": None,
            "sample_time": None,
            "first_sample_time": None,
            "second_sample_time": None,
            "source": None,
            "scope": None,
            "fallback_reason": str(e),
        }
    return result


@apm_api.route("/apm/fps", methods=["post", "get"])
def getFps():
    """get fps data"""
    model = method._request(request, "model")
    platform = method._request(request, "platform")
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    surv = method._request(request, "surv")
    try:
        surfaceview = False if surv == "false" else True
        pk_context = _pk_context(model, pkgname, device)
        if pk_context:
            pkgNameList, deviceId1, deviceId2 = pk_context
            fps = FPS_PK(
                pkgNameList=pkgNameList,
                deviceId1=deviceId1,
                deviceId2=deviceId2,
                surfaceview=surfaceview,
            )
            first, second = fps.getFPS()
            result = {"status": 1, "first": first, "second": second}
        else:
            deviceId = d.getIdbyDevice(device, platform)
            values = sample_fps(
                pkgname, deviceId, platform, surfaceview=surfaceview,
                fps_cls=FPS,
            )
            result = {
                "status": 1,
                "fps": values["fps"],
                "jank": values["jank"],
            }
            if "status" in values:
                result["metric_status"] = values["status"]
            if values.get("error"):
                result["msg"] = values["error"]
    except Exception as e:
        logger.error("get fps failed")
        logger.exception(e)
        if platform == Platform.iOS:
            return _ios_sampling_error(e)
        result = {"status": 1, "fps": 0, "jank": 0, "first": 0, "second": 0}
    return result


@apm_api.route("/apm/battery", methods=["post", "get"])
def getBattery():
    """get Battery data"""
    platform = method._request(request, "platform")
    device = method._request(request, "device")
    try:
        deviceId = d.getIdbyDevice(device, platform)
        values = sample_battery(deviceId, platform, battery_cls=Battery)
        if platform == Platform.Android:
            result = {
                "status": 1,
                "level": values["level"],
                "temperature": values["temperature"],
            }
        else:
            result = {
                "status": 1,
                "temperature": values["temperature"],
                "current": values["current"],
                "voltage": values["voltage"],
                "power": values["power"],
            }
    except Exception as e:
        logger.exception(e)
        result = {
            "status": 1,
            "level": 0,
            "temperature": 0,
            "current": 0,
            "voltage": 0,
            "power": 0,
        }
    return result


@apm_api.route("/apm/gpu", methods=["post", "get"])
def getGpu():
    """get gpu data"""
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    platform = method._request(request, "platform")
    try:
        deviceId = d.getIdbyDevice(device, platform)
        values = sample_gpu(
            pkgname, deviceId, platform, gpu_cls=GPU
        )
        result = {"status": 1, "gpu": values["gpu"]}
        if values.get("error"):
            result["msg"] = values["error"]
    except Exception as e:
        log_sample_error("gpu", device, e)
        if platform == Platform.iOS:
            return _ios_sampling_error(e)
        # Do not fabricate 0%: a null point leaves a gap in the curve while
        # still letting the page keep polling. ``msg`` tells the page why the
        # curve is empty instead of silently drawing a flat zero line.
        result = {"status": 1, "gpu": None, "msg": str(e)}
    return result


@apm_api.route("/apm/gpu/stats", methods=["post", "get"])
def getGpuStats():
    """get extended gpu data: clock, bus, temperature, memory, bandwidth"""
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    platform = method._request(request, "platform")
    try:
        if platform != Platform.Android:
            result = {"status": 1, "data": {}, "msg": "not support ios"}
        else:
            process = _request_optional("process")
            pid = parse_process(process)[0]
            deviceId = d.getIdbyDevice(device, platform)
            values = sample_gpu_stats(
                pkgname, deviceId, platform, pid=pid,
                gpu_stats_factory=create_gpu_stats, store=f,
            )
            result = {"status": 1, "data": values["data"]}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e), "data": {}}
    return result


@apm_api.route("/apm/energy", methods=["post", "get"])
def getEnergy():
    """get energy data"""
    pkgname = method._request(request, "pkgname")
    device = method._request(request, "device")
    platform = method._request(request, "platform")
    try:
        deviceId = d.getIdbyDevice(device, platform)
        values = sample_energy(deviceId, pkgname, energy_cls=Energy)
        result = {"status": 1, "value": values["value"]}
    except (RuntimeError, TimeoutError) as exc:
        return _ios_sampling_error(exc)
    except Exception as e:
        logger.exception(e)
        value = {
            "energy.overhead": 0,
            "energy.version": 0,
            "energy.gpu.cost": 0,
            "energy.cpu.cost": 0,
            "energy.appstate.cost": 0,
            "energy.thermalstate.cost": 0,
            "energy.networking.cost": 0,
            "energy.cost": 0,
            "energy.display.cost": 0,
            "energy.location.cost": 0,
        }
        result = {"status": 1, "value": value}
    return result


@apm_api.route("/apm/disk", methods=["post", "get"])
def getDisk():
    """get disk data"""
    device = method._request(request, "device")
    platform = method._request(request, "platform")
    try:
        deviceId = d.getIdbyDevice(device, platform)
        values = sample_disk(deviceId, platform, disk_cls=Disk)
        result = {
            "status": 1,
            "available": values["available"],
            "used": values["used"],
            "free": values["free"],
        }
    except Exception as e:
        logger.exception(e)
        result = {"status": 1, "available": False, "used": None, "free": None,
                  "msg": str(e)}
    return result


@apm_api.route("/apm/set/disk", methods=["post", "get"])
def setDiskData():
    """set disk data"""
    platform = method._request(request, "platform")
    device = method._request(request, "device")
    try:
        deviceId = d.getIdbyDevice(device, platform)
        disk = Disk.getObject(deviceId=deviceId, platform=platform)
        disk.setInitialDisk()
        result = {"status": 1, "msg": "set disk data success"}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": "set disk data failed"}
    return result


@apm_api.route("/apm/set/thermal", methods=["post", "get"])
def setThermalData():
    """set thermal data"""
    platform = method._request(request, "platform")
    device = method._request(request, "device")
    try:
        deviceId = d.getIdbyDevice(device, platform)
        thermal = ThermalSensor.getObject(deviceId=deviceId, platform=platform)
        thermal.setInitalThermalTemp()
        result = {"status": 1, "msg": "set thermal data success"}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": "set thermal data failed"}
    return result


@apm_api.route("/apm/thermal", methods=["post", "get"])
def getThermal():
    """get thermal sensor data"""
    platform = method._request(request, "platform")
    device = method._request(request, "device")
    no_log = _request_bool("noLog", True)
    try:
        deviceId = d.getIdbyDevice(device, platform)
        values = sample_thermal(
            deviceId, platform, no_log=no_log, thermal_cls=ThermalSensor
        )
        result = {
            "status": 1,
            "available": values["available"],
            "sensors": values["sensors"],
        }
    except Exception as e:
        logger.exception(e)
        result = {"status": 1, "available": False, "sensors": [], "msg": str(e)}
    return result


@apm_api.route("/apm/collect", methods=["post", "get"])
def apmCollect():
    """apm common api"""
    platform = method._request(request, "platform")
    deviceid = method._request(request, "deviceid")
    pkgname = method._request(request, "pkgname")
    target = method._request(request, "target")
    process = _request_optional("process")
    try:
        match target:
            case Target.CPU:
                values = sample_cpu(
                    pkgname, deviceid, platform, process, cpu_cls=CPU,
                    no_log=True,
                )
                result = {
                    "status": 1,
                    "appCpuRate": values["appCpuRate"],
                    "systemCpuRate": values["systemCpuRate"],
                }
            case Target.Memory:
                values = sample_memory(
                    pkgname, deviceid, platform, process, memory_cls=Memory,
                    no_log=True,
                )
                result = {
                    "status": 1,
                    "totalPass": values["totalPass"],
                    "swapPass": values["swapPass"],
                }
            case Target.MemoryDetail:
                if platform == Platform.Android:
                    data = read_memory_detail(
                        pkgname, deviceid, platform, process,
                        memory_cls=Memory, no_log=True,
                    )
                    result = {"status": 1, "data": data}
                else:
                    result = {"status": 0, "msg": "not support ios"}
            case Target.Network:
                values = sample_network(
                    pkgname, deviceid, platform, process, wifi=True,
                    network_cls=Network, no_log=True,
                )
                result = {
                    "status": 1,
                    "upflow": values["upflow"],
                    "downflow": values["downflow"],
                }
            case Target.FileIO:
                values = sample_file_io(
                    pkgname, deviceid, platform, process, file_io_cls=FileIO,
                    no_log=True,
                )
                result = {
                    "status": 1,
                    "read": values["read"],
                    "write": values["write"],
                    "sample_time": values["sample_time"],
                }
            case Target.FPS:
                values = sample_fps(
                    pkgname, deviceid, platform, surfaceview=True,
                    fps_cls=FPS, no_log=True,
                )
                result = {
                    "status": 1,
                    "fps": values["fps"],
                    "jank": values["jank"],
                }
            case Target.Battery:
                values = sample_battery(
                    deviceid, platform, battery_cls=Battery, no_log=True
                )
                if platform == "Android":
                    result = {
                        "status": 1,
                        "level": values["level"],
                        "temperature": values["temperature"],
                    }
                else:
                    result = {
                        "status": 1,
                        "temperature": values["temperature"],
                        "current": values["current"],
                        "voltage": values["voltage"],
                        "power": values["power"],
                    }
            case Target.GPU:
                values = sample_gpu(
                    pkgname, deviceid, platform, gpu_cls=GPU
                )
                result = {"status": 1, "gpu": values["gpu"]}
            case Target.GPU_STATS:
                pid = parse_process(process)[0]
                data = read_gpu_stats(
                    pkgname, deviceid, platform, pid=pid,
                    gpu_stats_factory=create_gpu_stats,
                )
                result = {"status": 1, "data": data}
            case _:
                result = {"status": 0, "msg": "no this target"}
    except Exception as e:
        logger.exception(e)
        result = {"status": 0, "msg": str(e)}
    return result
