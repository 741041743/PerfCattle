"""Flask-free application service facade for the desktop UI."""
from perfcattle.application.events import AppEvent, EventBus
from perfcattle.application.models import (
    DEFAULT_METRICS,
    CaptureOptions,
    DeviceInfo,
    ReportData,
    ReportInfo,
    SessionInfo,
    TargetInfo,
)
from perfcattle.application.service import (
    PerfCattleService,
    android_process,
    build_html_summary,
    build_log_compare_handlers,
    build_log_data_handlers,
    clear_collector_sessions,
    parse_process,
    remove_report_scenes,
    report_metadata,
    report_metadata_from_result,
    resolve_scene_dir,
    target_collector_kwargs,
)

__all__ = [
    "AppEvent",
    "CaptureOptions",
    "DEFAULT_METRICS",
    "DeviceInfo",
    "EventBus",
    "PerfCattleService",
    "ReportData",
    "ReportInfo",
    "SessionInfo",
    "TargetInfo",
    "android_process",
    "build_html_summary",
    "build_log_compare_handlers",
    "build_log_data_handlers",
    "clear_collector_sessions",
    "parse_process",
    "remove_report_scenes",
    "report_metadata",
    "report_metadata_from_result",
    "resolve_scene_dir",
    "target_collector_kwargs",
]
