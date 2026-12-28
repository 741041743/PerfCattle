# -*- encoding: utf-8 -*-
"""Desktop UI tests for Android GPU capture integrated with target selection."""
from __future__ import annotations

import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QThreadPool, Signal
from PySide6.QtWidgets import QApplication

from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.gpu.controller import GpuCapture
from perfcattle.gpu.schema import summarize_capture


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(
        ApmSettingsCache, "CACHE_PATH", tmp_path / "settings.json"
    )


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


def _document(api="gles"):
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": api,
        "adapter": {
            "vendor_id": 20803,
            "device_id": 1124406273,
            "description": "Adreno (TM) 750",
        },
        "frame": {"index": 0, "begin_ns": 1000, "end_ns": 250000},
        "resources": [
            {"id": 1, "kind": "swapchain", "name": "swapchain", "width": 2340, "height": 1080},
            {"id": 2, "kind": "buffer", "name": "vb", "length": 64},
        ],
        "events": [
            {"index": 0, "kind": "acquire", "name": "AcquireNextImage", "timestamp_ns": 1000, "details": {}},
            {"index": 1, "kind": "draw", "name": "Draw", "timestamp_ns": 2000, "details": {"vertex_count": 3}},
            {"index": 2, "kind": "present", "name": "Present", "timestamp_ns": 3000, "details": {}},
        ],
        "warnings": [],
        "complete": True,
    }


def _capture(tmp_path, api="gles"):
    doc = _document(api)
    return GpuCapture(
        capture_dir=str(tmp_path),
        json_path=str(tmp_path / "capture.json"),
        complete=True,
        api=api,
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=[],
        replay={
            "supported": False,
            "unsupported": ["gpu_command_replay"],
            "warnings": ["GPU command replay is not supported"],
            "thumbnail": None,
        },
        exe="com.demo.game",
        args=".MainActivity",
        scene="gpu_20261225_120000",
        name="gpu_capture",
        archive_dir=str(tmp_path),
    )


class _FakeCore:
    is_running = False
    is_stopping = False

    def subscribe(self, callback):
        return lambda: None


class _FakeGpuAndroidService(QObject):
    eventReceived = Signal(object)
    errorOccurred = Signal(str)

    def __init__(self, tmp_path, parent=None):
        super().__init__(parent)
        self.core = _FakeCore()
        self.is_closed = False
        self.is_active = False
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)
        self.calls = []
        self.error = None
        self.block = False
        self.started = threading.Event()
        self.cancel_event = None
        self.tmp_path = tmp_path
        self.trigger_calls = []
        self.trigger_event = threading.Event()

    def gpu_capture_android_frame(
        self,
        platform,
        device,
        package,
        api="vulkan",
        frames=1,
        timeout=15.0,
        activity=None,
        wait_trigger=False,
        trigger_delay_ms=0,
        options=None,
        cancel_event=None,
        manual_trigger=False,
    ):
        self.calls.append(
            {
                "platform": platform,
                "device": device,
                "package": package,
                "api": api,
                "frames": frames,
                "timeout": timeout,
                "activity": activity,
                "wait_trigger": wait_trigger,
                "trigger_delay_ms": trigger_delay_ms,
                "options": dict(options or {}),
                "cancel_event": cancel_event,
                "manual_trigger": manual_trigger,
            }
        )
        self.cancel_event = cancel_event
        if self.block:
            self.started.set()
            if cancel_event is not None:
                cancel_event.wait(3.0)
                if cancel_event.is_set():
                    raise RuntimeError("Android GPU capture cancelled")
            raise RuntimeError("Android GPU capture blocked")
        if self.error is not None:
            raise self.error
        if manual_trigger:
            self.started.set()
            self.eventReceived.emit(
                {
                    "kind": "capture_progress",
                    "payload": {
                        "scope": "gpu",
                        "phase": "armed",
                        "action": "gpu_capture",
                        "platform": "Android",
                        "device": device,
                        "package": package,
                        "api": api,
                    },
                }
            )
            while not self.trigger_event.wait(0.01):
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("Android GPU capture cancelled")
        resolved_api = "gles" if api == "auto" else api
        return _capture(self.tmp_path, resolved_api)

    def gpu_trigger_android_capture(self):
        self.trigger_calls.append(True)
        self.trigger_event.set()
        return {"ok": True}

    def close(self):
        self.is_closed = True


def _page_with_target(service, device="Pixel (serial-1)", serial="serial-1", package="com.demo.game"):
    page = LivePage(service)
    if device:
        blocked = page.device_combo.blockSignals(True)
        try:
            page.device_combo.addItem(device, serial)
        finally:
            page.device_combo.blockSignals(blocked)
    if package:
        page.package_combo.addItems([package])
        page.package_combo.setEditText(package)
        page._active_package = package
    page._update_gpu_controls()
    return page


def _arm_and_trigger(page, service):
    page.gpu_capture_button.click()
    assert _wait_until(
        lambda: page._gpu_armed
        and page.gpu_trigger_button.isEnabled()
        and "等待抓帧" in page.status_label.text()
    )
    page.gpu_trigger_button.click()
    assert _wait_until(lambda: service.trigger_calls == [True])


def test_android_gpu_capture_uses_selected_device_package_and_activity(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    page = _page_with_target(service)
    try:
        assert page.current_platform() == "Android"
        assert page._gpu_mode() == "android"
        assert page.gpu_android_row_widget.isHidden() is False
        assert page.gpu_desktop_row_widget.isHidden() is True
        assert page.gpu_trigger_button.isHidden() is False
        assert page.gpu_trigger_button.isEnabled() is False
        target_text = page.gpu_android_target_label.text()
        assert "serial-1" in target_text
        assert "com.demo.game" in target_text
        assert "Activity" in target_text

        page.gpu_api_combo.setCurrentIndex(page.gpu_api_combo.findData("gles"))
        page.gpu_frames_spin.setValue(3)
        page.gpu_capture_button.click()

        assert _wait_until(
            lambda: page._gpu_armed
            and page.gpu_trigger_button.isEnabled()
            and "等待抓帧" in page.status_label.text()
        )
        assert service.trigger_calls == []
        call = service.calls[0]
        assert call["platform"] == "Android"
        assert call["device"] == "serial-1"
        assert call["package"] == "com.demo.game"
        assert call["activity"] is None
        assert call["api"] == "gles"
        assert call["frames"] == 3
        assert call["timeout"] == 300.0
        assert call["wait_trigger"] is True
        assert call["trigger_delay_ms"] == -1
        assert call["manual_trigger"] is True
        assert call["options"] == {"attach_last_report": True, "gpu_timing": False}
        assert isinstance(call["cancel_event"], threading.Event)
        assert call["cancel_event"].is_set() is False
        assert "已重启 · GLES，等待抓取" in page.gpu_android_state_label.text()
        assert "图形 API: GLES" in page.log_panel.text()
        assert "第 2 步" in page.gpu_hint_label.text()
        assert page.platform_combo.isEnabled() is False
        assert page.device_combo.isEnabled() is False
        assert page.package_combo.isEnabled() is False
        assert page.gpu_frames_spin.isHidden() is True
        assert page.gpu_timeout_spin.isHidden() is True
        assert "应用已重启，等待抓帧" in page.log_panel.text()

        page.gpu_trigger_button.click()
        assert _wait_until(
            lambda: "GPU 抓帧完成" in page.log_panel.text()
            and page.gpu_detail.events_table.rowCount() == 3
        )
        assert "已触发抓取当前帧" in page.log_panel.text()
        assert "com.demo.game" in page.log_panel.text()
        assert "GLES" in page.log_panel.text()
        assert "完成" in page.status_label.text()
        assert page.gpu_detail.isHidden() is False
        assert page.gpu_detail.resources_table.rowCount() == 2
        assert page.gpu_capture_button.isEnabled()
        assert not page.gpu_trigger_button.isEnabled()
        assert not page.gpu_cancel_button.isEnabled()
        assert "未准备" in page.gpu_android_state_label.text()
        assert page.platform_combo.isEnabled() is True
        assert page.device_combo.isEnabled() is True
        assert page.package_combo.isEnabled() is True
    finally:
        page.close()


def test_android_gpu_capture_defaults_to_auto_api_detection(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    page = _page_with_target(service)
    try:
        assert page.gpu_api_combo.currentData() == "auto"
        _arm_and_trigger(page, service)
        assert _wait_until(lambda: "GPU 抓帧完成" in page.log_panel.text())
        assert service.calls[0]["api"] == "auto"
        assert service.calls[0]["manual_trigger"] is True
        assert "自动检测" in page.log_panel.text()
        assert "API: gles" in page.log_panel.text()
    finally:
        page.close()


def test_android_gpu_capture_requires_selected_package_and_restarts_flow(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    page = _page_with_target(service, package="")
    try:
        page.gpu_capture_button.click()
        assert service.calls == []
        assert "请先选择应用包名" in page.log_panel.text()
        assert "请先选择应用包名" in page.status_label.text()

        page.package_combo.setEditText("com.demo.game")
        page._active_package = "com.demo.game"
        page._update_gpu_controls()
        assert "com.demo.game" in page.gpu_android_target_label.text()
    finally:
        page.close()


def test_android_gpu_trigger_button_requires_armed_state(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    page = _page_with_target(service)
    try:
        assert not page.gpu_trigger_button.isEnabled()
        page.gpu_trigger_button.click()
        assert service.trigger_calls == []
        page.gpu_attach_last_check.setChecked(False)
        _arm_and_trigger(page, service)
        assert _wait_until(lambda: "GPU 抓帧完成" in page.log_panel.text())
        assert service.calls[0]["options"] == {
            "attach_last_report": False, "gpu_timing": False
        }
        assert service.calls[0]["manual_trigger"] is True
    finally:
        page.close()


def test_android_gpu_capture_cancel_sets_event_and_recovers(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    page = _page_with_target(service)
    try:
        page.gpu_capture_button.click()
        assert _wait_until(lambda: page._gpu_armed and service.started.is_set())
        assert page.gpu_trigger_button.isEnabled()
        assert page.gpu_cancel_button.isEnabled()
        assert not page.gpu_capture_button.isEnabled()
        page.gpu_cancel_button.click()
        assert service.cancel_event is not None
        assert service.cancel_event.is_set() is True
        assert _wait_until(
            lambda: page.gpu_capture_button.isEnabled()
            and not page.gpu_cancel_button.isEnabled()
        )
        assert "Android GPU capture cancelled" in page.log_panel.text()
        assert not page.gpu_trigger_button.isEnabled()
    finally:
        page.close()


def test_gpu_mode_switches_to_desktop_when_platform_is_not_android(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    page = _page_with_target(service)
    try:
        assert page._gpu_mode() == "android"
        blocked = page.platform_combo.blockSignals(True)
        try:
            page.platform_combo.setCurrentText("iOS")
        finally:
            page.platform_combo.blockSignals(blocked)
        page._reset_gpu_mode_for_platform()
        page._update_gpu_controls()
        assert page._gpu_mode() == "desktop"
        assert page.gpu_desktop_row_widget.isHidden() is False
        assert page.gpu_android_row_widget.isHidden() is True
        # Only the Android capture method exists on this fake service.
        assert page.gpu_capture_button.isEnabled() is False
    finally:
        page.close()


def test_gpu_restart_refreshes_stale_process_selection(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    service.processes = ["13815:com.demo.game"]
    service.list_processes = (
        lambda platform, device, package, **kwargs: list(service.processes)
    )
    page = _page_with_target(service)
    try:
        page._active_process = "13104:com.demo.game"
        page.process_combo.addItems(["13104:com.demo.game"])
        page.process_combo.setEditText("13104:com.demo.game")
        page._refresh_processes_after_gpu_restart()
        assert _wait_until(
            lambda: page.process_combo.currentText()
            == "13815:com.demo.game"
        )
        assert page.selected_process() == "13815:com.demo.game"
    finally:
        page.close()


def test_gpu_timing_check_passes_option_and_logs(tmp_path):
    service = _FakeGpuAndroidService(tmp_path)
    page = _page_with_target(service)
    try:
        page.gpu_timing_check.setChecked(True)
        page.gpu_capture_button.click()
        assert _wait_until(
            lambda: page._gpu_armed
            and "逐Draw GPU计时" in page.log_panel.text()
        )
        call = service.calls[0]
        assert call["options"] == {
            "attach_last_report": True, "gpu_timing": True
        }
    finally:
        page.close()
