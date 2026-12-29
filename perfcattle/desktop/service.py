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
from PySide6.QtCore import QCoreApplication, QObject, QThread, QThreadPool, Signal

from perfcattle.application.service import PerfCattleService
from perfcattle.desktop.workers import ServiceWorker


class DesktopService(QObject):
    """Qt-friendly wrapper around the Flask-free application facade."""

    #: Emitted for every facade ``AppEvent`` (metric, capture_progress,
    #: unity_status, error, report_complete). Payload is the AppEvent itself.
    #: ``MainWindow`` listens for ``report_complete`` and terminal
    #: ``capture_progress`` archive events to refresh the report list; other
    #: events (including ordinary ``metric`` samples) must not trigger scans.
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

    @property
    def is_running(self):
        try:
            return bool(getattr(self._core, "is_running", False))
        except Exception:
            return False

    @property
    def is_stopping(self):
        try:
            return bool(getattr(self._core, "is_stopping", False))
        except Exception:
            return False

    @property
    def is_active(self):
        """True while a capture is running or still stopping (retryable)."""
        return self.is_running or self.is_stopping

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

    def _require_open(self, method):
        if self._closed:
            raise RuntimeError(
                "DesktopService is closed; cannot call {}".format(method)
            )

    def list_devices(self, platform):
        self._require_open("list_devices")
        return self._core.list_devices(platform)

    def list_packages(self, platform, device):
        self._require_open("list_packages")
        return self._core.list_packages(platform, device)

    def list_processes(self, platform, device, package, **kwargs):
        self._require_open("list_processes")
        return self._core.list_processes(platform, device, package, **kwargs)

    def list_ios_processes(self, device, package):
        self._require_open("list_ios_processes")
        return self._core.list_ios_processes(device, package)

    def launch_app(self, platform, device, package):
        self._require_open("launch_app")
        return self._core.launch_app(platform, device, package)

    def load_selection(self):
        self._require_open("load_selection")
        return self._core.load_selection()

    def save_selection(
        self, platform, device, package_name=None, process_name=None,
        ios_targets=None,
    ):
        self._require_open("save_selection")
        return self._core.save_selection(
            platform,
            device,
            package_name=package_name,
            process_name=process_name,
            ios_targets=ios_targets,
        )

    def describe_device(self, platform, device):
        self._require_open("describe_device")
        return self._core.describe_device(platform, device)

    def select_target(self, platform, device, package, process=None, **kwargs):
        self._require_open("select_target")
        return self._core.select_target(
            platform, device, package, process, **kwargs
        )

    def start_apm(self, options):
        self._require_open("start_apm")
        session = self._core.start_apm(options)
        if self._closed:
            # close() ran while start_apm was still resolving the target and
            # before the session entered RUNNING, so close() could not
            # schedule a shutdown stop. Stop the just-started session on this
            # worker thread, then reject the start.
            try:
                stop = getattr(self._core, "stop_apm", None)
                if callable(stop):
                    stop()
            except Exception:
                logger.exception(
                    "failed to stop capture started during close"
                )
            raise RuntimeError("DesktopService is closed")
        return session

    def stop_apm(self):
        self._require_open("stop_apm")
        return self._core.stop_apm()

    def unity_status(self):
        self._require_open("unity_status")
        return self._core.unity_status()

    def unity_versions(self):
        self._require_open("unity_versions")
        return self._core.unity_versions()

    def unity_arm(
        self,
        platform,
        device,
        package,
        process=None,
        deep_profiling=False,
        areas=None,
        record=False,
        fresh=False,
    ):
        self._require_open("unity_arm")
        return self._core.unity_arm(
            platform,
            device,
            package,
            process=process,
            deep_profiling=deep_profiling,
            areas=areas,
            record=record,
            fresh=fresh,
        )

    def unity_wait(
        self,
        platform,
        device,
        package,
        process=None,
        deep_profiling=False,
        areas=None,
        record=False,
        fresh=False,
        timeout=15.0,
    ):
        self._require_open("unity_wait")
        return self._core.unity_wait(
            platform,
            device,
            package,
            process=process,
            deep_profiling=deep_profiling,
            areas=areas,
            record=record,
            fresh=fresh,
            timeout=timeout,
        )

    def unity_start(
        self,
        platform,
        device,
        package,
        process=None,
        deep_profiling=False,
        areas=None,
        record=True,
    ):
        self._require_open("unity_start")
        return self._core.unity_start(
            platform,
            device,
            package,
            process=process,
            deep_profiling=deep_profiling,
            areas=areas,
            record=record,
        )

    def unity_stop(self):
        self._require_open("unity_stop")
        return self._core.unity_stop()

    def unity_disarm(self, stop=False, discard=False, idle_only=False):
        self._require_open("unity_disarm")
        return self._core.unity_disarm(
            stop=stop, discard=discard, idle_only=idle_only
        )

    def unity_options(self, deep_profiling=None, areas=None):
        self._require_open("unity_options")
        return self._core.unity_options(
            deep_profiling=deep_profiling, areas=areas
        )

    def unity_stats(self):
        self._require_open("unity_stats")
        return self._core.unity_stats()

    def unity_snapshot(self, flags=None):
        self._require_open("unity_snapshot")
        return self._core.unity_snapshot(flags=flags)

    def list_unity_captures(self, kind):
        self._require_open("list_unity_captures")
        return self._core.list_unity_captures(kind)

    def load_unity_capture(self, scene, name):
        self._require_open("load_unity_capture")
        return self._core.load_unity_capture(scene, name)

    def export_unity_helper(self, destination):
        self._require_open("export_unity_helper")
        return self._core.export_unity_helper(destination)

    def ios_dependencies_check(self, device):
        self._require_open("ios_dependencies_check")
        return self._core.ios_dependencies_check(device)

    def ios_dependencies_status(self, profile):
        self._require_open("ios_dependencies_status")
        return self._core.ios_dependencies_status(profile)

    def ios_dependencies_install(self, profile):
        self._require_open("ios_dependencies_install")
        return self._core.ios_dependencies_install(profile)

    def logcat_command(self, platform, device, process=None, app_only=True, **kwargs):
        self._require_open("logcat_command")
        return self._core.logcat_command(
            platform,
            device,
            process=process,
            app_only=app_only,
            **kwargs,
        )

    def capture_unity_frame(self, frames=1, timeout=10):
        self._require_open("capture_unity_frame")
        return self._core.capture_unity_frame(frames=frames, timeout=timeout)

    def gpu_probe(self, api="d3d11"):
        self._require_open("gpu_probe")
        return self._core.gpu_probe(api)

    def gpu_start_capture(self, exe, args="", options=None):
        self._require_open("gpu_start_capture")
        return self._core.gpu_start_capture(exe, args, options)

    def gpu_trigger_capture(self, session, frames=1):
        self._require_open("gpu_trigger_capture")
        return self._core.gpu_trigger_capture(session, frames)

    def gpu_stop_capture(self, session):
        self._require_open("gpu_stop_capture")
        return self._core.gpu_stop_capture(session)

    def resolve_activity(self, platform, device, package):
        self._require_open("resolve_activity")
        return self._core.resolve_activity(platform, device, package)

    def gpu_capture_android_frame(
        self,
        platform,
        device,
        package,
        api="vulkan",
        frames=1,
        timeout=15.0,
        activity=None,
        wait_trigger=False,
        trigger_delay_ms=0,
        options=None,
        cancel_event=None,
        manual_trigger=False,
    ):
        self._require_open("gpu_capture_android_frame")
        kwargs = {}
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        result = self._core.gpu_capture_android_frame(
            platform,
            device,
            package,
            api=api,
            frames=frames,
            timeout=timeout,
            activity=activity,
            wait_trigger=wait_trigger,
            trigger_delay_ms=trigger_delay_ms,
            options=options,
            manual_trigger=manual_trigger,
            **kwargs,
        )
        if self._closed:
            raise RuntimeError("DesktopService is closed")
        return result

    def gpu_trigger_android_capture(self):
        self._require_open("gpu_trigger_android_capture")
        result = self._core.gpu_trigger_android_capture()
        if self._closed:
            raise RuntimeError("DesktopService is closed")
        return result

    def unified_android_frame_capture(
        self,
        platform,
        device,
        package,
        api="auto",
        timeout=30.0,
        activity=None,
        options=None,
        cancel_event=None,
        frame_debugger_timeout=10.0,
    ):
        self._require_open("unified_android_frame_capture")
        kwargs = {}
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        result = self._core.unified_android_frame_capture(
            platform,
            device,
            package,
            api=api,
            timeout=timeout,
            activity=activity,
            options=options,
            frame_debugger_timeout=frame_debugger_timeout,
            **kwargs,
        )
        if self._closed:
            raise RuntimeError("DesktopService is closed")
        return result

    def unified_trigger_android_capture(self):
        self._require_open("unified_trigger_android_capture")
        result = self._core.unified_trigger_android_capture()
        if self._closed:
            raise RuntimeError("DesktopService is closed")
        return result

    def list_unified_captures(self):
        self._require_open("list_unified_captures")
        return self._core.list_unified_captures()

    def load_unified_capture(self, scene, name):
        self._require_open("load_unified_capture")
        return self._core.load_unified_capture(scene, name)

    def gpu_capture_desktop_frame(
        self,
        exe,
        args="",
        frames=1,
        timeout=10.0,
        options=None,
        cancel_event=None,
    ):
        self._require_open("gpu_capture_desktop_frame")
        kwargs = {}
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        result = self._core.gpu_capture_desktop_frame(
            exe, args=args, frames=frames, timeout=timeout, options=options, **kwargs
        )
        if self._closed:
            # close() ran while the GPU capture was in flight; best-effort
            # GPU shutdown has already been scheduled, so reject the result.
            raise RuntimeError("DesktopService is closed")
        return result

    def gpu_replay_json(self, capture_path):
        self._require_open("gpu_replay_json")
        return self._core.gpu_replay_json(capture_path)

    def gpu_shutdown(self):
        self._require_open("gpu_shutdown")
        return self._core.gpu_shutdown()

    def list_reports(self):
        self._require_open("list_reports")
        return self._core.list_reports()

    def load_report(self, scene):
        self._require_open("load_report")
        return self._core.load_report(scene)

    def export_report(self, scene, destination):
        self._require_open("export_report")
        return self._core.export_report(scene, destination)

    def export_html(self, scene, destination=None, summary=None):
        self._require_open("export_html")
        return self._core.export_html(scene, destination, summary=summary)

    # -------------------------------------------------------------- shutdown

    @staticmethod
    def _on_gui_thread():
        app = QCoreApplication.instance()
        if app is None:
            return False
        try:
            return QThread.currentThread() == app.thread()
        except Exception:
            return False

    def _schedule_shutdown_stop(self):
        core = self._core
        try:
            active = bool(getattr(core, "is_running", False)) or bool(
                getattr(core, "is_stopping", False)
            )
        except Exception:
            active = False
        if not active:
            return
        stop = getattr(core, "stop_apm", None)
        if not callable(stop):
            return

        def run_stop():
            try:
                stop()
            except Exception:
                logger.exception("failed to stop capture on shutdown")

        if not self._on_gui_thread():
            run_stop()
            return
        # Device joins/finalization can take seconds: never block the GUI
        # thread's closeEvent on core.stop_apm().
        worker = ServiceWorker(run_stop)
        try:
            # Ownership transfers to the pool (auto-delete); keep only the
            # local reference so no dangling C++ wrapper is retained.
            self._pool.start(worker)
        except Exception:
            logger.exception("failed to schedule capture stop on shutdown")

    def _schedule_gpu_shutdown(self):
        core = self._core
        shutdown = getattr(core, "gpu_shutdown", None)
        if not callable(shutdown):
            return

        def run():
            try:
                shutdown()
            except Exception:
                logger.exception("failed to shut down GPU controller")

        if not self._on_gui_thread():
            run()
            return
        worker = ServiceWorker(run)
        try:
            self._pool.start(worker)
        except Exception:
            logger.exception("failed to schedule GPU shutdown on close")

    def _schedule_unity_disarm(self):
        core = self._core
        disarm = getattr(core, "unity_disarm", None)
        if not callable(disarm):
            return

        def run():
            try:
                # Free an idle Unity connection (the PlayerConnection socket
                # only has one slot); an active recording is left to stop_apm.
                disarm(stop=True, discard=True, idle_only=True)
            except Exception:
                logger.debug("failed to disarm idle Unity session", exc_info=True)

        worker = ServiceWorker(run)
        try:
            self._pool.start(worker)
        except Exception:
            logger.debug("failed to schedule Unity disarm on close", exc_info=True)

    def close(self):
        """Make the bridge inert, unsubscribe and stop an active capture.

        Idempotent. Pending queued pool tasks are discarded; in-flight bridge
        calls are rejected by ``_require_open`` before touching the core. The
        shutdown stop is dispatched to the worker pool from the GUI thread so
        closing the window does not block on device I/O.
        """
        if self._closed:
            return
        self._closed = True
        mark_core_closed = getattr(self._core, "mark_closed", None)
        if callable(mark_core_closed):
            try:
                mark_core_closed()
            except Exception:
                logger.exception("failed to mark core service closed")
        unsubscribe = self._unsubscribe
        self._unsubscribe = None
        if callable(unsubscribe):
            try:
                unsubscribe()
            except Exception:
                logger.exception("failed to unsubscribe desktop service")
        try:
            self._pool.clear()
        except Exception:
            logger.exception("failed to clear desktop worker pool")
        self._schedule_shutdown_stop()
        self._schedule_gpu_shutdown()
        self._schedule_unity_disarm()

    def shutdown(self):
        """Alias for :meth:`close`."""
        self.close()

    def wait_for_shutdown(self, timeout_ms=None):
        """Block until queued shutdown workers finish (or ``timeout_ms``).

        Intended to be called after :meth:`close` once the Qt event loop has
        exited (for example in ``app.main``'s ``finally`` block), so the
        shutdown capture stop is deterministically awaited before the process
        exits. Safe to call when idle. Returns ``True`` if all workers
        finished, ``False`` on timeout.
        """
        timeout = -1 if timeout_ms is None else int(timeout_ms)
        return bool(self._pool.waitForDone(timeout))
