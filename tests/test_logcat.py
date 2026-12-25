# -*- coding: utf-8 -*-
"""Logcat command builder and LogcatSession streaming tests."""
from __future__ import annotations

import sys
import threading
import time

import pytest

from perfcattle.application.logcat import LogcatSession
from perfcattle.application.models import CaptureOptions
from perfcattle.application.service import PerfCattleService


class _Devices:
    def getIdbyDevice(self, device, platform):
        return "serial-1"


class _Store:
    report_dir = "."


class _Selection:
    def save_selection(self, *args, **kwargs):
        return {}


def _service():
    return PerfCattleService(
        devices=_Devices(), store=_Store(), selection_cache=_Selection()
    )


def test_logcat_command_builds_adb_args():
    service = _service()
    command = service.logcat_command(
        "Android",
        "Pixel(Pixel 8)",
        process="123:com.example.game",
        app_only=True,
        adb_path="adb-test",
    )
    assert command == [
        "adb-test",
        "-s",
        "serial-1",
        "logcat",
        "-v",
        "threadtime",
        "--pid",
        "123",
    ]
    all_logs = service.logcat_command(
        "Android",
        "Pixel(Pixel 8)",
        process="123:com.example.game",
        app_only=False,
        adb_path="adb-test",
    )
    assert "--pid" not in all_logs
    with pytest.raises(ValueError):
        service.logcat_command("iOS", "udid-1", adb_path="adb-test")
    with pytest.raises(ValueError):
        service.logcat_command("Android", "", adb_path="adb-test")


def test_logcat_session_streams_and_finishes():
    lines = []
    errors = []
    done = threading.Event()
    session = LogcatSession(
        [
            sys.executable,
            "-u",
            "-c",
            "print('line-a', flush=True); print('line-b', flush=True)",
        ],
        on_line=lines.append,
        on_error=errors.append,
        on_finished=done.set,
    )
    session.start()
    try:
        assert done.wait(5.0)
    finally:
        session.stop()
    assert lines == ["line-a", "line-b"]
    assert errors == []


def test_logcat_session_stop_terminates_process():
    lines = []
    started = threading.Event()

    def on_line(line):
        lines.append(line)
        started.set()

    session = LogcatSession(
        [
            sys.executable,
            "-u",
            "-c",
            "import time; print('hello', flush=True); time.sleep(30)",
        ],
        on_line=on_line,
    )
    session.start()
    try:
        assert started.wait(5.0)
        assert session.is_running
    finally:
        session.stop(timeout=2.0)
    assert not session.is_running
    assert "hello" in lines
