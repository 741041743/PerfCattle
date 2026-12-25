"""Desktop GPU capture UI tests (offscreen Qt)."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QThreadPool, Signal
from PySide6.QtWidgets import QApplication, QFileDialog

from perfcattle.application.models import ReportData
from perfcattle.desktop.pages.live_page import LivePage
from perfcattle.desktop.pages.report_detail_page import ReportDetailPage
from perfcattle.desktop.service import DesktopService
from perfcattle.desktop.widgets.capture_detail import CaptureDetail
from perfcattle.desktop.widgets.gpu_capture_detail import GpuCaptureDetail
from perfcattle.gpu.controller import GpuCapture
from perfcattle.gpu.schema import CAPTURE_BINARY_FILENAME, CAPTURE_SIDECAR_FILENAME, summarize_capture
from tests.gpu_capture_helpers import write_capture_files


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


def _document(**overrides):
    doc = {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {"vendor_id": 1, "device_id": 2, "description": "GPU"},
        "frame": {"index": 1, "begin_ns": 1000, "end_ns": 26000},
        "resources": [
            {
                "id": 1,
                "kind": "texture2d",
                "name": "albedo",
                "width": 640,
                "height": 480,
                "format": "R8G8B8A8_UNORM",
                "length": 0,
            },
            {
                "id": 2,
                "kind": "buffer",
                "name": "vb",
                "width": 0,
                "height": 0,
                "format": "",
                "length": 4096,
            },
        ],
        "events": [
            {"index": 0, "kind": "clear", "name": "Clear", "timestamp_ns": 2000, "details": {"color": [0, 0, 0, 1]}},
            {"index": 1, "kind": "draw", "name": "DrawIndexed", "timestamp_ns": 3000, "details": {"indices": 36}},
            {"index": 2, "kind": "present", "name": "Present", "timestamp_ns": 4000, "details": {}},
        ],
        "warnings": ["capture warning"],
        "complete": True,
    }
    doc.update(overrides)
    return doc


def _replay():
    return {
        "supported": False,
        "summary": {"api": "d3d11", "complete": True, "event_count": 3},
        "unsupported": ["gpu_command_replay"],
        "warnings": ["D3D11 GPU command replay is not supported for capture format v1"],
        "thumbnail": None,
    }


def _capture(source_dir: Path):
    doc = _document()
    return GpuCapture(
        capture_dir=str(source_dir),
        json_path=str(source_dir / "capture.json"),
        complete=True,
        api="d3d11",
        summary=summarize_capture(doc),
        events=doc["events"],
        resources=doc["resources"],
        warnings=doc["warnings"],
        replay=_replay(),
        session_id=5,
        exe="game.exe",
        args="--flag",
        scene="gpu_20260101_000000",
        archive_dir=str(source_dir),
        name="gpu_capture",
    )


# ----------------------------------------------------------- detail widget


def test_gpu_capture_detail_renders_summary_tables_and_replay_notes(tmp_path):
    widget = GpuCaptureDetail()
    try:
        doc = _document(replay=_replay())
        widget.set_document(doc)
        assert widget.error == ""
        assert widget.document["api"] == "d3d11"
        text = widget.summary_label.text()
        assert "d3d11" in text
        assert "draw" in text
        assert "Draw" in text
        assert widget.events_table.rowCount() == 3
        assert widget.resources_table.rowCount() == 2
        assert widget.events_table.item(1, 1).text() == "draw"
        assert widget.events_table.item(1, 2).text() == "DrawIndexed"
        assert widget.resources_table.item(0, 1).text() == "texture2d"
        assert widget.resources_table.item(0, 3).text() == "R8G8B8A8_UNORM"
        notes = widget.notes_label.text()
        assert "capture warning" in notes
        assert "not supported" in notes
        assert "thumbnail" in notes.lower() or "缩略图" in notes
        assert not widget.notes_label.isHidden()

        widget.set_capture(_capture(tmp_path))
        assert widget.events_table.rowCount() == 3
        assert widget.resources_table.rowCount() == 2
        assert "complete" in widget.summary
        assert widget.summary["complete"] is True

        widget.clear()
        assert widget.events_table.rowCount() == 0
        assert widget.resources_table.rowCount() == 0
        assert widget.error == ""
    finally:
        widget.close()


def test_gpu_capture_detail_handles_empty_and_error_states():
    widget = GpuCaptureDetail()
    try:
        widget.show_error("boom")
        assert widget.error == "boom"
        assert "boom" in widget.status_label.text()
        assert widget.events_table.rowCount() == 0

        widget.set_document({"format": "perfcattle-gpu-capture", "api": "d3d11", "complete": False})
        assert widget.error == ""
        assert widget.events_table.rowCount() == 0
        assert widget.resources_table.rowCount() == 0

        widget.set_document("not a dict")
        assert widget.error
    finally:
        widget.close()


# ------------------------------------------- CaptureDetail integration


def _write_scene_capture(scene_dir: Path, name="gpu_cap"):
    scene_dir.mkdir(parents=True, exist_ok=True)
    (scene_dir / "result.json").write_text(
        json.dumps(
            {
                "app": "demo",
                "platform": "Windows",
                "model": "gpu",
                "devices": "local",
                "ctime": "2026-01-01-00-00-00",
            }
        ),
        encoding="utf-8",
    )
    cap_dir = scene_dir / "gpu" / name
    doc = _document()
    write_capture_files(cap_dir, doc, replay=_replay())
    return doc


def test_capture_detail_loads_gpu_capture_by_name(tmp_path):
    scene = "gpu_20260101_000000"
    scene_dir = tmp_path / scene
    _write_scene_capture(scene_dir)
    report = ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "demo"},
        result={},
        logs={},
        captures=[{"name": "gpu_cap", "kind": "gpu", "size": 100}],
    )
    detail = CaptureDetail()
    try:
        detail.set_capture(report, "gpu_cap")
        assert detail.error == ""
        assert detail.kind == "gpu"
        assert detail.gpu_detail.isHidden() is False
        assert detail.gpu_detail.events_table.rowCount() == 3
        assert detail.gpu_detail.resources_table.rowCount() == 2
        assert detail.event_count == 3
        assert detail.tables["events"].rowCount() == 3
        assert detail.tables["resources"].rowCount() == 2
        assert "GPU" in detail.status_label.text()
        notes = detail.gpu_detail.notes_label.text()
        assert "replay" in notes.lower() or "不支持" in notes
        assert "缩略图" in notes

        # Traversal / missing names still produce inline errors.
        detail.set_capture(report, "../result.json")
        assert detail.error
        assert detail.kind is None
        detail.set_capture(report, "missing")
        assert detail.error
    finally:
        detail.close()


def test_capture_detail_opens_replay_failed_capture_with_warning(tmp_path):
    scene = "gpu_20260101_000002"
    scene_dir = tmp_path / scene
    scene_dir.mkdir(parents=True, exist_ok=True)
    (scene_dir / "result.json").write_text(
        json.dumps(
            {
                "app": "demo",
                "platform": "Windows",
                "model": "gpu",
                "devices": "local",
                "ctime": "2026-01-01-00-00-00",
            }
        ),
        encoding="utf-8",
    )
    doc = _document(
        verification="replay_failed",
        replay_error="replay export failed: boom",
        replay={"supported": False, "error": "replay export failed: boom"},
        warnings=["capture warning", "replay export failed: boom"],
    )
    write_capture_files(scene_dir / "gpu" / "gpu_cap", doc)
    report = ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "demo"},
        result={},
        logs={},
        captures=[{"name": "gpu_cap", "kind": "gpu", "size": 100}],
    )
    detail = CaptureDetail()
    try:
        detail.set_capture(report, "gpu_cap")
        assert detail.error == ""
        assert detail.kind == "gpu"
        assert detail.gpu_detail.error == ""
        assert detail.gpu_detail.summary["complete"] is True
        notes = detail.gpu_detail.notes_label.text()
        assert "replay export failed: boom" in notes
        assert not detail.gpu_detail.notes_label.isHidden()
    finally:
        detail.close()


def test_report_detail_page_renders_gpu_capture_entry(tmp_path):
    scene = "gpu_20260101_000001"
    scene_dir = tmp_path / scene
    _write_scene_capture(scene_dir, "gpu_cap")
    report = ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "demo", "platform": "Windows"},
        result={"app": "demo", "platform": "Windows", "model": "gpu"},
        logs={},
        captures=[{"name": "gpu_cap", "kind": "gpu", "size": 2048}],
        time_range={"min": 0.0, "max": 0.0},
    )

    class FakeReportService:
        def __init__(self):
            self.worker_pool = QThreadPool()
            self.is_closed = False

    page = ReportDetailPage(FakeReportService())
    try:
        page.set_report(report)
        assert page.capture_list.count() == 1
        assert "GPU 抓帧" in page.capture_list.item(0).text()
        assert _wait_until(lambda: page.capture_detail.kind == "gpu")
        assert page.capture_detail.gpu_detail.events_table.rowCount() == 3
    finally:
        page.close()


# ------------------------------------------------------------ LivePage


class _FakeCore:
    def __init__(self):
        self.is_running = False
        self.is_stopping = False

    def subscribe(self, callback):
        return lambda: None


class _FakeGpuDesktopService(QObject):
    eventReceived = Signal(object)
    errorOccurred = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.core = _FakeCore()
        self.is_closed = False
        self.worker_pool = QThreadPool()
        self.worker_pool.setMaxThreadCount(2)
        self.gpu_calls = []
        self.cancel_events = []
        self.gpu_error = None
        self.gpu_result = None
        self.block = False
        self.frame_started = threading.Event()
        self._make_result = None

    def gpu_capture_desktop_frame(
        self, exe, args="", frames=1, timeout=10.0, options=None, cancel_event=None
    ):
        if self.is_closed:
            raise RuntimeError("DesktopService is closed")
        self.gpu_calls.append((exe, args, frames, timeout))
        self.cancel_events.append(cancel_event)
        if self.block:
            self.frame_started.set()
            if cancel_event is not None:
                cancel_event.wait(3.0)
                if cancel_event.is_set():
                    raise RuntimeError("GPU capture cancelled")
            raise RuntimeError("GPU capture blocked")
        if self.gpu_error is not None:
            raise self.gpu_error
        if self.gpu_result is not None:
            return self.gpu_result
        return self._make_result(exe, args)

    def close(self):
        self.is_closed = True


def _make_page(fake):
    page = LivePage(fake)
    return page


def test_live_page_gpu_capture_runs_in_worker_and_shows_detail(tmp_path):
    fake = _FakeGpuDesktopService()
    source = tmp_path / "gpu"
    source.mkdir()
    fake._make_result = lambda exe, args: _capture(source)
    page = _make_page(fake)
    try:
        page.gpu_exe_edit.setText("C:/games/demo.exe")
        page.gpu_args_edit.setText("--fullscreen")
        page.gpu_frames_spin.setValue(2)
        page.gpu_timeout_spin.setValue(7.5)
        page.gpu_capture_button.click()
        assert _wait_until(
            lambda: "GPU 抓帧完成" in page.log_panel.text()
            and page.gpu_detail.events_table.rowCount() == 3
        )
        assert fake.gpu_calls == [("C:/games/demo.exe", "--fullscreen", 2, 7.5)]
        assert len(fake.cancel_events) == 1
        assert isinstance(fake.cancel_events[0], threading.Event)
        assert fake.cancel_events[0].is_set() is False
        log = page.log_panel.text()
        assert str(source) in log
        assert "GPU 抓帧" in log
        assert page.gpu_capture_button.isEnabled()
        assert not page.gpu_detail.isHidden()
        assert page.gpu_detail.resources_table.rowCount() == 2
        assert "完成" in page.status_label.text()
    finally:
        page.close()


def test_live_page_gpu_capture_failure_logs_and_reenables(tmp_path):
    fake = _FakeGpuDesktopService()
    fake.gpu_error = RuntimeError("gpu boom")
    page = _make_page(fake)
    try:
        page.gpu_exe_edit.setText("C:/games/demo.exe")
        page.gpu_capture_button.click()
        assert _wait_until(
            lambda: "gpu boom" in page.log_panel.text()
            and page.gpu_capture_button.isEnabled()
        )
        assert "失败" in page.status_label.text()
        assert "gpu boom" in page.gpu_detail.error
    finally:
        page.close()


def test_live_page_gpu_standalone_error_logged_after_failed_capture(tmp_path):
    fake = _FakeGpuDesktopService()
    fake.gpu_error = RuntimeError("gpu boom")
    page = _make_page(fake)
    try:
        page.gpu_exe_edit.setText("C:/games/demo.exe")
        page.gpu_capture_button.click()
        assert _wait_until(
            lambda: "gpu boom" in page.log_panel.text()
            and page.gpu_capture_button.isEnabled()
        )
        page._on_event(
            {
                "kind": "error",
                "payload": {
                    "scope": "gpu",
                    "action": "gpu_probe",
                    "message": "probe failed later",
                },
            }
        )
        assert "probe failed later" in page.log_panel.text()
    finally:
        page.close()


def test_live_page_gpu_capture_requires_exe_and_respects_closed_guard(tmp_path):
    fake = _FakeGpuDesktopService()
    page = _make_page(fake)
    try:
        page.gpu_capture_button.click()
        assert fake.gpu_calls == []
        assert "目标程序" in page.log_panel.text()

        page.gpu_exe_edit.setText("C:/games/demo.exe")
        page.mark_closed()
        page.gpu_capture()
        QApplication.processEvents()
        assert fake.gpu_calls == []
    finally:
        page.close()


def test_live_page_gpu_cancel_button_sets_event_and_recovers_ui(tmp_path):
    fake = _FakeGpuDesktopService()
    fake.block = True
    page = _make_page(fake)
    try:
        page.gpu_exe_edit.setText("C:/games/demo.exe")
        page.gpu_capture_button.click()
        assert _wait_until(lambda: fake.frame_started.is_set())
        assert page.gpu_cancel_button.isEnabled()
        assert not page.gpu_capture_button.isEnabled()

        page.gpu_cancel_button.click()
        assert "正在取消" in page.log_panel.text()
        assert fake.cancel_events and fake.cancel_events[0].is_set()
        assert _wait_until(
            lambda: page.gpu_capture_button.isEnabled()
            and not page.gpu_cancel_button.isEnabled()
        )
        assert "GPU capture cancelled" in page.log_panel.text()
        assert not page.gpu_cancel_button.isEnabled()

        # Closed guard still rejects a late cancel click.
        page.mark_closed()
        log_before = page.log_panel.text()
        page.cancel_gpu_capture()
        assert page.log_panel.text() != log_before
        assert "服务已关闭" in page.log_panel.text()
    finally:
        page.close()


def test_live_page_gpu_browse_is_mockable(tmp_path, monkeypatch):
    fake = _FakeGpuDesktopService()
    page = _make_page(fake)
    try:
        exe = tmp_path / "game.exe"
        exe.write_bytes(b"MZ")
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileName",
            staticmethod(lambda *args, **kwargs: (str(exe), "Executable")),
        )
        page.gpu_browse_button.click()
        assert page.gpu_exe_edit.text() == str(exe)
    finally:
        page.close()


def test_live_page_gpu_progress_events_do_not_consume_unity_state(tmp_path):
    fake = _FakeGpuDesktopService()
    page = _make_page(fake)
    try:
        page._on_event(
            {
                "kind": "capture_progress",
                "payload": {
                    "scope": "gpu",
                    "phase": "started",
                    "action": "gpu_capture",
                    "frames": 1,
                },
            }
        )
        page._on_event(
            {
                "kind": "capture_progress",
                "payload": {
                    "scope": "gpu",
                    "phase": "completed",
                    "action": "gpu_capture",
                    "success": True,
                },
            }
        )
        page._on_event(
            {
                "kind": "capture_progress",
                "payload": {
                    "scope": "gpu",
                    "phase": "archived",
                    "action": "gpu_capture",
                    "scene": "gpu_1",
                },
            }
        )
        log = page.log_panel.text()
        assert "FrameDebugger" not in log
        assert "gpu_1" in log
    finally:
        page.close()


# ------------------------------------------------------- DesktopService


def test_desktop_service_gpu_delegation_and_closed_guard(tmp_path):
    class Core(_FakeCore):
        def __init__(self):
            super().__init__()
            self.calls = []
            self.shutdown_calls = 0

        def gpu_probe(self, api="d3d11"):
            self.calls.append(("probe", api))
            return {"api": api, "available": True}

        def gpu_capture_desktop_frame(
            self, exe, args="", frames=1, timeout=10.0, options=None, cancel_event=None
        ):
            self.calls.append(("frame", exe, args, frames, timeout, options))
            self.last_cancel_event = cancel_event
            return "capture"

        def gpu_replay_json(self, capture_path):
            self.calls.append(("replay", capture_path))
            return {"replay": {}}

        def gpu_shutdown(self):
            self.shutdown_calls += 1
            self.calls.append(("shutdown",))

    core = Core()
    bridge = DesktopService(core)
    try:
        assert bridge.gpu_probe() == {"api": "d3d11", "available": True}
        assert bridge.gpu_capture_desktop_frame("game.exe", "--x", 2, 3.0, {"a": 1}) == "capture"
        assert bridge.gpu_replay_json("dir") == {"replay": {}}
        assert bridge.gpu_shutdown() is None
        assert core.calls == [
            ("probe", "d3d11"),
            ("frame", "game.exe", "--x", 2, 3.0, {"a": 1}),
            ("replay", "dir"),
            ("shutdown",),
        ]
        cancel = threading.Event()
        assert bridge.gpu_capture_desktop_frame(
            "game.exe", cancel_event=cancel
        ) == "capture"
        assert core.last_cancel_event is cancel
        assert core.calls[-1] == ("frame", "game.exe", "", 1, 10.0, None)
    finally:
        bridge.close()

    # close() also dispatches GPU shutdown through the worker pool.
    core2 = Core()
    bridge2 = DesktopService(core2)
    bridge2.close()
    assert _wait_until(lambda: core2.shutdown_calls == 1)
    bridge2.wait_for_shutdown(timeout_ms=3000)

    # Closed bridge rejects GPU calls without touching the core.
    core3 = Core()
    bridge3 = DesktopService(core3)
    bridge3.close()
    with pytest.raises(RuntimeError, match="closed"):
        bridge3.gpu_capture_desktop_frame("game.exe")
    assert not any(call[0] == "frame" for call in core3.calls)


def test_capture_detail_rejects_truncated_or_missing_gpu_binary(tmp_path):
    from tests.gpu_capture_helpers import encode_capture_binary

    scene = "gpu_invalid_0001"
    scene_dir = tmp_path / scene
    doc = _write_scene_capture(scene_dir, "gpu_cap")
    cap_dir = scene_dir / "gpu" / "gpu_cap"
    (cap_dir / CAPTURE_BINARY_FILENAME).write_bytes(
        encode_capture_binary(doc, truncate=12)
    )
    report = ReportData(
        scene=scene,
        path=str(scene_dir),
        metadata={"app": "demo"},
        result={},
        logs={},
        captures=[{"name": "gpu_cap", "kind": "gpu", "size": 100}],
    )
    detail = CaptureDetail()
    try:
        detail.set_capture(report, "gpu_cap")
        assert detail.error
        assert detail.kind is None
        assert "capture binary" in detail.error or "无效" in detail.error

        (cap_dir / CAPTURE_BINARY_FILENAME).unlink()
        detail.set_capture(report, "gpu_cap")
        assert detail.error
        assert detail.kind is None
    finally:
        detail.close()
