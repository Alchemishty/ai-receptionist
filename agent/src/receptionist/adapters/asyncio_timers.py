"""Real call timers for the voice worker (voice design, Task 3).

Text mode uses `ManualCallTimers`; a live call uses these. Every method is synchronous: a
timer is a `loop.call_later` handle, and its fire submits `TimerFired` to the call's sink.
"""

from __future__ import annotations

import asyncio
import math

from receptionist.brain.ports.call_runtime import EventSink
from receptionist.core.call.events import TimerFired, TimerName


class AsyncioCallTimers:
    """The `Timers` port on the running event loop. A fire carries the generation its timer
    was started with, so the core can drop a stale one. Start timers from the call's loop."""

    def __init__(self) -> None:
        self._sink: EventSink | None = None
        self._handles: dict[TimerName, asyncio.TimerHandle] = {}

    def bind(self, sink: EventSink) -> None:
        self._sink = sink

    def start(self, timer: TimerName, seconds: float, generation: int) -> None:
        if self._sink is None:
            raise RuntimeError("AsyncioCallTimers.bind() must be called before start()")
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(
                f"AsyncioCallTimers.start: seconds must be finite and >= 0, got {seconds}"
            )
        self.cancel(timer)
        self._handles[timer] = asyncio.get_running_loop().call_later(
            seconds, self._fire, timer, generation
        )

    def cancel(self, timer: TimerName) -> None:
        handle = self._handles.pop(timer, None)
        if handle is not None:
            handle.cancel()

    def cancel_all(self) -> None:
        for handle in self._handles.values():
            handle.cancel()
        self._handles.clear()

    def _fire(self, timer: TimerName, generation: int) -> None:
        self._handles.pop(timer, None)
        if self._sink is not None:
            self._sink(TimerFired(timer, generation))
