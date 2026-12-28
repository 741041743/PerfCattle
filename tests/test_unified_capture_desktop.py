# -*- coding: utf-8 -*-
"""Desktop bridge, LivePage and CaptureDetail tests for strict unified capture."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QThreadPool, Signal
from PySide6.QtWidgets import QApplication

from perfcattle.application.models import ReportData
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.service import DesktopService
from perfcattle.desktop.widgets.capture_detail import CaptureDetail
from perfcattle.report.unified_frames import archive_unified_frame
from perfcattle.unity.unified_capture import (
    UNIFIED_FRAME_FORMAT,
    validate_frame_debugger_document,
    validate_gpu_capture_document,
)
from tests.gpu_capture_helpers import write_capture_files
from tests.test_desktop_report_pages import _frame_document


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(predicate, timeout=4.0):
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while True:
        app.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


def _gpu_document():
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "vulkan",
        "adapter": {"vendor_id": 0, "device_id": 0, "description": "Adreno"},
        "frame": {"index": 7, "begin_ns": 1000, "end_ns": 4000},
        "resources": [{"id": 1, "kind": "buffer", "name": "buf"}],
        "events": [
            {"index": 0, "kind": "draw", "name": "vkCmdDraw", "timestamp_ns": 2000, "details": {}},
            {"index": 1, "kind": "present", "name": "QueuePresentKHR", "timestamp_ns": 4000, "details": {}},
        ],
        "warnings": [],
        "complete": True,
    }


def _unified_scene(tmp_path, *, normal=False):
    report_root = tmp_path / "report"
    scene = "unified_scene"
    scene_dir = report_root / scene
    scene_dir.mkdir(parents=True)
    staging = tmp_path / "staging"
    staging.mkdir()
    raw = staging / "unified_frame_tok.frame-debugger.raw"
    raw.write_bytes(b"raw")
    frame_doc = _frame_document()
    frame_doc.update(
        {
            "frame_hash": 424242,
            "event_count": len(frame_doc["events"]),
            "detail_count": len(frame_doc["events"]),
            "details_complete": True,
        }
    )
    js = staging / "unified_frame_tok.frame-debugger.json"
    js.write_text(json.dumps(frame_doc), encoding="utf-8")
    gpu_doc = _gpu_document()
    write_capture_files(
        scene_dir / "gpu" / "unified_frame_tok", gpu_doc, replay={"supported": False}
    )
    if normal:
        sync = {
            "mode": "normal_trigger_window",
            "status": "unverified",
            "reason": "PerfCattle Helper unavailable; same-frame identity is not proven",
            "helper": {
                "available": False,
                "paused": False,
                "step_count": 0,
                "step_confirmed": False,
            },
            "unity": validate_frame_debugger_document(frame_doc),
            "gpu": validate_gpu_capture_document(gpu_doc),
        }
    else:
        sync = {
            "mode": "strict_single_step",
            "status": "exact",
            "helper": {
                "available": True,
                "paused": True,
                "step_count": 1,
                "step_confirmed": True,
            },
            "unity": validate_frame_debugger_document(frame_doc),
            "gpu": validate_gpu_capture_document(gpu_doc),
        }
    archive_unified_frame(
        scene_dir,
        capture_token="tok",
        unity_result={"status": 1, "file": str(raw), "json_file": str(js), "assets": []},
        gpu_entry={"name": "unified_frame_tok"},
        sync=sync,
        api="vulkan",
        package="com.demo.game",
        device="serial-1",
        created_at="2026-12-28T10:00:00",
    )
    report = ReportData(scene=scene, path=str(report_root))
    return report, "unified_frame_tok.json"


# ------------------------------------------------------------ capture detail


def test_capture_detail_renders_unified_verification_and_both_sides(tmp_path):
    report, name = _unified_scene(tmp_path)
    detail = CaptureDetail()
    try:
        detail.set_capture(report, name)
        assert detail.error == ""
        assert detail.kind == "unified"
        assert detail.document is not None
        assert "严格综合帧" in detail.status_label.text()
        assert detail.notes_label.isHidden()
        assert detail.summary["status"] == "exact"
        assert detail.summary["frame_hash"] == 424242
        assert detail.summary["gpu_frame_index"] == 7
        assert "Unity frame_hash: 424242" in detail.summary_label.text()
        assert "GPU frame: #7" in detail.summary_label.text()

        table = detail.tables["unified_sync"]
        labels = [table.item(row, 0).text() for row in range(table.rowCount())]
        assert "校验状态" in labels
        assert "单步已确认" in labels
        assert "GPU 帧结束事件" in labels

        tab_titles = [detail.tabs.tabText(i) for i in range(detail.tabs.count())]
        assert tab_titles == ["同帧校验", "Unity 渲染语义", "GPU API 时间线"]
        unity_detail = detail.unified_unity_detail
        gpu_detail = detail.unified_gpu_detail
        assert unity_detail is not None and unity_detail.kind == "frame"
        assert unity_detail.error == ""
        assert unity_detail.tables["events"].rowCount() == 4
        assert gpu_detail is not None and gpu_detail.kind == "gpu"
        assert gpu_detail.error == ""
        assert gpu_detail.tables["events"].rowCount() == 2
    finally:
        detail.close()


def test_capture_detail_renders_normal_unified_with_warning(tmp_path):
    report, name = _unified_scene(tmp_path, normal=True)
    detail = CaptureDetail()
    try:
        detail.set_capture(report, name)
        assert detail.error == ""
        assert detail.kind == "unified"
        assert "普通综合帧" in detail.status_label.text()
        assert "普通综合帧" in detail.status_label.text()
        assert not detail.notes_label.isHidden()
        assert "same-frame identity is not proven" in detail.notes_label.text()
        table = detail.tables["unified_sync"]
        labels = [table.item(row, 0).text() for row in range(table.rowCount())]
        assert "校验说明" in labels
        assert detail.summary["status"] == "unverified"
        assert detail.unified_unity_detail.error == ""
        assert detail.unified_gpu_detail.error == ""
    finally:
        detail.close()


def test_capture_detail_rejects_unknown_sync_status_and_infers_unified(tmp_path):
    assert CaptureDetail._infer_kind({"format": UNIFIED_FRAME_FORMAT}) == "unified"

    detail = CaptureDetail()
    try:
        detail.set_document({"format": UNIFIED_FRAME_FORMAT, "sync": {"status": "bogus"}})
        assert detail.error
        assert detail.kind is None
    finally:
        detail.close()


# ------------------------------------------------------------ desktop bridge


class _FakeCore:
    def __init__(self):
        self.calls = []

    def subscribe(self, callback):
        return lambda: None

    def unified_android_frame_capture(self, platform, device, package, **kwargs):
        self.calls.append(("capture", platform, device, package, kwargs))
        return {"status": 1, "name": "unified_frame_tok.json"}

    def unified_trigger_android_capture(self):
        self.calls.append(("trigger",))
        return {"ok": True}

    def list_unified_captures(self):
        self.calls.append(("list",))
        return [{"scene": "run", "name": "unified_frame_tok.json", "kind": "unified"}]

    def load_unified_capture(self, scene, name):
        self.calls.append(("load", scene, name))
        return {"scene": scene, "name": name, "kind": "unified", "data": {}}


def test_desktop_service_unified_bridge_forwards_arguments():
    core = _FakeCore()
    service = DesktopService(core=core)
    cancel_event = threading.Event()
    result = service.unified_android_frame_capture(
        "Android",
        "Pixel",
        "com.demo.game",
        api="gles",
        timeout=12.0,
        activity=".MainActivity",
        options={"attach_last_report": False},
        cancel_event=cancel_event,
        frame_debugger_timeout=5.0,
    )
    assert result["status"] == 1
    assert core.calls[0] == (
        "capture",
        "Android",
        "Pixel",
        "com.demo.game",
        {
            "api": "gles",
            "timeout": 12.0,
            "activity": ".MainActivity",
            "options": {"attach_last_report": False},
            "frame_debugger_timeout": 5.0,
            "cancel_event": cancel_event,
        },
    )
    assert service.unified_trigger_android_capture() == {"ok": True}
    assert service.list_unified_captures()[0]["kind"] == "unified"
    assert service.load_unified_capture("run", "unified_frame_tok.json")["kind"] == "unified"
    assert [call[0] for call in core.calls] == ["capture", "trigger", "list", "load"]


# ------------------------------------------------------------ live page UI


class _LiveCore:
    is_running = False
    is_stopping = False

    def subscribe(self, callback):
        return lambda: None

    def unity_start(self, *args, **kwargs):
        return {"status": 1}

    def list_unity_captures(self, kind):
        return []

    def list_unified_captures(self):
        return []


class _FakeUnifiedService(QObject):
    eventReceived = Signal(object)
    errorOccurred = Signal(str)

    def __init__(self, tmp_path, parent=None):
        super().__init__(parent)
        self.core = _LiveCore()
        self.is_closed = False
        self.is_active = False
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)
        self.calls = []
        self.trigger_calls = []
        self.trigger_event = threading.Event()
        self.started = threading.Event()
        self.cancel_event = None
        self.tmp_path = tmp_path

    def gpu_capture_android_frame(self, *args, **kwargs):
        raise RuntimeError("not used in unified UI test")

    def unity_arm(self, *args, **kwargs):
        return {"status": 1}

    def unity_wait(self, *args, **kwargs):
        return {"status": 1}

    def unity_start(self, *args, **kwargs):
        return {"status": 1}

    def unity_disarm(self, *args, **kwargs):
        return {"status": 1}

    def list_unity_captures(self, kind):
        return []

    def unified_android_frame_capture(
        self,
        platform,
        device,
        package,
        api="auto",
        timeout=30.0,
        activity=None,
        options=None,
        cancel_event=None,
        frame_debugger_timeout=10.0,
    ):
        self.calls.append(
            {
                "platform": platform,
                "device": device,
                "package": package,
                "api": api,
                "timeout": timeout,
                "options": dict(options or {}),
                "cancel_event": cancel_event,
            }
        )
        self.cancel_event = cancel_event
        self.started.set()
        self.eventReceived.emit(
            {
                "kind": "capture_progress",
                "payload": {
                    "scope": "unified",
                    "phase": "armed",
                    "action": "unified_capture",
                    "platform": "Android",
                    "api": "vulkan",
                    "helper_available": True,
                },
            }
        )
        while not self.trigger_event.wait(0.01):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Android unified capture cancelled")
        return {
            "status": 1,
            "format": UNIFIED_FRAME_FORMAT,
            "name": "unified_frame_tok.json",
            "scene": "unified_scene",
            "api": "vulkan",
            "sync": {
                "status": "exact",
                "unity": {"frame_hash": 424242},
                "gpu": {"frame_index": 7},
            },
        }

    def unified_trigger_android_capture(self):
        self.trigger_calls.append(True)
        self.trigger_event.set()
        return {"ok": True}

    def list_unified_captures(self):
        return []

    def close(self):
        self.is_closed = True


def test_live_page_unified_arm_trigger_and_cancel(tmp_path):
    service = _FakeUnifiedService(tmp_path)
    page = LivePage(service)
    try:
        page.device_combo.addItem("Pixel (serial-1)", "serial-1")
        page.package_combo.addItems(["com.demo.game"])
        page.package_combo.setEditText("com.demo.game")
        page._active_package = "com.demo.game"
        blocked = page.unity_switch.blockSignals(True)
        try:
            page.unity_switch.setChecked(True)
        finally:
            page.unity_switch.blockSignals(blocked)
        page._update_gpu_controls()

        assert page.unified_capture_button.isEnabled() is True
        assert page.unified_trigger_button.isEnabled() is False

        page.unified_capture_button.click()
        assert _wait_until(
            lambda: page._unified_armed and page.unified_trigger_button.isEnabled()
        )
        assert service.calls
        assert service.calls[0]["platform"] == "Android"
        assert service.calls[0]["device"] == "serial-1"
        assert service.calls[0]["package"] == "com.demo.game"

        page.unified_trigger_button.click()
        assert _wait_until(lambda: service.trigger_calls == [True])
        assert _wait_until(lambda: not page._unified_in_flight)
        assert "严格综合抓帧完成" in page.log_panel.text()
        assert "unified_scene" in page.log_panel.text()
    finally:
        page.close()


def test_live_page_unified_requires_unity_switch(tmp_path):
    service = _FakeUnifiedService(tmp_path)
    page = LivePage(service)
    try:
        page.device_combo.addItem("Pixel (serial-1)", "serial-1")
        page.package_combo.addItems(["com.demo.game"])
        page.package_combo.setEditText("com.demo.game")
        page._active_package = "com.demo.game"
        blocked = page.unity_switch.blockSignals(True)
        try:
            page.unity_switch.setChecked(False)
        finally:
            page.unity_switch.blockSignals(blocked)
        page._update_gpu_controls()

        page.unified_capture_button.click()
        assert service.calls == []
        assert "Unity" in page.log_panel.text()
    finally:
        page.close()
