"""Report list refresh tests driven by desktop service events.

These tests run headless with Qt's ``offscreen`` platform plugin. They use a
small local ``qtbot``-style helper because pytest-qt is not a dependency.
"""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from perfcattle.application import ReportInfo
from perfcattle.desktop.pages.reports_page import ReportsPage
from tests.test_desktop_report_pages import FakeReportService


class _QtBot:
    """Minimal event-loop helper compatible with the subset of pytest-qt used."""

    def __init__(self, app):
        self._app = app

    def wait(self, ms):
        deadline = time.monotonic() + max(0, int(ms)) / 1000.0
        while time.monotonic() < deadline:
            self._app.processEvents()
            time.sleep(0.005)
        self._app.processEvents()

    def wait_until(self, predicate, timeout=4.0):
        deadline = time.monotonic() + timeout
        while True:
            self._app.processEvents()
            if predicate():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.002)


@pytest.fixture
def qtbot():
    app = QApplication.instance() or QApplication([])
    return _QtBot(app)


@pytest.fixture
def fake_service(tmp_path):
    service = FakeReportService(tmp_path)
    yield service
    service.close()


def _report(scene, app="com.demo.game", ctime="2026-01-01-10-00-00"):
    return ReportInfo(
        scene=scene,
        app=app,
        platform="Android",
        devices="serial-1",
        ctime=ctime,
    )


# --------------------------------------------------------------- page refresh


def test_report_complete_schedules_report_reload(qtbot, fake_service):
    page = ReportsPage(fake_service)
    calls = []
    page.reload = lambda: calls.append("reload")
    try:
        page._on_report_changed({"scene": "apm_new"})
        qtbot.wait(250)
        assert calls == ["reload"]
    finally:
        page.close()


def test_repeated_report_events_are_debounced(qtbot, fake_service):
    page = ReportsPage(fake_service)
    calls = []
    page.reload = lambda: calls.append("reload")
    try:
        page._on_report_changed({"scene": "a"})
        page._on_report_changed({"scene": "b"})
        qtbot.wait(250)
        assert calls == ["reload"]
    finally:
        page.close()


def test_report_changed_signal_emits_payload(qtbot, fake_service):
    page = ReportsPage(fake_service)
    page.reload = lambda: None
    received = []
    page.reportChanged.connect(received.append)
    try:
        page._on_report_changed({"scene": "a"})
        assert received == [{"scene": "a"}]
        page._on_report_changed(None)
        assert received[-1] == {}
    finally:
        page.close()


def test_closed_page_ignores_report_events(qtbot, fake_service):
    page = ReportsPage(fake_service)
    calls = []
    page.reload = lambda: calls.append("reload")
    page.close()
    page._on_report_changed({"scene": "a"})
    page.schedule_reload(10)
    qtbot.wait(250)
    assert calls == []


def test_closed_service_ignores_report_events(qtbot, fake_service):
    page = ReportsPage(fake_service)
    calls = []
    page.reload = lambda: calls.append("reload")
    try:
        fake_service.close()
        page._on_report_changed({"scene": "a"})
        page.schedule_reload(10)
        qtbot.wait(250)
        assert calls == []
    finally:
        page.close()


def test_reload_preserves_filter_and_selected_scene(tmp_path, qtbot):
    service = FakeReportService(tmp_path)
    service.reports = [
        _report("scene_a", app="demo alpha"),
        _report("scene_b", app="demo beta"),
        _report("scene_c", app="other gamma"),
    ]
    page = ReportsPage(service)
    try:
        page.reload()
        assert qtbot.wait_until(lambda: page.table.rowCount() == 3)

        page.filter_edit.setText("demo")
        assert qtbot.wait_until(lambda: page.table.rowCount() == 2)
        assert page.table.select_scene("scene_b") is True

        page.reload()
        assert qtbot.wait_until(lambda: len(service.list_calls) == 2)
        assert qtbot.wait_until(
            lambda: "共 3 个报告" in page.status_label.text()
        )
        assert page.filter_edit.text() == "demo"
        assert page.table.rowCount() == 2
        assert page.table.selected_scene() == "scene_b"
    finally:
        page.close()


def test_reload_falls_back_to_first_row_when_selection_disappears(tmp_path, qtbot):
    service = FakeReportService(tmp_path)
    service.reports = [
        _report("scene_a"),
        _report("scene_b", ctime="2026-01-01-11-00-00"),
    ]
    page = ReportsPage(service)
    try:
        page.reload()
        assert qtbot.wait_until(lambda: page.table.rowCount() == 2)
        assert page.table.select_scene("scene_b") is True

        service.reports = [_report("scene_a"), _report("scene_c")]
        page.reload()
        assert qtbot.wait_until(lambda: len(service.list_calls) == 2)
        assert qtbot.wait_until(lambda: page.table.rowCount() == 2)
        assert page.table.selected_scene() == "scene_a"
    finally:
        page.close()


class _DeferredRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, fn, *, on_result=None, on_error=None):
        self.calls.append((fn, on_result, on_error))


def test_stale_report_list_result_does_not_overwrite_newer(tmp_path):
    service = FakeReportService(tmp_path)
    service.reports = [_report("old_scene")]
    runner = _DeferredRunner()
    page = ReportsPage(service, worker_runner=runner)
    try:
        page.reload()
        service.reports = [_report("new_scene")]
        page.reload()
        assert len(runner.calls) == 2
        old_fn, old_on_result, _ = runner.calls[0]
        new_fn, new_on_result, _ = runner.calls[1]
        old_outcome = old_fn()
        new_outcome = new_fn()
        new_on_result(new_outcome)
        old_on_result(old_outcome)
        assert page.table.rowCount() == 1
        assert page.table.selected_scene() == "new_scene"
    finally:
        page.close()


# ------------------------------------------------------------ main window wire


def test_main_window_forwards_only_report_events(tmp_path):
    from perfcattle.desktop.main_window import MainWindow

    service = FakeReportService(tmp_path)
    window = MainWindow(service)
    seen = []
    window.reports_page._on_report_changed = lambda payload=None: seen.append(payload)
    try:
        service.eventReceived.emit(
            {"kind": "report_complete", "payload": {"scene": "a"}}
        )
        service.eventReceived.emit(
            SimpleNamespace(
                kind="capture_progress",
                payload={"phase": "completed", "action": "archived", "scene": "b"},
            )
        )
        service.eventReceived.emit(
            SimpleNamespace(
                kind="capture_progress",
                payload={"phase": "archived", "action": "gpu_capture", "scene": "c"},
            )
        )
        service.eventReceived.emit(
            SimpleNamespace(
                kind="capture_progress",
                payload={
                    "phase": "archived",
                    "action": "unified_capture",
                    "scene": "d",
                },
            )
        )
        # Ordinary metric and in-progress/failed capture events must not scan.
        service.eventReceived.emit(
            SimpleNamespace(kind="metric", payload={"metric": "cpu"})
        )
        service.eventReceived.emit(
            SimpleNamespace(
                kind="capture_progress",
                payload={"phase": "started", "action": "gpu_capture"},
            )
        )
        service.eventReceived.emit(
            SimpleNamespace(
                kind="capture_progress",
                payload={"phase": "failed", "action": "gpu_capture"},
            )
        )
        service.eventReceived.emit(
            SimpleNamespace(
                kind="capture_progress",
                payload={"phase": "completed", "action": "frame_debugger_capture"},
            )
        )
        assert [item.get("scene") for item in seen] == ["a", "b", "c", "d"]
    finally:
        window.close()
