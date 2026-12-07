"""Text-mode timers fire only when the tester says so (/silence, /wait, /timeout).

Real timers would time a tester out while they type; the voice pipeline (Plan 2) uses real ones.
"""

from __future__ import annotations

import asyncio

from receptionist.brain.ports.call_runtime import EventSink
from receptionist.core.call.events import TimerFired, TimerName


class ManualCallTimers:
    """The call runtime's `Timers` (runtime design §7.5): each timer keeps the generation it was
    started with, and `fire` submits it, so the core can drop a stale fire."""

    def __init__(self) -> None:
        self._ack_handle: asyncio.TimerHandle | None = None
        self._sink: EventSink | None = None
        self._running: dict[TimerName, tuple[float, int]] = {}  # timer → (seconds, generation)

    def bind(self, sink: EventSink) -> None:
        self._sink = sink

    def start(self, timer: TimerName, seconds: float, generation: int) -> None:
        self.cancel(timer)
        self._running[timer] = (seconds, generation)
        if timer is TimerName.SCREENING_WAIT:
            self._ack_handle = asyncio.get_running_loop().call_later(seconds, self.fire, timer)

    def cancel(self, timer: TimerName) -> None:
        if timer is TimerName.SCREENING_WAIT and self._ack_handle is not None:
            self._ack_handle.cancel()
            self._ack_handle = None
        self._running.pop(timer, None)

    def cancel_all(self) -> None:
        for timer in list(self._running):
            self.cancel(timer)

    def is_running(self, timer: TimerName) -> bool:
        return timer in self._running

    def fire(self, timer: TimerName) -> bool:
        """Fire a running timer now. Returns False if it isn't running."""
        if timer not in self._running:
            return False
        if self._sink is None:
            raise RuntimeError("ManualCallTimers.bind() must be called before firing")
        _, generation = self._running[timer]
        self.cancel(timer)
        self._sink(TimerFired(timer, generation))
        return True
