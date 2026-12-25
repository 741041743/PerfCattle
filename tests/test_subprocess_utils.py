# -*- coding: utf-8 -*-
"""Windows console-window suppression for external commands."""
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from perfcattle.core import subprocess_utils as su
from perfcattle.core.adb_client import ADB
from perfcattle.device.android import AndroidDevice


def test_no_window_kwargs_platform():
    if os.name == "nt":
        kwargs = su.no_window_kwargs()
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        merged = su.no_window_kwargs(subprocess.CREATE_NEW_PROCESS_GROUP)
        assert merged["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert merged["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert su.no_window_kwargs() == {}


def test_no_window_kwargs_non_windows(monkeypatch):
    monkeypatch.setattr(su.os, "name", "posix")
    assert su.no_window_kwargs() == {}
    assert su.no_window_kwargs(0x200) == {}


def test_run_hidden_merges_creationflags():
    fake_run = MagicMock(return_value="ok")
    with patch.object(su.subprocess, "run", fake_run):
        result = su.run_hidden(
            ["adb"], capture_output=True, timeout=5, creationflags=0x200
        )
    assert result == "ok"
    args, kwargs = fake_run.call_args
    assert args == (["adb"],)
    assert kwargs["capture_output"] is True
    assert kwargs["timeout"] == 5
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert kwargs["creationflags"] & 0x200
    else:
        assert kwargs["creationflags"] == 0x200


def test_popen_and_call_hidden():
    if os.name != "nt":
        pytest.skip("Windows-specific flags")
    fake_popen = MagicMock(return_value="proc")
    with patch.object(su.subprocess, "Popen", fake_popen):
        assert (
            su.popen_hidden(
                ["scrcpy"], creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
            )
            == "proc"
        )
    _, kwargs = fake_popen.call_args
    assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP

    fake_call = MagicMock(return_value=0)
    with patch.object(su.subprocess, "call", fake_call):
        assert su.call_hidden(["cmd"]) == 0
    _, kwargs = fake_call.call_args
    assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_adb_and_android_device_calls_hide_console_window():
    if os.name != "nt":
        pytest.skip("Windows-specific CREATE_NO_WINDOW assertion")
    fake_result = MagicMock(stdout=b"", stderr=b"", returncode=0, text="", args=[])

    client = ADB.__new__(ADB)
    client.adb_path = "adb"
    with patch("subprocess.run", return_value=fake_result) as run:
        client.shell_result("echo hi", "serial")
    _, kwargs = run.call_args
    assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW

    device = AndroidDevice.__new__(AndroidDevice)
    with patch("subprocess.run", return_value=fake_result) as run:
        device.execCmd("adb devices")
    _, kwargs = run.call_args
    assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
