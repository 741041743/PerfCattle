"""Thread-safe event publication for the application service facade.

Event kinds and payload shapes
------------------------------

``metric``
    ``{"metric": str, "values": dict, "timestamp": float, "platform": str,
    "device": str, "package": str}``
    One event per metric sampled by ``PerfCattleService.start_apm``. ``values``
    mirrors the corresponding Flask route payload (for example
    ``{"appCpuRate": .., "systemCpuRate": ..}`` for ``cpu``).

``capture_progress``
    ``{"phase": "started" | "completed" | "failed", "action": str,
    "frames": int, "timeout": float, ...}``
    Published around ``capture_unity_frame``. ``completed`` adds ``result`` and
    ``success``; ``failed`` adds ``error``.

``unity_status``
    The dict returned by ``unity_capture.status()``.

``error``
    ``{"scope": str, "message": str, "error": str, "exception": str,
    "timestamp": float, ...}``
    ``scope`` is ``"metric"``, ``"unity"`` or another subsystem name. Sampling
    failures include ``"metric"`` and still contain the original message.

``report_complete``
    ``{"scene": str, "report": ReportInfo, "timestamp": float}``
    Published by ``stop_apm`` after the session's report has been archived.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from logzero import logger


@dataclass(frozen=True)
class AppEvent:
    kind: str
    payload: dict = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


class EventBus:
    """Synchronous fan-out bus with isolated, lock-free callback invocation."""

    def __init__(self):
        self._lock = threading.RLock()
        self._subscribers = {}
        self._next_id = 0

    def subscribe(self, callback):
        if not callable(callback):
            raise TypeError("event callback must be callable")
        with self._lock:
            self._next_id += 1
            token = self._next_id
            self._subscribers[token] = callback

        def unsubscribe():
            with self._lock:
                self._subscribers.pop(token, None)

        return unsubscribe

    def publish(self, kind, payload=None):
        if isinstance(kind, AppEvent):
            event = kind
        else:
            event = AppEvent(kind=str(kind), payload=dict(payload or {}))
        with self._lock:
            callbacks = list(self._subscribers.values())
        for callback in callbacks:
            try:
                callback(event)
            except Exception:
                # A broken observer must never break other subscribers or the
                # producer (for example the background sampling loop).
                logger.exception("application event callback failed")
        return event

    @property
    def subscriber_count(self):
        with self._lock:
            return len(self._subscribers)
