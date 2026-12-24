"""Background workers for the desktop UI.

``ServiceWorker`` runs a callable on a ``QThreadPool`` thread and reports its
outcome through Qt signals, so slots connected on GUI objects are delivered on
the receiver's (GUI) thread by Qt's queued connections. Exceptions never escape
``run()``; they are forwarded through ``WorkerSignals.error``.
"""
from __future__ import annotations

import traceback

from PySide6.QtCore import QObject, QRunnable, Signal


def format_exception(exc):
    """Format an exception with optional traceback for log/error slots."""
    try:
        detail = traceback.format_exc()
    except Exception:
        detail = ""
    message = "{}: {}".format(type(exc).__name__, exc)
    if detail and detail.strip() and "NoneType: None" not in detail:
        return message + "\n" + detail.rstrip()
    return message


class WorkerSignals(QObject):
    """Signals emitted by :class:`ServiceWorker`."""

    result = Signal(object)
    error = Signal(str)
    finished = Signal()


class ServiceWorker(QRunnable):
    """Run ``fn(*args, **kwargs)`` off the GUI thread."""

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()
        self.setAutoDelete(True)

    @staticmethod
    def _format_error(exc):
        return format_exception(exc)

    def run(self):  # noqa: D401 - QRunnable entry point
        try:
            result = self.fn(*self.args, **self.kwargs)
        except BaseException as exc:  # never let an exception escape QRunnable
            try:
                self.signals.error.emit(self._format_error(exc))
            except Exception:
                pass
        else:
            try:
                self.signals.result.emit(result)
            except Exception as exc:
                try:
                    self.signals.error.emit(self._format_error(exc))
                except Exception:
                    pass
        finally:
            try:
                self.signals.finished.emit()
            except Exception:
                pass
