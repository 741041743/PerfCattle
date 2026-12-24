"""Desktop shell tests: worker, service bridge, widgets, live page, window, app guard.

All tests run headless with Qt's ``offscreen`` platform plugin so no display
server or real device is required.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QThreadPool, Qt, Signal
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QLabel

from perfcattle.application import (
    AppEvent,
    DeviceInfo,
    ReportInfo,
    SessionInfo,
    TargetInfo,
)
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.widgets.log_panel import LogPanel
from perfcattle.desktop.widgets.metric_card import MetricCard
from perfcattle.desktop.widgets.metric_grid import MetricGrid


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(predicate, timeout=3.0):
    """Spin the Qt event loop until ``predicate()`` is true (or timeout)."""
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while True:
        app.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


# --------------------------------------------------------------------- fakes


class _FakeCore:
    """Minimal core facade used to test DesktopService without devices."""

    def __init__(self):
        self.subscribers = []
        self.is_running = False
        self.is_stopping = False
        self.stop_calls = 0
        self.unsubscribed = 0

    def subscribe(self, callback):
        self.subscribers.append(callback)

        def unsubscribe():
            self.unsubscribed += 1
            if callback in self.subscribers:
                self.subscribers.remove(callback)

        return unsubscribe

    def publish(self, kind, payload=None):
        event = AppEvent(kind=str(kind), payload=dict(payload or {}))
        for callback in list(self.subscribers):
            callback(event)
        return event

    def stop_apm(self):
        self.stop_calls += 1
        self.is_running = False
        return ReportInfo(scene="stopped-scene")


class _FakeLiveCore:
    """Core fake wired into the LivePage fake DesktopService."""

    def __init__(self):
        self.start_options = []
        self.stop_calls = 0
        self.frame_calls = []
        self.is_running = False
        self.is_stopping = False
        self.start_error = None
        self.stop_error = None
        self.frame_error = None
        self.frame_result = {"status": 1, "msg": "captured"}
        self.stop_result = ReportInfo(
            scene="scene-1", app="com.demo.game", platform="Android",
            devices="serial-1",
        )

    def start_apm(self, options):
        if self.start_error is not None:
            raise self.start_error
        self.start_options.append(options)
        self.is_running = True
        return SessionInfo(
            platform=options.platform,
            device=options.device,
            package=options.package,
            process=options.process,
            running=True,
        )

    def stop_apm(self):
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error
        self.is_running = False
        return self.stop_result

    def capture_unity_frame(self, frames=1, timeout=10):
        self.frame_calls.append((frames, timeout))
        if self.frame_error is not None:
            raise self.frame_error
        return self.frame_result


class FakeDesktopService(QObject):
    """Qt-friendly bridge fake implementing only the interface LivePage uses."""

    eventReceived = Signal(object)
    errorOccurred = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.core = _FakeLiveCore()
        self.devices = [
            DeviceInfo(
                device_id="serial-1",
                platform="Android",
                name="Pixel 7",
                display_name="serial-1(Pixel 7)",
            )
        ]
        self.packages = ["com.demo.game", "com.other.app"]
        self.devices_error = None
        self.packages_error = None
        self.select_error = None
        self.list_devices_calls = []
        self.list_packages_calls = []
        self.list_devices_threads = []
        self.select_target_calls = []
        self.closed = 0
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)

    def list_devices(self, platform):
        self.list_devices_threads.append(threading.get_ident())
        self.list_devices_calls.append(platform)
        if self.devices_error is not None:
            raise self.devices_error
        return list(self.devices)

    def list_packages(self, platform, device):
        self.list_packages_calls.append((platform, device))
        if self.packages_error is not None:
            raise self.packages_error
        return list(self.packages)

    def select_target(self, platform, device, package, process=None, **kwargs):
        self.select_target_calls.append(
            {
                "platform": platform,
                "device": device,
                "package": package,
                "process": process,
            }
        )
        if self.select_error is not None:
            raise self.select_error
        return TargetInfo(
            platform=platform,
            device=device,
            device_id=device,
            package=package,
            process=process,
        )

    def publish(self, kind, payload=None):
        self.eventReceived.emit(AppEvent(kind=str(kind), payload=dict(payload or {})))

    def close(self):
        self.closed += 1

    def shutdown(self):
        self.close()


def _make_ready_page(fake=None):
    """Create a LivePage with a fake service and wait for device/packages."""
    fake = fake or FakeDesktopService()
    page = LivePage(fake)
    page.refresh_devices()
    assert _wait_until(
        lambda: page.device_combo.count() > 0
        and page.package_combo.count() > 0
    ), "device/package refresh did not complete"
    return page, fake


# ---------------------------------------------------------------- ServiceWorker


def test_service_worker_emits_result_and_finished():
    from perfcattle.desktop.workers import ServiceWorker

    pool = QThreadPool()
    worker = ServiceWorker(lambda a, b, scale=1: (a + b) * scale, 2, 3, scale=4)
    result_spy = QSignalSpy(worker.signals.result)
    error_spy = QSignalSpy(worker.signals.error)
    finished_spy = QSignalSpy(worker.signals.finished)
    pool.start(worker)
    assert _wait_until(lambda: finished_spy.count() == 1)
    assert result_spy.count() == 1
    assert result_spy.at(0) == [20]
    assert error_spy.count() == 0


def test_service_worker_emits_error_and_finished_on_exception():
    from perfcattle.desktop.workers import ServiceWorker

    def boom():
        raise ValueError("kaboom")

    pool = QThreadPool()
    worker = ServiceWorker(boom)
    result_spy = QSignalSpy(worker.signals.result)
    error_spy = QSignalSpy(worker.signals.error)
    finished_spy = QSignalSpy(worker.signals.finished)
    pool.start(worker)
    assert _wait_until(lambda: finished_spy.count() == 1)
    assert result_spy.count() == 0
    assert error_spy.count() == 1
    message = error_spy.at(0)[0]
    assert "ValueError" in message
    assert "kaboom" in message


# ---------------------------------------------------------------- DesktopService


def test_desktop_service_forwards_events_and_errors():
    from perfcattle.desktop.service import DesktopService

    core = _FakeCore()
    bridge = DesktopService(core)
    assert bridge.core is core
    event_spy = QSignalSpy(bridge.eventReceived)
    error_spy = QSignalSpy(bridge.errorOccurred)
    try:
        core.publish("metric", {"metric": "cpu", "values": {"appCpuRate": 1.0}})
        assert _wait_until(lambda: event_spy.count() == 1)
        event = event_spy.at(0)[0]
        assert isinstance(event, AppEvent)
        assert event.kind == "metric"
        assert event.payload["metric"] == "cpu"
        assert error_spy.count() == 0

        core.publish("error", {"scope": "unity", "message": "unity down"})
        assert _wait_until(lambda: event_spy.count() == 2)
        assert _wait_until(lambda: error_spy.count() == 1)
        assert error_spy.at(0)[0] == "unity down"
    finally:
        bridge.close()


def test_desktop_service_close_unsubscribes_and_stops_capture():
    from perfcattle.desktop.service import DesktopService

    core = _FakeCore()
    core.is_running = True
    bridge = DesktopService(core)
    spy = QSignalSpy(bridge.eventReceived)
    bridge.close()
    assert core.unsubscribed == 1
    assert core.stop_calls == 1
    assert core.is_running is False

    core.publish("metric", {"metric": "cpu"})
    QApplication.processEvents()
    assert spy.count() == 0

    # close/shutdown are idempotent.
    bridge.close()
    bridge.shutdown()
    assert core.stop_calls == 1


def test_desktop_service_forwards_from_background_thread():
    from perfcattle.desktop.service import DesktopService

    core = _FakeCore()
    bridge = DesktopService(core)
    spy = QSignalSpy(bridge.eventReceived)
    try:
        thread = threading.Thread(
            target=core.publish,
            args=("metric", {"metric": "fps", "values": {"fps": 60}}),
        )
        thread.start()
        thread.join(timeout=2.0)
        assert _wait_until(lambda: spy.count() == 1)
        assert spy.at(0)[0].payload["metric"] == "fps"
    finally:
        bridge.close()


def test_desktop_service_delegates_facade_methods():
    from perfcattle.desktop.service import DesktopService

    class DelegatingCore(_FakeCore):
        def __init__(self):
            super().__init__()
            self.calls = []

        def list_devices(self, platform):
            self.calls.append(("list_devices", platform))
            return []

        def list_packages(self, platform, device):
            self.calls.append(("list_packages", platform, device))
            return ["pkg"]

        def select_target(self, platform, device, package, process=None, **kwargs):
            self.calls.append(("select_target", platform, device, package, process))
            return TargetInfo(platform=platform, device=device, device_id=device,
                              package=package, process=process)

        def capture_unity_frame(self, frames=1, timeout=10):
            self.calls.append(("capture_unity_frame", frames, timeout))
            return {"status": 1}

    core = DelegatingCore()
    bridge = DesktopService(core)
    try:
        assert bridge.list_devices("Android") == []
        assert bridge.list_packages("Android", "serial-1") == ["pkg"]
        target = bridge.select_target("Android", "serial-1", "pkg")
        assert target.package == "pkg"
        assert bridge.capture_unity_frame(frames=2, timeout=3) == {"status": 1}
    finally:
        bridge.close()
    assert core.calls == [
        ("list_devices", "Android"),
        ("list_packages", "Android", "serial-1"),
        ("select_target", "Android", "serial-1", "pkg", None),
        ("capture_unity_frame", 2, 3),
    ]


# ---------------------------------------------------------------------- widgets


def test_metric_card_formats_value_and_unit():
    card = MetricCard("CPU")
    assert card.title == "CPU"
    card.set_value(12.345, "%")
    assert "12.3" in card.value
    assert "%" in card.value
    assert card.value_label.text() == card.value

    card.set_value(None, "%")
    assert card.value == "--"

    card.set_metric({"value": 42, "unit": "MB", "subtitle": "detail"})
    assert "42" in card.value
    assert "MB" in card.value
    assert card.subtitle_label.text() == "detail"


def test_metric_grid_updates_cards_by_metric_name():
    grid = MetricGrid()
    payload = {
        "metric": "cpu",
        "values": {"appCpuRate": 12.5, "systemCpuRate": 30.0},
        "timestamp": 1.0,
    }
    grid.update_metric("cpu", payload)
    card = grid.metric_card("cpu")
    assert card is not None
    assert card.title == "CPU"
    assert "12.5" in grid.metric_value("cpu")
    assert "%" in grid.metric_value("cpu")
    assert "30" in card.subtitle_label.text()

    grid.update_metric("cpu", {"values": {"appCpuRate": 55.0, "systemCpuRate": 40.0}})
    assert grid.metric_card("cpu") is card
    assert "55" in grid.metric_value("cpu")
    assert grid.metric_value("missing") is None


def test_metric_grid_formats_all_known_metrics():
    grid = MetricGrid()
    samples = {
        "cpu": {"appCpuRate": 12.5, "systemCpuRate": 30.0},
        "cpu_core": {"coreCpuRate": [10, 20, 30]},
        "memory": {"totalPass": 256, "swapPass": 10},
        "memory_detail": {
            "available": True,
            "memory_detail": {
                "java_heap": 100, "native_heap": 50, "code_pss": 10,
                "stack_pss": 2, "graphics_pss": 5, "private_pss": 120,
                "system_pss": 30,
            },
        },
        "fps": {"fps": 60, "jank": 2},
        "gpu": {"gpu": 45.5},
        "gpu_stats": {"data": {"gpu_clock": 500, "gpu_mem_app": 128}},
        "network": {"upflow": 5, "downflow": 8},
        "battery": {"level": 80, "temperature": 32.5},
        "disk": {"used": 2048, "free": 4096},
        "file_io": {"read": 10, "write": 20},
        "thermal": {"sensors": [{"name": "CPU", "temp": "45000"}]},
        "energy": {"value": 5.5},
    }
    for name, values in samples.items():
        grid.update_metric(name, {"metric": name, "values": values})
        card = grid.metric_card(name)
        assert card is not None, name
        assert card.value != "--", name
        assert card.title, name

    assert "12.5" in grid.metric_value("cpu")
    assert "20" in grid.metric_value("cpu_core")
    assert "MB" in grid.metric_value("memory")
    assert "MB" in grid.metric_value("memory_detail")
    assert "60" in grid.metric_value("fps")
    assert "%" in grid.metric_value("gpu")
    assert "500" in grid.metric_value("gpu_stats")
    assert "5" in grid.metric_value("network") and "8" in grid.metric_value("network")
    assert "80" in grid.metric_value("battery")
    assert "2" in grid.metric_value("disk") and "MB" in grid.metric_value("disk")
    assert "10" in grid.metric_value("file_io")
    assert "20" in grid.metric_value("file_io")
    assert "45" in grid.metric_value("thermal")
    assert "°C" in grid.metric_value("thermal")
    assert "5.5" in grid.metric_value("energy")

    grid.update_metric("unknown_metric", {"values": {"value": "x"}})
    assert grid.metric_card("unknown_metric") is not None
    assert "unknown_metric" in grid.metric_card("unknown_metric").title


def test_log_panel_append_timestamp_cap_and_clear():
    panel = LogPanel(max_lines=5)
    panel.append("hello world")
    text = panel.text()
    assert "hello world" in text
    assert text.startswith("[")
    for index in range(10):
        panel.append(f"line {index}")
    lines = panel.text().splitlines()
    assert len(lines) == 5
    assert "line 9" in lines[-1]
    assert "hello world" not in panel.text()
    panel.clear()
    assert panel.text() == ""


# -------------------------------------------------------------------- LivePage


def test_live_page_construction_has_controls_and_no_device_io():
    fake = FakeDesktopService()
    page = LivePage(fake)
    try:
        assert page.platform_combo.currentText() == "Android"
        assert page.device_combo.count() == 0
        assert page.start_button.isEnabled()
        assert not page.stop_button.isEnabled()
        assert page.unity_button.isEnabled()
        assert page.package_combo.isEditable()
        assert fake.list_devices_calls == []
        assert fake.list_packages_calls == []
        assert fake.select_target_calls == []
    finally:
        page.close()


def test_refresh_devices_populates_devices_and_packages_in_worker():
    page, fake = _make_ready_page()
    try:
        assert fake.list_devices_calls == ["Android"]
        assert page.device_combo.count() == 1
        assert page.device_combo.currentData() == "serial-1"
        assert "Pixel" in page.device_combo.currentText()
        assert fake.list_packages_calls == [("Android", "serial-1")]
        assert page.package_combo.count() == 2
        assert page.package_combo.currentText() == "com.demo.game"
        assert page.package_combo.isEditable()
        assert "加载应用列表" in page.log_panel.text()
        # The service call ran off the GUI thread.
        assert fake.list_devices_threads
        assert fake.list_devices_threads[0] != threading.get_ident()
    finally:
        page.close()


def test_refresh_devices_preserves_entered_package_text():
    page, fake = _make_ready_page()
    try:
        page.package_combo.setEditText("com.typed.app")
        page.refresh_devices()
        assert _wait_until(
            lambda: len(fake.list_packages_calls) == 2
            and page.package_combo.currentText() == "com.typed.app"
        )
        assert fake.list_devices_calls == ["Android", "Android"]
    finally:
        page.close()


def test_refresh_devices_error_is_logged_not_raised():
    fake = FakeDesktopService()
    fake.devices_error = RuntimeError("adb unavailable")
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: "adb unavailable" in page.log_panel.text())
        assert page.device_combo.count() == 0
    finally:
        page.close()


def test_package_error_is_logged_not_raised():
    fake = FakeDesktopService()
    fake.packages_error = RuntimeError("pm list failed")
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: "pm list failed" in page.log_panel.text())
        assert page.device_combo.count() == 1
        assert page.package_combo.count() == 0
    finally:
        page.close()


def test_start_capture_requires_device_and_package():
    fake = FakeDesktopService()
    page = LivePage(fake)
    try:
        page.start_capture()
        assert _wait_until(lambda: "设备" in page.log_panel.text())
        assert fake.select_target_calls == []
        assert fake.core.start_options == []

        page.device_combo.addItem("serial-1", "serial-1")
        page.start_capture()
        assert _wait_until(lambda: "包名" in page.log_panel.text())
        assert fake.select_target_calls == []
        assert fake.core.start_options == []
    finally:
        page.close()


def test_start_capture_selects_target_and_starts_apm():
    page, fake = _make_ready_page()
    try:
        page.process_edit.setText("123:com.demo.game:main")
        page.start_capture()
        assert _wait_until(
            lambda: len(fake.core.start_options) == 1
            and page.stop_button.isEnabled()
        )
        assert fake.select_target_calls == [
            {
                "platform": "Android",
                "device": "serial-1",
                "package": "com.demo.game",
                "process": "123:com.demo.game:main",
            }
        ]
        options = fake.core.start_options[0]
        assert options.platform == "Android"
        assert options.device == "serial-1"
        assert options.package == "com.demo.game"
        assert options.process == "123:com.demo.game:main"
        assert not page.start_button.isEnabled()
        assert page.stop_button.isEnabled()
        assert "采集中" in page.status_label.text()
        assert "com.demo.game" in page.log_panel.text()
    finally:
        page.close()


def test_start_capture_failure_reports_and_re_enables_start():
    page, fake = _make_ready_page()
    try:
        fake.core.start_error = RuntimeError("sampler exploded")
        page.start_capture()
        assert _wait_until(lambda: "sampler exploded" in page.log_panel.text())
        assert page.start_button.isEnabled()
        assert not page.stop_button.isEnabled()
        assert fake.core.start_options == []
    finally:
        page.close()


def test_stop_capture_calls_stop_apm_and_logs_report():
    page, fake = _make_ready_page()
    try:
        page.start_capture()
        assert _wait_until(lambda: page.stop_button.isEnabled())
        page.stop_capture()
        assert _wait_until(lambda: fake.core.stop_calls == 1)
        assert _wait_until(lambda: "scene-1" in page.log_panel.text())
        assert page.start_button.isEnabled()
        assert not page.stop_button.isEnabled()
        assert "已停止" in page.status_label.text()
    finally:
        page.close()


def test_stop_capture_failure_is_logged():
    page, fake = _make_ready_page()
    try:
        page.start_capture()
        assert _wait_until(lambda: page.stop_button.isEnabled())
        fake.core.stop_error = RuntimeError("join timed out")
        page.stop_capture()
        assert _wait_until(lambda: "join timed out" in page.log_panel.text())
        # Core still reports running, so stop stays available.
        assert page.stop_button.isEnabled()
        assert not page.start_button.isEnabled()
    finally:
        page.close()


def test_capture_unity_frame_delegates_and_logs():
    page, fake = _make_ready_page()
    try:
        page.capture_unity_frame()
        assert _wait_until(lambda: fake.core.frame_calls == [(1, 10)])
        assert _wait_until(lambda: "captured" in page.log_panel.text())
        assert page.unity_button.isEnabled()
        assert "抓帧" in page.status_label.text()
    finally:
        page.close()


def test_capture_unity_frame_failure_is_logged():
    page, fake = _make_ready_page()
    try:
        fake.core.frame_error = RuntimeError("no unity player")
        page.capture_unity_frame()
        assert _wait_until(lambda: "no unity player" in page.log_panel.text())
        assert page.unity_button.isEnabled()
        assert "抓帧" in page.status_label.text()
    finally:
        page.close()


def test_metric_event_updates_metric_grid():
    page, fake = _make_ready_page()
    try:
        fake.publish(
            "metric",
            {
                "metric": "cpu",
                "values": {"appCpuRate": 33.5, "systemCpuRate": 41.0},
                "timestamp": 1.0,
            },
        )
        assert _wait_until(lambda: page.metric_grid.metric_card("cpu") is not None)
        assert "33.5" in page.metric_grid.metric_value("cpu")
        assert "%" in page.metric_grid.metric_value("cpu")

        fake.publish(
            "metric",
            {"metric": "memory", "values": {"totalPass": 128, "swapPass": 4}},
        )
        assert _wait_until(lambda: page.metric_grid.metric_card("memory") is not None)
        assert "128" in page.metric_grid.metric_value("memory")
    finally:
        page.close()


def test_error_event_appends_to_log_panel():
    page, fake = _make_ready_page()
    try:
        fake.publish(
            "error",
            {
                "scope": "metric",
                "metric": "gpu",
                "message": "gpu counter missing",
                "error": "gpu counter missing",
            },
        )
        assert _wait_until(lambda: "gpu counter missing" in page.log_panel.text())
    finally:
        page.close()


def test_capture_progress_unity_status_and_report_complete_events():
    page, fake = _make_ready_page()
    try:
        fake.publish(
            "capture_progress",
            {"phase": "started", "action": "frame_debugger_capture", "frames": 1},
        )
        assert _wait_until(lambda: "抓帧" in page.log_panel.text())

        fake.publish(
            "capture_progress",
            {
                "phase": "completed", "action": "frame_debugger_capture",
                "frames": 1, "success": True, "result": {"status": 1},
            },
        )
        assert _wait_until(lambda: "抓帧" in page.status_label.text())

        fake.publish("unity_status", {"status": 1, "connected": True})
        assert _wait_until(lambda: "Unity" in page.log_panel.text())

        fake.publish(
            "report_complete",
            {"scene": "scene-42", "report": ReportInfo(scene="scene-42")},
        )
        assert _wait_until(lambda: "scene-42" in page.status_label.text())
        assert "scene-42" in page.log_panel.text()
    finally:
        page.close()


def test_event_emitted_from_background_thread_updates_widgets():
    page, fake = _make_ready_page()
    try:
        thread = threading.Thread(
            target=fake.publish,
            args=(
                "metric",
                {"metric": "fps", "values": {"fps": 59.5, "jank": 1}},
            ),
        )
        thread.start()
        thread.join(timeout=2.0)
        assert _wait_until(
            lambda: page.metric_grid.metric_card("fps") is not None
        )
        assert "59.5" in page.metric_grid.metric_value("fps")
    finally:
        page.close()


def test_buttons_trigger_live_page_actions():
    fake = FakeDesktopService()
    page = LivePage(fake)
    page.show()
    try:
        QTest.mouseClick(page.refresh_button, Qt.LeftButton)
        assert _wait_until(lambda: page.package_combo.count() > 0)
        QTest.mouseClick(page.start_button, Qt.LeftButton)
        assert _wait_until(
            lambda: len(fake.core.start_options) == 1
            and page.stop_button.isEnabled()
        )
        QTest.mouseClick(page.stop_button, Qt.LeftButton)
        assert _wait_until(lambda: fake.core.stop_calls == 1)
        QTest.mouseClick(page.unity_button, Qt.LeftButton)
        assert _wait_until(lambda: fake.core.frame_calls == [(1, 10)])
    finally:
        page.close()


def test_platform_change_refreshes_devices_for_new_platform():
    page, fake = _make_ready_page()
    try:
        fake.devices = [DeviceInfo(device_id="udid-1", platform="iOS",
                                   display_name="udid-1")]
        page.platform_combo.setCurrentText("iOS")
        assert _wait_until(lambda: len(fake.list_devices_calls) == 2)
        assert fake.list_devices_calls == ["Android", "iOS"]
        assert _wait_until(lambda: page.device_combo.count() == 1)
        assert page.device_combo.currentData() == "udid-1"
    finally:
        page.close()


def test_live_page_close_disconnects_events():
    page, fake = _make_ready_page()
    page.close()
    fake.publish("metric", {"metric": "cpu", "values": {"appCpuRate": 1}})
    QApplication.processEvents()
    assert page.metric_grid.metric_card("cpu") is None


# ------------------------------------------------------------------ MainWindow


def test_main_window_constructs_without_device_io_and_navigates():
    from perfcattle.desktop.main_window import MainWindow

    fake = FakeDesktopService()
    window = MainWindow(fake)
    try:
        assert window.windowTitle() == "性能牛 PerfCattle"
        labels = [
            window.nav_list.item(index).text()
            for index in range(window.nav_list.count())
        ]
        assert labels == ["实时采集", "报告", "分析", "对比", "设置"]
        assert window.stack.count() == 5
        assert isinstance(window.live_page, LivePage)
        assert window.live_page is window.stack.widget(0)
        assert window.nav_list.currentRow() == 0
        assert fake.list_devices_calls == []
        assert fake.list_packages_calls == []

        window.nav_list.setCurrentRow(1)
        assert window.stack.currentIndex() == 1
        placeholder = window.stack.widget(1)
        assert isinstance(placeholder, QLabel)
        assert "报告" in placeholder.text()
        assert "即将迁移" in placeholder.text()

        window.nav_list.setCurrentRow(4)
        assert window.stack.currentIndex() == 4
        assert "设置" in window.stack.widget(4).text()
    finally:
        window.close()


def test_main_window_close_calls_service_close_once():
    from perfcattle.desktop.main_window import MainWindow

    fake = FakeDesktopService()
    window = MainWindow(fake)
    window.show()
    window.close()
    QApplication.processEvents()
    assert fake.closed == 1
    window.close()
    QApplication.processEvents()
    assert fake.closed == 1


# -------------------------------------------------------------------- app guard


def test_app_main_reports_missing_pyside_without_traceback(monkeypatch, capsys):
    from perfcattle.desktop import app as app_module

    monkeypatch.setitem(sys.modules, "PySide6", None)
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", None)
    code = app_module.main([])
    captured = capsys.readouterr()
    assert code != 0
    assert "PySide6" in captured.err
    assert "Traceback" not in captured.err


def test_desktop_module_import_does_not_import_flask():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import perfcattle.desktop.app; "
            "import perfcattle.desktop.main_window; "
            "assert 'flask' not in sys.modules, 'flask imported'; "
            "print('ok')",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_module_execution_guard_without_pyside(tmp_path):
    fake_pyside = tmp_path / "PySide6"
    fake_pyside.mkdir()
    (fake_pyside / "__init__.py").write_text(
        "raise ImportError('simulated missing PySide6')\n", encoding="utf-8"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(tmp_path) + os.pathsep + str(REPO_ROOT)
        + os.pathsep + env.get("PYTHONPATH", "")
    )
    env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-m", "perfcattle.desktop"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "PySide6" in result.stderr
    assert "Traceback" not in result.stderr
