# -*- encoding: utf-8 -*-
"""Local cache for APM page settings."""
from __future__ import annotations

import json
import os
import tempfile
import threading

from logzero import logger

from perfcattle.core import runtime_paths

# Flask 的请求线程可能同时写入（例如切换语言与勾选指标），
# 串行化「读-改-写」，避免后一次保存覆盖前一次。
_SAVE_LOCK = threading.Lock()


class ApmSettingsCache:
    """Persist settings panel values across PerfCattle restarts."""

    CONFIG_DIR = str(runtime_paths.config_dir())
    CACHE_PATH = os.path.join(CONFIG_DIR, "apm_settings.json")
    METRICS_DEFAULTS_VERSION = "2"
    EXPANDED_DEFAULT_METRICS = (
        "collectGpuStats",
        "collectBattery",
        "collectMemoryDetail",
        "collectThermal",
        "collectCpuCore",
        "collectDisk",
    )
    DEFAULTS = {
        "language": "cn",
        "platform": "Android",
        "cpuWarning": 0,
        "memWarning": 0,
        "fpsWarning": 0,
        "netdataRecvWarning": 0,
        "netdataSendWarning": 0,
        "betteryWarning": 0,
        "gpuWarning": 0,
        "duration": 0,
        "perfcattle_host": "",
        "host_switch": "0",
        "recordMaxSize": "720",
        "recordMaxFps": "60",
        "recordVideoBitRate": "4M",
        "recordNoAudio": "1",
        "defaultPackageName": "",
        "defaultProcessName": "",
        "collectCpu": "1",
        "collectMemory": "1",
        "collectNetwork": "1",
        "collectNetworkWifi": "1",
        "collectFileIO": "1",
        "collectFps": "1",
        "collectFpsSurfaceView": "1",
        "collectRecordScreen": "0",
        "collectGpu": "1",
        "collectGpuStats": "1",
        "collectBattery": "1",
        "collectMemoryDetail": "1",
        "collectThermal": "1",
        "collectCpuCore": "1",
        "collectDisk": "1",
        "collectEnergy": "0",
        "collectUnity": "0",
        "unityDeepProfiling": "0",
        "unityAreas": "",
        "metricsDefaultsVersion": "2",
    }

    @classmethod
    def load(cls):
        settings = dict(cls.DEFAULTS)
        try:
            with open(cls.CACHE_PATH, "r", encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError:
            return settings
        except Exception as exc:
            logger.warning("load apm settings cache failed: %s", exc)
            return settings

        if isinstance(data, dict):
            for key in cls.DEFAULTS:
                value = data.get(key)
                if value not in (None, "NaN"):
                    settings[key] = value
            version = str(data.get("metricsDefaultsVersion") or "").strip()
            if version != cls.METRICS_DEFAULTS_VERSION:
                for key in cls.EXPANDED_DEFAULT_METRICS:
                    current = str(settings.get(key, "")).strip().lower()
                    if current in ("0", "false", "no", "off", ""):
                        settings[key] = cls.DEFAULTS.get(key, "1")
                settings["metricsDefaultsVersion"] = cls.METRICS_DEFAULTS_VERSION
        return settings

    @classmethod
    def save(cls, values):
        with _SAVE_LOCK:
            settings = cls.load()
            if values:
                for key in cls.DEFAULTS:
                    try:
                        value = values.get(key)
                    except AttributeError:
                        value = values[key] if key in values else None
                    if value is not None and str(value).strip().upper() != "NAN":
                        settings[key] = value
            settings["metricsDefaultsVersion"] = cls.METRICS_DEFAULTS_VERSION
            cls.save_all(settings)
        return settings

    @classmethod
    def save_all(cls, settings):
        settings = dict(settings or {})
        settings["metricsDefaultsVersion"] = cls.METRICS_DEFAULTS_VERSION
        cache_dir = os.path.dirname(os.path.abspath(cls.CACHE_PATH))
        os.makedirs(cache_dir, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            prefix=".apm_settings.", suffix=".json", dir=cache_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(settings, file, ensure_ascii=False, indent=2)
            os.replace(temp_path, cls.CACHE_PATH)
        except Exception:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise
