"""Android logcat streaming helper for the desktop application."""
from __future__ import annotations

import subprocess
import threading

from logzero import logger

from perfcattle.core.subprocess_utils import no_window_kwargs


class LogcatSession:
    """Run ``adb logcat`` and forward each line to callbacks off the GUI thread."""

    def __init__(self, command, on_line=None, on_error=None, on_finished=None):
        self.command = [str(part) for part in (command or [])]
        self._on_line = on_line
        self._on_error = on_error
        self._on_finished = on_finished
        self._process = None
        self._thread = None
        self._stop_event = threading.Event()

    @property
    def is_running(self):
        process = self._process
        return bool(process is not None and process.poll() is None)

    def start(self):
        if not self.command:
            raise ValueError("logcat command is empty")
        if self.is_running:
            raise RuntimeError("logcat is already running")
        self._stop_event.clear()
        kwargs = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        kwargs.update(no_window_kwargs())
        process = subprocess.Popen(self.command, **kwargs)
        self._process = process
        thread = threading.Thread(
            target=self._read_loop,
            name="perfcattle-logcat",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _read_loop(self):
        process = self._process
        stopped = False
        try:
            if process is not None and process.stdout is not None:
                for line in process.stdout:
                    if self._stop_event.is_set():
                        stopped = True
                        break
                    text = str(line).rstrip("\r\n")
                    if text and self._on_line is not None:
                        try:
                            self._on_line(text)
                        except Exception:
                            logger.debug("logcat line callback failed", exc_info=True)
            if process is not None:
                code = process.poll()
                if (
                    not stopped
                    and not self._stop_event.is_set()
                    and code not in (None, 0)
                    and self._on_error is not None
                ):
                    self._on_error(
                        "logcat exited with code {}".format(code)
                    )
        except Exception as exc:
            if self._on_error is not None:
                try:
                    self._on_error(str(exc))
                except Exception:
                    pass
        finally:
            if self._on_finished is not None:
                try:
                    self._on_finished()
                except Exception:
                    pass

    def stop(self, timeout=2.0):
        self._stop_event.set()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except Exception:
                pass
            try:
                process.wait(timeout=timeout)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=timeout)
                except Exception:
                    pass
        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=timeout)
        if process is not None:
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except Exception:
                pass
        self._process = None
        self._thread = None
