# -*- coding: utf-8 -*-
"""Helpers for launching console child processes without visible windows on Windows.

The packaged desktop app is a windowed (no-console) process. On Windows, any
console executable started without ``CREATE_NO_WINDOW`` gets a new console
window, which flashes (and piles up when sampling runs every second). Use
these helpers for every external command (adb, python workers, scrcpy, ...).
"""
from __future__ import annotations

import os
import subprocess

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def no_window_kwargs(creationflags: int = 0) -> dict:
    """Return extra ``subprocess`` kwargs that suppress console windows."""
    if os.name != "nt":
        return {}
    flags = int(creationflags or 0)
    if _CREATE_NO_WINDOW:
        flags |= _CREATE_NO_WINDOW
    if not flags:
        return {}
    return {"creationflags": flags}


def run_hidden(args, **kwargs):
    """``subprocess.run`` that never opens a console window on Windows."""
    existing = int(kwargs.pop("creationflags", 0) or 0)
    kwargs.update(no_window_kwargs(existing))
    return subprocess.run(args, **kwargs)


def popen_hidden(args, **kwargs):
    """``subprocess.Popen`` that never opens a console window on Windows."""
    existing = int(kwargs.pop("creationflags", 0) or 0)
    kwargs.update(no_window_kwargs(existing))
    return subprocess.Popen(args, **kwargs)


def call_hidden(args, **kwargs):
    """``subprocess.call`` that never opens a console window on Windows."""
    existing = int(kwargs.pop("creationflags", 0) or 0)
    kwargs.update(no_window_kwargs(existing))
    return subprocess.call(args, **kwargs)
