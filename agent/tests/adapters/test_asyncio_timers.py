"""Real asyncio timers for the voice worker (voice design, Task 3)."""

from __future__ import annotations

import asyncio

import pytest

from receptionist.adapters.asyncio_timers import AsyncioCallTimers
from receptionist.core.call.events import Event, TimerFired, TimerName

SHORT_SECONDS = 0.05
SETTLE_SECONDS = 0.15


def _bound() -> tuple[AsyncioCallTimers, list[Event]]:
    timers = AsyncioCallTimers()
    events: list[Event] = []
    timers.bind(events.append)
    return timers, events


async def test_timer_fires_with_its_generation() -> None:
    """Fails if a fired timer submits the wrong timer name or a generation other than the one
    it was started with, so the core could not drop a stale fire."""
    timers, events = _bound()
    timers.start(TimerName.SILENCE_PROMPT, SHORT_SECONDS, 7)
    assert events == []  # not before its time
    await asyncio.sleep(SETTLE_SECONDS)
    assert events == [TimerFired(TimerName.SILENCE_PROMPT, 7)]


async def test_restart_replaces_and_old_never_fires() -> None:
    """Fails if restarting a running timer leaves the old one armed, so the call receives a
    fire for a generation it has already replaced."""
    timers, events = _bound()
    timers.start(TimerName.SILENCE_END, SHORT_SECONDS, 1)
    timers.start(TimerName.SILENCE_END, SHORT_SECONDS, 2)
    await asyncio.sleep(SETTLE_SECONDS)
    assert events == [TimerFired(TimerName.SILENCE_END, 2)]


async def test_cancel_and_cancel_all_prevent_fire() -> None:
    """Fails if `cancel` or `cancel_all` leaves a timer armed, so a timer fires after the
    core cancelled it (or after the call ended)."""
    timers, events = _bound()
    timers.start(TimerName.SILENCE_PROMPT, SHORT_SECONDS, 1)
    timers.start(TimerName.HOLD_REMINDER, SHORT_SECONDS, 1)
    timers.start(TimerName.RING_RETRY, SHORT_SECONDS, 1)
    timers.cancel(TimerName.SILENCE_PROMPT)
    timers.cancel_all()
    timers.cancel(TimerName.RING_RETRY)  # cancelling an idle timer is harmless
    await asyncio.sleep(SETTLE_SECONDS)
    assert events == []


async def test_different_timers_run_independently() -> None:
    """Fails if starting one timer replaces or cancels another timer, so a silence prompt
    would suppress the handoff timeout."""
    timers, events = _bound()
    timers.start(TimerName.SILENCE_PROMPT, SHORT_SECONDS, 1)
    timers.start(TimerName.HANDOFF_TIMEOUT, SHORT_SECONDS, 2)
    await asyncio.sleep(SETTLE_SECONDS)
    assert sorted(e.timer for e in events if isinstance(e, TimerFired)) == sorted(
        [TimerName.SILENCE_PROMPT, TimerName.HANDOFF_TIMEOUT]
    )


async def test_start_before_bind_raises_naming_bind() -> None:
    """Fails if a timer can start without a sink, so its fire would be lost silently instead
    of failing loudly at start."""
    timers = AsyncioCallTimers()
    with pytest.raises(RuntimeError, match=r"bind\(\)"):
        timers.start(TimerName.SILENCE_PROMPT, SHORT_SECONDS, 1)


async def test_negative_seconds_raises() -> None:
    """Fails if a negative duration is accepted, hiding a bad deadline computation."""
    timers, _ = _bound()
    with pytest.raises(ValueError, match="seconds"):
        timers.start(TimerName.SILENCE_PROMPT, -1.0, 1)


@pytest.mark.parametrize("seconds", [float("nan"), float("inf")], ids=["nan", "inf"])
async def test_non_finite_seconds_raises(seconds: float) -> None:
    """Fails if a NaN or infinite duration is accepted: `seconds < 0` is False for both, so the
    timer would be scheduled to fire never (inf) or at an undefined time (NaN), silently losing
    a call deadline from a bad computation."""
    timers, events = _bound()
    with pytest.raises(ValueError, match=r"seconds must be finite and >= 0"):
        timers.start(TimerName.SILENCE_PROMPT, seconds, 1)
    assert events == []
