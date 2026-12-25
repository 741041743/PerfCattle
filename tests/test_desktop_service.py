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
        self.reports = []
        self.documents = {}
        self.closed = 0
        self.is_closed = False
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)

    @property
    def is_active(self):
        return bool(self.core.is_running) or bool(self.core.is_stopping)

    def list_reports(self):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        return list(self.reports)

    def load_report(self, scene):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        if scene not in self.documents:
            raise ValueError("scene not found: {}".format(scene))
        return self.documents[scene]

    def export_report(self, scene, destination):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        return destination

    def export_html(self, scene, destination=None):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        return destination

    def list_devices(self, platform):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        self.list_devices_threads.append(threading.get_ident())
        self.list_devices_calls.append(platform)
        if self.devices_error is not None:
            raise self.devices_error
        return list(self.devices)

    def list_packages(self, platform, device):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        self.list_packages_calls.append((platform, device))
        if self.packages_error is not None:
            raise self.packages_error
        return list(self.packages)

    def select_target(self, platform, device, package, process=None, **kwargs):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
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

    def start_apm(self, options):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        return self.core.start_apm(options)

    def stop_apm(self):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        return self.core.stop_apm()

    def capture_unity_frame(self, frames=1, timeout=10):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        return self.core.capture_unity_frame(frames=frames, timeout=timeout)

    def publish(self, kind, payload=None):
        self.eventReceived.emit(AppEvent(kind=str(kind), payload=dict(payload or {})))

    def close(self):
        self.closed += 1
        self.is_closed = True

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
    if not page.package_combo.currentText().strip():
        page.package_combo.setEditText("com.demo.game")
        page._on_package_editing_finished()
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
    assert _wait_until(lambda: core.stop_calls == 1 and core.is_running is False)

    core.publish("metric", {"metric": "cpu"})
    QApplication.processEvents()
    assert spy.count() == 0

    # close/shutdown are idempotent.
    bridge.close()
    bridge.shutdown()
    assert core.stop_calls == 1


def test_desktop_service_active_state_reflects_running_and_stopping():
    from perfcattle.desktop.service import DesktopService

    core = _FakeCore()
    bridge = DesktopService(core)
    try:
        assert not bridge.is_running
        assert not bridge.is_stopping
        assert not bridge.is_active
        core.is_running = True
        assert bridge.is_running and bridge.is_active
        core.is_running = False
        core.is_stopping = True
        assert bridge.is_stopping and bridge.is_active
        assert not bridge.is_running
    finally:
        core.is_running = False
        core.is_stopping = False
        bridge.close()


def test_desktop_service_close_is_inert_and_rejects_later_calls():
    from perfcattle.desktop.service import DesktopService

    class GuardCore(_FakeCore):
        def __init__(self):
            super().__init__()
            self.calls = []

        def list_devices(self, platform):
            self.calls.append(("list_devices", platform))
            return []

        def list_packages(self, platform, device):
            self.calls.append(("list_packages", platform, device))
            return []

        def describe_device(self, platform, device):
            self.calls.append(("describe_device", platform, device))
            return None

        def select_target(self, platform, device, package, process=None, **kwargs):
            self.calls.append(("select_target", platform, device, package, process))
            return None

        def start_apm(self, options):
            self.calls.append(("start_apm", options))
            return None

        def stop_apm(self):
            self.calls.append(("stop_apm",))
            return ReportInfo()

        def unity_status(self):
            self.calls.append(("unity_status",))
            return {}

        def capture_unity_frame(self, frames=1, timeout=10):
            self.calls.append(("capture_unity_frame", frames, timeout))
            return {}

        def list_reports(self):
            self.calls.append(("list_reports",))
            return []

        def load_report(self, scene):
            self.calls.append(("load_report", scene))
            return None

        def export_report(self, scene, destination):
            self.calls.append(("export_report", scene, destination))
            return destination

    core = GuardCore()
    bridge = DesktopService(core)
    bridge.close()
    assert bridge.is_closed
    assert core.calls == []

    calls = [
        lambda: bridge.list_devices("Android"),
        lambda: bridge.list_packages("Android", "serial-1"),
        lambda: bridge.describe_device("Android", "serial-1"),
        lambda: bridge.select_target("Android", "serial-1", "pkg"),
        lambda: bridge.start_apm(object()),
        lambda: bridge.stop_apm(),
        lambda: bridge.unity_status(),
        lambda: bridge.capture_unity_frame(),
        lambda: bridge.list_reports(),
        lambda: bridge.load_report("scene"),
        lambda: bridge.export_report("scene", "dest"),
    ]
    for call in calls:
        with pytest.raises(RuntimeError, match="closed"):
            call()
    assert core.calls == []


def test_desktop_service_close_does_not_block_gui_on_slow_stop():
    from perfcattle.desktop.service import DesktopService

    class SlowStopCore(_FakeCore):
        def __init__(self):
            super().__init__()
            self.stop_started = threading.Event()
            self.stop_release = threading.Event()
            self.stop_finished = threading.Event()

        def stop_apm(self):
            self.stop_started.set()
            self.stop_release.wait(2.0)
            self.stop_calls += 1
            self.is_running = False
            self.stop_finished.set()
            return ReportInfo(scene="stopped-scene")

    core = SlowStopCore()
    core.is_running = True
    bridge = DesktopService(core)
    try:
        bridge.close()
        # close() returned while the stop worker is still waiting on the core.
        assert _wait_until(lambda: core.stop_started.is_set())
        assert not core.stop_finished.is_set()
        # close() must not retain a reference to the auto-deleted runnable.
        assert getattr(bridge, "_shutdown_worker", None) is None
    finally:
        core.stop_release.set()
    assert _wait_until(lambda: core.stop_finished.is_set())
    assert core.stop_calls == 1


def test_desktop_service_wait_for_shutdown_waits_for_slow_stop():
    from perfcattle.desktop.service import DesktopService

    class SlowStopCore(_FakeCore):
        def __init__(self):
            super().__init__()
            self.stop_started = threading.Event()
            self.stop_release = threading.Event()
            self.stop_finished = threading.Event()

        def stop_apm(self):
            self.stop_started.set()
            self.stop_release.wait(2.0)
            self.stop_calls += 1
            self.is_running = False
            self.stop_finished.set()
            return ReportInfo(scene="stopped-scene")

    core = SlowStopCore()
    core.is_running = True
    bridge = DesktopService(core)
    waiter = threading.Thread(target=bridge.wait_for_shutdown)
    try:
        bridge.close()
        assert _wait_until(lambda: core.stop_started.is_set())
        waiter.start()
        time.sleep(0.05)
        assert waiter.is_alive()
        assert not core.stop_finished.is_set()
        core.stop_release.set()
        waiter.join(timeout=2.0)
        assert not waiter.is_alive()
        assert core.stop_finished.is_set()
        assert core.stop_calls == 1
    finally:
        core.stop_release.set()
        if waiter.is_alive():
            waiter.join(timeout=2.0)

    # Idle/timed wait after shutdown completes returns True.
    assert bridge.wait_for_shutdown(timeout_ms=100) is True


def test_desktop_service_close_during_start_stops_late_session():
    from perfcattle.desktop.service import DesktopService

    class BlockingStartCore(_FakeCore):
        def __init__(self):
            super().__init__()
            self.start_entered = threading.Event()
            self.start_release = threading.Event()

        def start_apm(self, options):
            self.start_entered.set()
            self.start_release.wait(2.0)
            self.is_running = True
            return SessionInfo(running=True)

        def stop_apm(self):
            self.stop_calls += 1
            self.is_running = False
            return ReportInfo(scene="late-stop")

    core = BlockingStartCore()
    bridge = DesktopService(core)
    outcome = []

    def call_start():
        try:
            outcome.append(("ok", bridge.start_apm(object())))
        except Exception as exc:
            outcome.append(("error", exc))

    caller = threading.Thread(target=call_start)
    try:
        caller.start()
        assert core.start_entered.wait(2.0)
        # close() sees the core idle because start_apm has not reached RUNNING.
        bridge.close()
        assert core.stop_calls == 0
        core.start_release.set()
        caller.join(timeout=2.0)
        assert not caller.is_alive()
        assert outcome and outcome[0][0] == "error"
        assert isinstance(outcome[0][1], RuntimeError)
        assert "closed" in str(outcome[0][1])
        assert core.stop_calls == 1
        assert core.is_running is False
    finally:
        core.start_release.set()
        if caller.is_alive():
            caller.join(timeout=2.0)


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
        "gpu_stats": {
            "data": {
                "gpu_util": 42.5,
                "gpu_clock": 585,
                "gpu_bus": 0,
                "gpu_temp": 48.0,
                "gpu_mem_total": 512.0,
                "gpu_mem_app": 128.0,
                "gpu_bw_read": 12.5,
                "gpu_bw_write": 3.2,
            }
        },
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
    assert "500" not in grid.metric_value("gpu_stats")
    assert "42.5" in grid.metric_value("gpu_stats")
    assert "%" in grid.metric_value("gpu_stats")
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


def test_metric_grid_gpu_stats_uses_real_flattened_keys_and_units():
    grid = MetricGrid()
    grid.update_metric(
        "gpu_stats",
        {
            "metric": "gpu_stats",
            "values": {
                "data": {
                    "gpu_util": 42.5,
                    "gpu_clock": 585,
                    "gpu_bus": 256,
                    "gpu_temp": 48.0,
                    "gpu_mem_total": 512.0,
                    "gpu_mem_app": 128.0,
                    "gpu_bw_read": 12.5,
                    "gpu_bw_write": 3.2,
                }
            },
        },
    )
    card = grid.metric_card("gpu_stats")
    assert "42.5" in card.value
    assert "负载" in card.value
    assert "%" in card.value
    subtitle = card.subtitle_label.text()
    assert "585 MHz" in subtitle
    assert "48 °C" in subtitle
    assert "128 MB" in subtitle
    assert "512 MB" in subtitle
    assert "12.5 MB/s" in subtitle
    assert "3.2 MB/s" in subtitle
    assert "256 MHz" in subtitle
    assert "KB" not in subtitle
    assert "gpu_load" not in subtitle

    # Unknown/legacy gpu keys do not silently fall back to an unlabelled scalar.
    grid.update_metric("gpu_stats", {"values": {"data": {"gpu_load": 50}}})
    assert grid.metric_value("gpu_stats") == "--"
    assert grid.metric_card("gpu_stats").subtitle_label.text() == ""

    # A bandwidth-only payload keeps its real unit.
    grid.update_metric("gpu_stats", {"values": {"data": {"gpu_bw_read": 7.5}}})
    assert "7.5" in grid.metric_value("gpu_stats")
    assert "MB/s" in grid.metric_value("gpu_stats")


def test_gpu_stats_primary_formatting_does_not_depend_on_label_text():
    from perfcattle.desktop.widgets.metric_grid import _format_gpu_stats_field

    assert _format_gpu_stats_field("负载", "%", 42.5, primary=True) == "负载 42.5"
    assert (
        _format_gpu_stats_field("Custom", "%", 42.5, primary=True)
        == "Custom 42.5"
    )
    assert _format_gpu_stats_field("频率", "MHz", 585) == "频率 585 MHz"


def test_log_panel_line_count_zero_when_empty():
    panel = LogPanel()
    assert panel.line_count() == 0
    panel.append("one")
    assert panel.line_count() == 1
    panel.append("two")
    assert panel.line_count() == 2
    panel.clear()
    assert panel.line_count() == 0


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


def test_start_capture_resets_in_flight_when_worker_not_submitted():
    page, fake = _make_ready_page()
    try:
        original_run_worker = page._run_worker
        page._run_worker = lambda *args, **kwargs: None
        page.start_capture()
        assert not page._start_in_flight
        assert page.start_button.isEnabled()
        assert not page.stop_button.isEnabled()

        page._run_worker = original_run_worker
        page.start_capture()
        assert _wait_until(
            lambda: len(fake.core.start_options) == 1
            and page.stop_button.isEnabled()
        )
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


def test_stop_capture_retries_when_core_is_stopping_after_timeout():
    page, fake = _make_ready_page()
    try:
        page.start_capture()
        assert _wait_until(lambda: page.stop_button.isEnabled())
        attempts = {"count": 0}

        def flaky_stop():
            attempts["count"] += 1
            fake.core.stop_calls += 1
            if attempts["count"] == 1:
                fake.core.is_running = False
                fake.core.is_stopping = True
                raise RuntimeError("join timed out")
            fake.core.is_stopping = False
            fake.core.is_running = False
            return fake.core.stop_result

        fake.core.stop_apm = flaky_stop
        page.stop_capture()
        assert _wait_until(lambda: "join timed out" in page.log_panel.text())
        # STOPPING is active: Start stays disabled and Stop can retry.
        assert page.stop_button.isEnabled()
        assert not page.start_button.isEnabled()

        page.stop_capture()
        assert _wait_until(lambda: attempts["count"] == 2)
        assert _wait_until(lambda: page.start_button.isEnabled())
        assert not page.stop_button.isEnabled()
        assert "已停止" in page.status_label.text()
    finally:
        page.close()


def test_stop_success_keeps_controls_active_if_service_still_reports_active():
    page, fake = _make_ready_page()
    try:
        page.start_capture()
        assert _wait_until(lambda: page.stop_button.isEnabled())

        def lingering_stop():
            fake.core.stop_calls += 1
            fake.core.is_running = False
            fake.core.is_stopping = True
            return fake.core.stop_result

        fake.core.stop_apm = lingering_stop
        page.stop_capture()
        assert _wait_until(lambda: "scene-1" in page.log_panel.text())
        # The service still reports STOPPING/active, so Stop stays retryable.
        assert page.stop_button.isEnabled()
        assert not page.start_button.isEnabled()
    finally:
        page.close()


def test_live_page_skips_actions_when_service_is_closed():
    from perfcattle.desktop.service import DesktopService

    class RecordingCore(_FakeCore):
        def __init__(self):
            super().__init__()
            self.calls = []

        def list_devices(self, platform):
            self.calls.append(("list_devices", platform))
            return []

        def list_packages(self, platform, device):
            self.calls.append(("list_packages", platform, device))
            return []

        def select_target(self, platform, device, package, process=None, **kwargs):
            self.calls.append(("select_target", platform, device, package, process))
            return None

        def start_apm(self, options):
            self.calls.append(("start_apm",))
            return None

        def stop_apm(self):
            self.calls.append(("stop_apm",))
            return ReportInfo()

        def capture_unity_frame(self, frames=1, timeout=10):
            self.calls.append(("capture_unity_frame", frames, timeout))
            return {}

        def list_reports(self):
            self.calls.append(("list_reports",))
            return []

        def unity_status(self):
            self.calls.append(("unity_status",))
            return {}

    core = RecordingCore()
    bridge = DesktopService(core)
    page = LivePage(bridge)
    try:
        page.device_combo.addItem("serial-1", "serial-1")
        page.package_combo.addItem("com.demo.game")
        bridge.close()
        page.refresh_devices()
        page.start_capture()
        page.stop_capture()
        page.capture_unity_frame()
        QApplication.processEvents()
        assert core.calls == []
    finally:
        page.close()


def test_pending_start_worker_does_not_call_core_after_close():
    from perfcattle.desktop.service import DesktopService

    class BlockingCore(_FakeCore):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()
            self.select_calls = 0
            self.start_calls = 0

        def select_target(self, platform, device, package, process=None, **kwargs):
            self.select_calls += 1
            self.entered.set()
            self.release.wait(2.0)
            return TargetInfo(
                platform=platform,
                device=device,
                device_id=device,
                package=package,
                process=process,
            )

        def start_apm(self, options):
            self.start_calls += 1
            return SessionInfo(
                platform=options.platform,
                device=options.device,
                package=options.package,
                running=True,
            )

    core = BlockingCore()
    bridge = DesktopService(core)
    page = LivePage(bridge)
    try:
        page.device_combo.addItem("serial-1", "serial-1")
        page.package_combo.addItem("com.demo.game")
        page.start_capture()
        assert core.entered.wait(2.0)
        bridge.close()
        core.release.set()
        assert _wait_until(
            lambda: "DesktopService is closed" in page.log_panel.text()
            and page.start_button.isEnabled()
        )
        assert core.select_calls == 1
        assert core.start_calls == 0
    finally:
        core.release.set()
        page.close()


def test_capture_unity_frame_deduplicates_real_progress_and_worker_logs():
    from perfcattle.desktop.service import DesktopService

    class ProgressCore(_FakeCore):
        def __init__(self, fail=False):
            super().__init__()
            self.fail = fail

        def capture_unity_frame(self, frames=1, timeout=10):
            self.publish(
                "capture_progress",
                {
                    "phase": "started",
                    "action": "frame_debugger_capture",
                    "frames": frames,
                },
            )
            if self.fail:
                error = "no unity player"
                self.publish(
                    "capture_progress",
                    {
                        "phase": "failed",
                        "action": "frame_debugger_capture",
                        "error": error,
                    },
                )
                self.publish(
                    "error",
                    {
                        "scope": "unity",
                        "action": "frame_debugger_capture",
                        "message": error,
                        "error": error,
                    },
                )
                raise RuntimeError(error)
            result = {"status": 1, "msg": "captured"}
            self.publish(
                "capture_progress",
                {
                    "phase": "completed",
                    "action": "frame_debugger_capture",
                    "frames": frames,
                    "success": True,
                    "result": result,
                },
            )
            return result

    core = ProgressCore()
    bridge = DesktopService(core)
    page = LivePage(bridge)
    try:
        page.capture_unity_frame()
        assert _wait_until(
            lambda: "FrameDebugger 抓帧完成" in page.log_panel.text()
            and page.unity_button.isEnabled()
        )
        QApplication.processEvents()
        log = page.log_panel.text()
        assert log.count("FrameDebugger 抓帧开始") == 1
        assert log.count("FrameDebugger 抓帧完成") == 1
        assert "FrameDebugger 抓帧结果:" not in log
    finally:
        page.close()

    core = ProgressCore(fail=True)
    bridge = DesktopService(core)
    page = LivePage(bridge)
    try:
        page.capture_unity_frame()
        assert _wait_until(
            lambda: "no unity player" in page.log_panel.text()
            and page.unity_button.isEnabled()
        )
        QApplication.processEvents()
        log = page.log_panel.text()
        lines = [line for line in log.splitlines() if "no unity player" in line]
        assert len(lines) == 1, log
        assert page.unity_button.isEnabled()
        assert "抓帧失败" in page.status_label.text()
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


def test_worker_result_error_and_event_slots_run_on_gui_thread():
    gui_thread = threading.get_ident()

    class RecordingPage(LivePage):
        def __init__(self, service):
            self.event_threads = []
            super().__init__(service)

        def _on_event(self, event):
            self.event_threads.append(threading.get_ident())
            super()._on_event(event)

    fake = FakeDesktopService()
    page = RecordingPage(fake)
    result_threads = []
    error_threads = []
    original_loaded = page._on_devices_loaded
    original_error = page._on_devices_error

    def record_loaded(devices):
        result_threads.append(threading.get_ident())
        original_loaded(devices)

    def record_error(message):
        error_threads.append(threading.get_ident())
        original_error(message)

    page._on_devices_loaded = record_loaded
    page._on_devices_error = record_error
    try:
        page.refresh_devices()
        assert _wait_until(lambda: page.device_combo.count() == 1)
        assert result_threads == [gui_thread]

        fake.devices_error = RuntimeError("adb failed")
        page.refresh_devices()
        assert _wait_until(lambda: len(error_threads) == 1)
        assert error_threads == [gui_thread]

        thread = threading.Thread(
            target=fake.publish,
            args=("metric", {"metric": "fps", "values": {"fps": 59.5}}),
        )
        thread.start()
        thread.join(timeout=2.0)
        assert _wait_until(lambda: len(page.event_threads) == 1)
        assert page.event_threads == [gui_thread]
        assert page.metric_grid.metric_card("fps") is not None
    finally:
        page.close()


def test_buttons_trigger_live_page_actions():
    fake = FakeDesktopService()
    page = LivePage(fake)
    page.show()
    try:
        QTest.mouseClick(page.refresh_button, Qt.LeftButton)
        assert _wait_until(lambda: page.package_combo.count() > 0)
        page.package_combo.setEditText("com.demo.game")
        page._on_package_editing_finished()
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


def test_refresh_devices_preserves_selected_device():
    fake = FakeDesktopService()
    fake.devices = [
        DeviceInfo(
            device_id="serial-1",
            platform="Android",
            name="Pixel 7",
            display_name="serial-1(Pixel 7)",
        ),
        DeviceInfo(
            device_id="serial-2",
            platform="Android",
            name="Pixel 8",
            display_name="serial-2(Pixel 8)",
        ),
    ]
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: page.device_combo.count() == 2)
        page.device_combo.setCurrentIndex(1)
        assert _wait_until(
            lambda: fake.list_packages_calls == [
                ("Android", "serial-1"),
                ("Android", "serial-2"),
            ]
        )
        page.refresh_devices()
        assert _wait_until(
            lambda: len(fake.list_devices_calls) == 2
            and len(fake.list_packages_calls) == 3
        )
        assert page.device_combo.currentData() == "serial-2"
        assert fake.list_packages_calls[-1] == ("Android", "serial-2")
    finally:
        page.close()


def test_stale_device_response_does_not_overwrite_newer_platform():
    class SlowDevicesFake(FakeDesktopService):
        def __init__(self):
            super().__init__()
            self.android_started = threading.Event()
            self.android_done = threading.Event()
            self.release_android = threading.Event()

        def list_devices(self, platform):
            if self.is_closed:
                raise RuntimeError("DesktopService is closed")
            self.list_devices_threads.append(threading.get_ident())
            self.list_devices_calls.append(platform)
            if platform == "Android":
                self.android_started.set()
                self.release_android.wait(2.0)
                self.android_done.set()
                return [
                    DeviceInfo(
                        device_id="android-1",
                        platform="Android",
                        name="A",
                        display_name="android-1(A)",
                    )
                ]
            return [
                DeviceInfo(
                    device_id="ios-1",
                    platform="iOS",
                    name="ios-1",
                    display_name="ios-1",
                )
            ]

    fake = SlowDevicesFake()
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: fake.android_started.is_set())
        page.platform_combo.setCurrentText("iOS")
        assert _wait_until(
            lambda: page.device_combo.count() == 1
            and page.device_combo.currentData() == "ios-1"
        )
        fake.release_android.set()
        assert _wait_until(lambda: fake.android_done.is_set())
        for _ in range(50):
            QApplication.processEvents()
            time.sleep(0.002)
        assert len(fake.list_devices_calls) == 2
        assert page.platform_combo.currentText() == "iOS"
        assert page.device_combo.count() == 1
        assert page.device_combo.currentData() == "ios-1"
    finally:
        fake.release_android.set()
        page.close()


def test_stale_package_response_does_not_overwrite_newer_device():
    class SlowPackagesFake(FakeDesktopService):
        def __init__(self):
            super().__init__()
            self.devices = [
                DeviceInfo(
                    device_id="serial-1",
                    platform="Android",
                    name="Pixel 7",
                    display_name="serial-1(Pixel 7)",
                ),
                DeviceInfo(
                    device_id="serial-2",
                    platform="Android",
                    name="Pixel 8",
                    display_name="serial-2(Pixel 8)",
                ),
            ]
            self.first_started = threading.Event()
            self.first_finished = threading.Event()
            self.release_first = threading.Event()

        def list_packages(self, platform, device):
            if self.is_closed:
                raise RuntimeError("DesktopService is closed")
            self.list_packages_calls.append((platform, device))
            if device == "serial-1":
                self.first_started.set()
                self.release_first.wait(2.0)
                self.first_finished.set()
                return ["com.stale.old"]
            return ["com.fresh.new"]

    fake = SlowPackagesFake()
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: fake.first_started.is_set())
        page.device_combo.setCurrentIndex(1)
        assert _wait_until(
            lambda: page.package_combo.count() == 1
            and page.package_combo.itemText(0) == "com.fresh.new"
        )
        fake.release_first.set()
        assert _wait_until(lambda: fake.first_finished.is_set())
        for _ in range(50):
            QApplication.processEvents()
            time.sleep(0.002)
        assert page.package_combo.count() == 1
        assert page.package_combo.itemText(0) == "com.fresh.new"
    finally:
        fake.release_first.set()
        page.close()


def test_package_error_clears_previous_packages():
    page, fake = _make_ready_page()
    try:
        assert page.package_combo.count() == 2
        fake.packages_error = RuntimeError("pm list failed")
        page.refresh_devices()
        assert _wait_until(lambda: "pm list failed" in page.log_panel.text())
        assert page.package_combo.count() == 0
        assert page.package_combo.currentText() == ""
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
    assert page.is_closed
    fake.publish("metric", {"metric": "cpu", "values": {"appCpuRate": 1}})
    QApplication.processEvents()
    assert page.metric_grid.metric_card("cpu") is None


def test_live_page_mark_closed_ignores_queued_worker_result_slots():
    page, fake = _make_ready_page()
    try:
        page.mark_closed()
        assert page.is_closed
        page._on_capture_started((None, SessionInfo(package="pkg", device="dev")))
        page._on_start_error("late start error")
        page._on_capture_stopped(ReportInfo(scene="late-scene"))
        page._on_unity_frame_result({"status": 1})
        log = page.log_panel.text()
        assert "采集已开始" not in log
        assert "late start error" not in log
        assert "late-scene" not in log
        assert "抓帧结果" not in log
        assert not page.stop_button.isEnabled()
    finally:
        page.close()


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
        assert window.stack.widget(1) is window.reports_stack
        assert window.reports_page is window.reports_stack.widget(0)
        assert window.report_detail_page is window.reports_stack.widget(1)
        assert _wait_until(
            lambda: "暂无报告" in window.reports_page.status_label.text()
        )
        assert window.reports_stack.currentWidget() is window.reports_page

        window.nav_list.setCurrentRow(4)
        assert window.stack.currentIndex() == 4
        assert window.stack.currentWidget() is window.settings_page
    finally:
        window.close()


def test_main_window_surfaces_service_errors_in_status_bar():
    from perfcattle.desktop.main_window import MainWindow

    fake = FakeDesktopService()
    window = MainWindow(fake)
    try:
        fake.errorOccurred.emit("unity down")
        QApplication.processEvents()
        assert "unity down" in window.statusBar().currentMessage()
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
    assert window.live_page.is_closed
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


def test_app_main_closes_service_when_window_construction_fails(monkeypatch):
    from perfcattle.desktop import app as app_module
    from perfcattle.desktop import main_window as main_window_module
    from perfcattle.desktop import service as service_module

    created = []

    class FakeBridge:
        def __init__(self, core):
            self.core = core
            self.closed = 0
            created.append(self)

        def close(self):
            self.closed += 1

    def fail_window(_service):
        raise RuntimeError("window construction failed")

    monkeypatch.setattr(service_module, "DesktopService", FakeBridge)
    monkeypatch.setattr(main_window_module, "MainWindow", fail_window)
    code = app_module.main([])
    assert code == 1
    assert len(created) == 1
    assert created[0].closed == 1


def test_app_main_waits_for_shutdown_after_close(monkeypatch):
    from perfcattle.desktop import app as app_module
    from perfcattle.desktop import main_window as main_window_module
    from perfcattle.desktop import service as service_module

    events = []
    created = []

    class FakeBridge:
        def __init__(self, core):
            self.core = core
            created.append(self)

        def close(self):
            events.append("close")

        def wait_for_shutdown(self):
            events.append("wait_for_shutdown")
            return True

    def fail_window(_service):
        raise RuntimeError("window construction failed")

    monkeypatch.setattr(service_module, "DesktopService", FakeBridge)
    monkeypatch.setattr(main_window_module, "MainWindow", fail_window)
    code = app_module.main([])
    assert code == 1
    assert len(created) == 1
    assert events == ["close", "wait_for_shutdown"]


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
