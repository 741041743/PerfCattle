"""Qt signal bridge over :class:`perfcattle.application.service.PerfCattleService`.

The application facade publishes events synchronously from whichever thread
produces them (for example the APM sampler thread). ``DesktopService``
subscribes once and re-emits every event as the Qt signal ``eventReceived``
carrying the original ``AppEvent`` object. Because the bridge and its receivers
live on the GUI thread, Qt queues cross-thread emissions onto the GUI thread;
widgets must never be touched directly from facade callbacks.
"""
from __future__ import annotations

from logzero import logger
from PySide6.QtCore import QObject, QThreadPool, Signal

from perfcattle.application.service import PerfCattleService


class DesktopService(QObject):
    """Qt-friendly wrapper around the Flask-free application facade."""

    #: Emitted for every facade ``AppEvent`` (metric, capture_progress,
    #: unity_status, error, report_complete). Payload is the AppEvent itself.
    eventReceived = Signal(object)
    #: Convenience signal with the human-readable message of ``error`` events.
    errorOccurred = Signal(str)

    def __init__(self, core=None, parent=None):
        super().__init__(parent)
        self._core = core if core is not None else PerfCattleService()
        self._closed = False
        self._unsubscribe = None
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(4)
        subscribe = getattr(self._core, "subscribe", None)
        if callable(subscribe):
            try:
                self._unsubscribe = subscribe(self._on_core_event)
            except Exception:
                logger.exception("failed to subscribe desktop service")

    # ------------------------------------------------------------ properties

    @property
    def core(self):
        """The underlying :class:`PerfCattleService` (or injected fake)."""
        return self._core

    @property
    def worker_pool(self):
        """Thread pool shared by desktop pages for background service calls."""
        return self._pool

    @property
    def is_closed(self):
        return self._closed

    # --------------------------------------------------------------- events

    def _on_core_event(self, event):
        if self._closed:
            return
        try:
            self.eventReceived.emit(event)
        except Exception:
            logger.exception("failed to forward application event")
        kind = getattr(event, "kind", None)
        if kind is None and isinstance(event, dict):
            kind = event.get("kind")
        if kind == "error":
            payload = getattr(event, "payload", None)
            if not isinstance(payload, dict):
                payload = event if isinstance(event, dict) else {}
            message = (
                payload.get("message")
                or payload.get("error")
                or "application error"
            )
            try:
                self.errorOccurred.emit(str(message))
            except Exception:
                logger.exception("failed to forward application error")

    # ------------------------------------------------------------ delegation

    def list_devices(self, platform):
        return self._core.list_devices(platform)

    def list_packages(self, platform, device):
        return self._core.list_packages(platform, device)

    def describe_device(self, platform, device):
        return self._core.describe_device(platform, device)

    def select_target(self, platform, device, package, process=None, **kwargs):
        return self._core.select_target(
            platform, device, package, process, **kwargs
        )

    def start_apm(self, options):
        return self._core.start_apm(options)

    def stop_apm(self):
        return self._core.stop_apm()

    def unity_status(self):
        return self._core.unity_status()

    def capture_unity_frame(self, frames=1, timeout=10):
        return self._core.capture_unity_frame(frames=frames, timeout=timeout)

    def list_reports(self):
        return self._core.list_reports()

    def load_report(self, scene):
        return self._core.load_report(scene)

    def export_report(self, scene, destination):
        return self._core.export_report(scene, destination)

    # -------------------------------------------------------------- shutdown

    def close(self):
        """Unsubscribe from the facade and stop an active capture cleanly."""
        if self._closed:
            return
        self._closed = True
        unsubscribe = self._unsubscribe
        self._unsubscribe = None
        if callable(unsubscribe):
            try:
                unsubscribe()
            except Exception:
                logger.exception("failed to unsubscribe desktop service")
        core = self._core
        try:
            active = bool(getattr(core, "is_running", False)) or bool(
                getattr(core, "is_stopping", False)
            )
        except Exception:
            active = False
        if active:
            stop = getattr(core, "stop_apm", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    logger.exception("failed to stop capture on shutdown")

    def shutdown(self):
        """Alias for :meth:`close`."""
        self.close()
