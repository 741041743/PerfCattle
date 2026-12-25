# -*- coding: utf-8 -*-
"""LivePage UX tests: searchable package/process selection and remembered targets."""
from __future__ import annotations

import copy
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QThreadPool, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCompleter

from perfcattle.application import DeviceInfo, ReportInfo, SessionInfo, TargetInfo
from perfcattle.core.settings_cache import ApmSettingsCache
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.widgets.searchable_combo import SearchableComboBox


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(predicate, timeout=3.0):
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while True:
        app.processEvents()
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


class _FakeCore:
    def __init__(self):
        self.is_running = False
        self.is_stopping = False

    def subscribe(self, callback):
        return lambda: None

    def stop_apm(self):
        return ReportInfo(scene="stopped")


class _LiveFake(QObject):
    eventReceived = Signal(object)
    errorOccurred = Signal(str)

    def __init__(self):
        super().__init__()
        self.core = _FakeCore()
        self.devices = [
            DeviceInfo(
                device_id="serial-1",
                platform="Android",
                name="Pixel 7",
                display_name="serial-1(Pixel 7)",
            )
        ]
        self.packages = ["com.other.app", "com.demo.game"]
        self.processes = [
            "100:com.demo.game:main",
            "101:com.demo.game:remote",
        ]
        self.selection_cache = {}
        self.process_calls = []
        self.launch_calls = []
        self.select_calls = []
        self.start_options = []
        self.on_launch = None
        self.is_closed = False
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)

    @property
    def is_active(self):
        return False

    def list_devices(self, platform):
        return list(self.devices)

    def list_packages(self, platform, device):
        return list(self.packages)

    def list_processes(self, platform, device, package, **kwargs):
        self.process_calls.append((platform, device, package))
        return list(self.processes)

    def launch_app(self, platform, device, package):
        self.launch_calls.append((platform, device, package))
        if self.on_launch is not None:
            self.on_launch()
        return True

    def load_selection(self):
        return copy.deepcopy(self.selection_cache)

    def save_selection(
        self, platform, device, package_name=None, process_name=None,
        ios_targets=None,
    ):
        platform_cache = self.selection_cache.setdefault(platform, {})
        devices = platform_cache.setdefault("devices", {})
        entry = devices.setdefault(device, {})
        if package_name is not None:
            package = str(package_name).strip()
            if not package:
                return self.selection_cache
            if entry.get("packageName") and entry.get("packageName") != package:
                entry["processName"] = ""
            entry["packageName"] = package
        if process_name is not None:
            entry["processName"] = str(process_name).strip()
        platform_cache["lastDevice"] = device
        return self.selection_cache

    def select_target(self, platform, device, package, process=None, **kwargs):
        self.select_calls.append(
            {
                "platform": platform,
                "device": device,
                "package": package,
                "process": process,
            }
        )
        return TargetInfo(
            platform=platform,
            device=device,
            device_id=device,
            package=package,
            process=process,
        )

    def start_apm(self, options):
        self.start_options.append(options)
        self.core.is_running = True
        return SessionInfo(
            platform=options.platform,
            device=options.device,
            package=options.package,
            process=options.process,
        )

    def stop_apm(self):
        self.core.is_running = False
        return ReportInfo(scene="stopped")

    def capture_unity_frame(self, frames=1, timeout=10):
        return {"status": 1, "msg": "ok"}

    def close(self):
        self.is_closed = True


def test_searchable_combo_filters_case_insensitively():
    combo = SearchableComboBox()
    combo._select_all_on_focus = False
    combo.set_items(["com.a.game", "com.b.app", "org.c"])
    assert combo.count() == 3
    assert combo.currentText() == ""
    assert combo.isEditable()
    assert combo.matching_items("GAME") == ["com.a.game"]
    completer = combo.completer()
    assert completer.completionMode() == QCompleter.PopupCompletion
    assert completer.filterMode() == Qt.MatchContains

    combo.show()
    line = combo.lineEdit()
    line.setFocus()
    QTest.keyClicks(line, "game")
    assert combo.currentText() == "game"
    assert completer.completionCount() == 1
    assert completer.completionModel().index(0, 0).data() == "com.a.game"
    combo.hide()


def test_package_selection_loads_processes_and_auto_selects_main_process():
    fake = _LiveFake()
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: page.package_combo.count() == 2)
        # No automatic wrong package before the user (or saved selection) picks one.
        assert page.package_combo.currentText() == ""
        assert fake.process_calls == []

        page.package_combo.setEditText("com.demo.game")
        page._on_package_editing_finished()
        assert _wait_until(lambda: page.process_combo.count() == 2)
        assert page.process_combo.currentText() == "100:com.demo.game:main"
        assert page.selected_process() == "100:com.demo.game:main"
        assert fake.process_calls == [("Android", "serial-1", "com.demo.game")]
        assert page.process_status_label.text() == "2 个进程"
        assert fake.selection_cache["Android"]["devices"]["serial-1"] == {
            "packageName": "com.demo.game",
            "processName": "100:com.demo.game:main",
        }
    finally:
        page.close()


def test_saved_selection_is_restored_on_device_load():
    fake = _LiveFake()
    fake.selection_cache = {
        "Android": {
            "lastDevice": "serial-1",
            "devices": {
                "serial-1": {
                    "packageName": "com.demo.game",
                    "processName": "101:com.demo.game:remote",
                }
            },
        }
    }
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(
            lambda: page.package_combo.currentText() == "com.demo.game"
            and page.process_combo.currentText() == "101:com.demo.game:remote"
        )
        assert page.device_combo.currentData() == "serial-1"
        assert fake.process_calls == [("Android", "serial-1", "com.demo.game")]
    finally:
        page.close()


def test_default_settings_seed_package_selection(monkeypatch):
    monkeypatch.setattr(
        ApmSettingsCache,
        "load",
        classmethod(
            lambda cls: {
                "defaultPackageName": "com.other.app",
                "defaultProcessName": "",
            }
        ),
    )
    fake = _LiveFake()
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(
            lambda: page.package_combo.currentText() == "com.other.app"
            and page.process_combo.count() == 2
        )
        assert fake.process_calls == [("Android", "serial-1", "com.other.app")]
    finally:
        page.close()


def test_launch_app_refreshes_processes_after_launch():
    fake = _LiveFake()
    fake.processes = []
    fake.on_launch = lambda: setattr(
        fake, "processes", ["222:com.demo.game:main"]
    )
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: page.package_combo.count() == 2)
        page.package_combo.setEditText("com.demo.game")
        page._on_package_editing_finished()
        assert _wait_until(
            lambda: "未发现进程" in page.process_status_label.text()
        )
        # Empty results schedule a light background poll; stop it for determinism.
        page._cancel_process_poll()

        page.launch_selected_app()
        assert _wait_until(lambda: fake.launch_calls == [
            ("Android", "serial-1", "com.demo.game")
        ])
        assert _wait_until(
            lambda: "1.5" in page.log_panel.text()
        )
        page._refresh_processes_after_launch()
        assert _wait_until(lambda: page.process_combo.count() == 1)
        assert page.process_combo.currentText() == "222:com.demo.game:main"
        assert page.process_status_label.text() == "1 个进程"
    finally:
        page.close()


def test_start_capture_uses_process_combo_and_remembers_target():
    fake = _LiveFake()
    page = LivePage(fake)
    try:
        page.refresh_devices()
        assert _wait_until(lambda: page.package_combo.count() == 2)
        page.package_combo.setEditText("com.demo.game")
        page._on_package_editing_finished()
        assert _wait_until(lambda: page.process_combo.count() == 2)
        page.start_capture()
        assert _wait_until(lambda: len(fake.start_options) == 1)
        options = fake.start_options[0]
        assert options.package == "com.demo.game"
        assert options.process == "100:com.demo.game:main"
        assert fake.select_calls[0]["process"] == "100:com.demo.game:main"
        assert fake.selection_cache["Android"]["lastDevice"] == "serial-1"
    finally:
        page.close()
