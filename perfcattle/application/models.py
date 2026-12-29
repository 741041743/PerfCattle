"""Typed data models for the application service facade."""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from perfcattle.core.platform import Platform

# Metric names supported by the background APM sampler. Used as the default
# set when ``CaptureOptions.metrics`` is ``None``.
DEFAULT_METRICS = (
    "cpu",
    "cpu_core",
    "memory",
    "memory_detail",
    "fps",
    "gpu",
    "gpu_stats",
    "network",
    "battery",
    "disk",
    "file_io",
    "thermal",
    "energy",
)


@dataclass
class DeviceInfo:
    """One connected device.

    ``display_name`` uses the same format the Flask routes have always exposed
    (``"serial(Model)"`` on Android, the UDID on iOS). ``packages`` and
    ``detail`` are populated for the first device returned by ``list_devices``
    (matching ``/device/info``); the other entries leave them empty so listing
    devices does not run ``pm list packages`` for every serial.
    """

    device_id: str
    platform: str = Platform.Android
    name: str = ""
    display_name: str = ""
    packages: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TargetInfo:
    """Resolved APM collection target returned by ``select_target``."""

    platform: str
    device: str
    device_id: str
    package: str
    process: str | None = None
    pid: str | None = None
    process_name: str | None = None
    selection: dict = field(default_factory=dict)

    @property
    def package_name(self) -> str:
        return self.package

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CaptureOptions:
    """Options for a background APM capture session.

    ``metrics`` toggles individual samplers. ``None`` enables every default
    metric; an explicit mapping enables only the keys whose value is truthy.
    The sampler still skips metrics that are not meaningful for the platform
    (for example ``energy`` on Android, or ``memory_detail`` on iOS).
    """

    platform: str = Platform.Android
    device: str = ""
    package: str = ""
    process: str | None = None
    interval: float = 1.0
    model: str = "normal"
    metrics: dict[str, bool] | None = None
    wifi: bool = True
    surfaceview: bool = True
    record: bool = False
    thermal: bool = False
    baselines: bool = True
    cores: int = 0
    record_options: dict = field(default_factory=dict)
    process_start: str = ""
    network_process: str = ""
    network_process_start: str = ""

    def enabled_metrics(self) -> dict[str, bool]:
        if self.metrics is None:
            return {name: True for name in DEFAULT_METRICS}
        unknown = sorted(set(self.metrics) - set(DEFAULT_METRICS))
        if unknown:
            raise ValueError(
                "unknown metric toggle(s): {}".format(", ".join(unknown))
            )
        return {
            name: bool(enabled)
            for name, enabled in self.metrics.items()
            if enabled
        }

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SessionInfo:
    """Snapshot of a running (or just-stopped) APM capture session."""

    platform: str = ""
    device: str = ""
    device_id: str = ""
    package: str = ""
    process: str | None = None
    pid: str | None = None
    process_name: str | None = None
    interval: float = 1.0
    started_at: float = field(default_factory=time.time)
    scene: str | None = None
    running: bool = True
    metrics: list[str] = field(default_factory=list)

    @property
    def is_running(self) -> bool:
        return self.running

    @property
    def stopped(self) -> bool:
        return not self.running

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ReportInfo:
    """Metadata for one report scene directory."""

    scene: str = ""
    app: str = ""
    platform: str = ""
    model: str = "normal"
    devices: str = ""
    ctime: str = ""
    video: int = 0
    cores: int = 0
    process: str = ""
    process_start: str = ""
    network_process: str = ""
    network_process_start: str = ""
    path: str = ""
    report_type: str = ""
    health: str = ""
    anomaly_count: int | None = None
    completeness: dict = field(default_factory=dict)
    summary: str = ""
    fps_p1: float | None = None
    cpu_p95: float | None = None
    cpu_p95_unit: str = ""
    memory_peak: float | None = None
    memory_peak_unit: str = ""
    fingerprint: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ReportData:
    """Everything the desktop UI needs to render an archived report scene."""

    scene: str
    path: str = ""
    metadata: dict = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    logs: dict[str, dict] = field(default_factory=dict)
    captures: list[dict] = field(default_factory=list)
    time_range: dict = field(default_factory=dict)
    presentation: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)
