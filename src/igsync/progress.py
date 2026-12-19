"""Thread-safe, throttled progress reporting for the sync engine.

The engine calls :meth:`ProgressReporter.report` freely from whichever thread
is doing the work; readers pull the latest event through :meth:`snapshot`.
Updates are throttled to one per ``interval`` seconds so a tight download loop
cannot flood the status endpoint or the log, but phase changes and completion
always flush immediately so the UI never shows a stale phase.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

#: Canonical phase names surfaced to the UI.
PHASES = ("scan", "upload", "download", "verify")

#: Keys carried by every event. Absent keys mean "not known yet".
EVENT_KEYS = (
    "phase",
    "current",
    "total",
    "filename",
    "bytes_done",
    "bytes_total",
    "speed_bps",
    "retry_count",
    "backoff_sec",
    "done",
)


class ProgressReporter:
    """Collect progress events and hand out a throttled snapshot."""

    def __init__(
        self,
        on_emit: Callable[[dict[str, Any]], None] | None = None,
        *,
        interval: float = 0.3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._interval = max(0.0, interval)
        self._clock = clock
        self._on_emit = on_emit
        self._event: dict[str, Any] = {"phase": "scan", "done": False}
        self._last_emit = float("-inf")
        self._seq = 0

    def report(
        self,
        *,
        phase: str,
        current: int | None = None,
        total: int | None = None,
        filename: str | None = None,
        bytes_done: int | None = None,
        bytes_total: int | None = None,
        speed_bps: float | None = None,
        retry_count: int | None = None,
        backoff_sec: float | None = None,
        done: bool = False,
    ) -> dict[str, Any] | None:
        """Record one progress update; return the event if it was emitted."""

        now = self._clock()
        with self._lock:
            previous = self._event
            phase_changed = previous.get("phase") != phase
            if phase_changed:
                # Start clean so a stale filename or counter never leaks into
                # the next phase.
                event: dict[str, Any] = {"phase": phase, "done": bool(done)}
            else:
                event = dict(previous)
                event["done"] = bool(done)
            for key, value in (
                ("current", current),
                ("total", total),
                ("filename", filename),
                ("bytes_done", bytes_done),
                ("bytes_total", bytes_total),
                ("speed_bps", speed_bps),
                ("retry_count", retry_count),
                ("backoff_sec", backoff_sec),
            ):
                if value is not None:
                    event[key] = value
            event["updated_at"] = now

            must_flush = done or phase_changed
            if not must_flush and (now - self._last_emit) < self._interval:
                self._event = event
                return None
            self._event = event
            self._last_emit = now
            self._seq += 1
            snapshot = dict(event)
            snapshot["seq"] = self._seq

        if self._on_emit is not None:
            try:
                self._on_emit(snapshot)
            except Exception:  # noqa: BLE001 - progress must never break a sync
                pass
        return snapshot

    def snapshot(self) -> dict[str, Any]:
        """Latest event; safe to call from any thread."""

        with self._lock:
            data = dict(self._event)
            data["seq"] = self._seq
            return data

    def reset(self, phase: str = "scan") -> None:
        """Forget the previous run so a new job starts from a clean slate."""

        with self._lock:
            self._event = {"phase": phase, "done": False}
            self._last_emit = float("-inf")
            self._seq += 1


class SpeedMeter:
    """Rolling throughput estimate based on bytes seen so far."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self._base_bytes = 0

    def reset(self, base_bytes: int = 0) -> None:
        self._start = self._clock()
        self._base_bytes = base_bytes

    def bps(self, bytes_done: int) -> float | None:
        elapsed = self._clock() - self._start
        if elapsed <= 0:
            return None
        delta = bytes_done - self._base_bytes
        if delta <= 0:
            return None
        return delta / elapsed
