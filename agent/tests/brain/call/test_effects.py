"""The owner-channel lane: bounded, retried rings and notices, and cancels that never overtake
their ring (runtime design §7.3).

Timings are the design's defaults scaled by 1/4, so a run takes well under a second:
gap 300 → 75 ms, call bound 800 → 200 ms, window 2,000 → 500 ms. Try times are read through
the `Clock` port the executor itself uses.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
import structlog

from receptionist.adapters.fakes.call_runtime import FakeMode, FakeOwnerChannel
from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.call.effects import EffectExecutor
from receptionist.core.call import events as ev
from receptionist.core.call.commands import (
    CancelOwnerRing,
    HandoffCard,
    NotifyOwner,
    RingOwner,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import NoticeKind

CALL = CallId("c1")
CARD = HandoffCard("Rahul Sharma", "+919990000101", "number_match", "catch up", ())
RING = RingOwner("r1", 1, CARD)
NOTICE = NotifyOwner(
    "n1",
    OwnerNotice("c1:call", NoticeKind.MISSED_CALL, "Rahul called.", None, (), None, ()),
)
TIMEOUTS = TimeoutConfig(
    ring_attempts=3,
    ring_attempt_window_ms=500,
    ring_attempt_gap_ms=75,
    owner_channel_call_ms=200,
    notify_attempts=3,
    notify_attempt_gap_ms=75,
)
GAP_SECONDS = 0.075  # both the ring and the notify gap
CALL_BOUND_SECONDS = 0.2
SLACK_SECONDS = 0.06  # scheduling jitter allowed on top of an expected try time
LANE_BOUND_SECONDS = 3  # a lane that never stops fails the test instead of hanging it
ERROR = ev.ChannelFailure(ev.ChannelFailureKind.ERROR)
TIMEOUT = ev.ChannelFailure(ev.ChannelFailureKind.TIMEOUT)


class _TimedChannel(FakeOwnerChannel):
    """Records when each ring, cancel and notify try starts, on the executor's clock."""

    def __init__(self, clock: SystemClock, mode: FakeMode = "ok", **kwargs: object) -> None:
        super().__init__(mode, **kwargs)  # type: ignore[arg-type]  # forwards fail_times / method_modes
        self._clock = clock
        self.ring_started_at: list[float] = []
        self.cancel_started_at: list[float] = []
        self.notify_started_at: list[float] = []

    async def ring(self, call_id: CallId, ring_id: str, attempt: int, card: HandoffCard) -> None:
        self.ring_started_at.append(self._clock.monotonic_seconds())
        await super().ring(call_id, ring_id, attempt, card)

    async def cancel(self, call_id: CallId, ring_id: str) -> None:
        self.cancel_started_at.append(self._clock.monotonic_seconds())
        await super().cancel(call_id, ring_id)

    async def notify(self, call_id: CallId, effect_id: str, notice: OwnerNotice) -> None:
        self.notify_started_at.append(self._clock.monotonic_seconds())
        await super().notify(call_id, effect_id, notice)


class _Harness:
    def __init__(self, mode: FakeMode = "ok", **kwargs: object) -> None:
        self.clock = SystemClock()
        self.channel = _TimedChannel(self.clock, mode, **kwargs)
        self.events: list[ev.Event] = []
        self.executor = EffectExecutor(self.channel, self.events.append, self.clock, TIMEOUTS)

    def try_offsets_seconds(self, started_at: list[float] | None = None) -> list[float]:
        """Each try's start relative to the first; ring tries unless `started_at` is given."""
        times = self.channel.ring_started_at if started_at is None else started_at
        first, *_ = times
        return [started - first for started in times]

    async def until_calls(self, count: int) -> None:
        for _ in range(400):
            if len(self.channel.calls) >= count:
                return
            await asyncio.sleep(0.002)
        raise AssertionError(f"fewer than {count} channel calls: {self.channel.calls}")

    async def until_idle(self) -> None:
        for _ in range(1000):
            if self.executor.idle():
                return
            await asyncio.sleep(0.002)
        raise AssertionError(f"lane never went idle; calls so far {self.channel.calls}")


@asynccontextmanager
async def _lane(harness: _Harness) -> AsyncIterator[None]:
    """The executor attached to a task group, stopped at the end, all bounded in time."""
    async with asyncio.timeout(LANE_BOUND_SECONDS), asyncio.TaskGroup() as group:
        harness.executor.attach(group)
        yield
        harness.executor.stop()


async def _run(harness: _Harness, *commands: RingOwner | CancelOwnerRing | NotifyOwner) -> None:
    async with _lane(harness):
        for command in commands:
            _dispatch(harness.executor, command)
        await harness.until_idle()


def _dispatch(executor: EffectExecutor, command: RingOwner | CancelOwnerRing | NotifyOwner) -> None:
    match command:
        case RingOwner():
            executor.ring(CALL, command)
        case CancelOwnerRing():
            executor.cancel(CALL, command)
        case NotifyOwner():
            executor.notify(CALL, command)


def _assert_near(actual_seconds: list[float], expected_seconds: list[float]) -> None:
    assert len(actual_seconds) == len(expected_seconds), actual_seconds
    for actual, expected in zip(actual_seconds, expected_seconds, strict=True):
        assert expected - 0.005 <= actual <= expected + SLACK_SECONDS, (actual_seconds, expected)


# --- Rings ------------------------------------------------------------------------------


async def test_ring_success_reports_rung() -> None:
    """Fails if a delivered ring isn't reported, is reported with the wrong ring id or
    attempt, or is tried again after it got through."""
    harness = _Harness()
    await _run(harness, RING)
    assert harness.events == [ev.OwnerRung("r1", 1)]
    assert harness.channel.calls == ["ring:r1:1"]


async def test_ring_failing_reports_after_three_tries() -> None:
    """Fails if a failing ring is tried more or fewer than `ring_attempts` times, skips the
    gap between tries, or ends without telling the state machine (anti-goal: a ring that
    fails without the state machine finding out)."""
    harness = _Harness("fail")
    await _run(harness, RING)
    assert harness.events == [ev.OwnerRingFailed("r1", 1, 3, ERROR)]
    assert harness.channel.calls == ["ring:r1:1"] * 3
    _assert_near(harness.try_offsets_seconds(), [0.0, GAP_SECONDS, 2 * GAP_SECONDS])


async def test_window_stops_new_tries() -> None:
    """Fails if a hung channel call isn't bounded by `owner_channel_call_ms`, if a try starts
    after `ring_attempt_window_ms`, or if the failure isn't reported as a timeout."""
    harness = _Harness("hang")
    await _run(harness, RING)
    assert harness.events == [ev.OwnerRingFailed("r1", 1, 2, TIMEOUT)]
    _assert_near(harness.try_offsets_seconds(), [0.0, CALL_BOUND_SECONDS + GAP_SECONDS])
    assert all(offset < 0.5 for offset in harness.try_offsets_seconds())


async def test_ring_reports_its_own_attempt_number() -> None:
    """Fails if the reported attempt is the executor's try count instead of the command's
    attempt, so the phase can't tell a retry's result from the first ring's."""
    harness = _Harness()
    await _run(harness, RingOwner("r1", 2, CARD))
    assert harness.events == [ev.OwnerRung("r1", 2)]
    assert harness.channel.calls == ["ring:r1:2"]


async def test_success_after_a_failed_try_reports_rung() -> None:
    """Fails if a ring that gets through on a later try is reported as failed, or tried
    again after it got through."""
    harness = _Harness(fail_times=1)
    await _run(harness, RING)
    assert harness.events == [ev.OwnerRung("r1", 1)]
    assert harness.channel.calls == ["ring:r1:1"] * 2


# --- Cancels ----------------------------------------------------------------------------


async def test_cancel_stops_remaining_tries() -> None:
    """Fails if a cancel between tries lets the remaining tries run (D6), reports the ring
    as failed, or never tells the state machine the ring is cancelled."""
    harness = _Harness(method_modes={"ring": "fail"})
    async with _lane(harness):
        harness.executor.ring(CALL, RING)
        await harness.until_calls(1)
        harness.executor.cancel(CALL, CancelOwnerRing("r1"))
        await harness.until_idle()
        await asyncio.sleep(3 * GAP_SECONDS)  # a surviving retry would start in this time
    assert harness.channel.calls == ["ring:r1:1", "cancel:r1"]
    assert harness.events == [ev.OwnerRingCancelled("r1")]


async def test_cancel_cancels_in_flight_try() -> None:
    """Fails if a cancel waits out a hung ring call instead of cancelling it, or lets the
    channel's cancel reach the owner before the ring call has stopped."""
    harness = _Harness(method_modes={"ring": "hang"})
    async with _lane(harness):
        harness.executor.ring(CALL, RING)
        await harness.until_calls(1)
        cancelled_at = harness.clock.monotonic_seconds()
        harness.executor.cancel(CALL, CancelOwnerRing("r1"))
        await harness.until_idle()
        elapsed_seconds = harness.clock.monotonic_seconds() - cancelled_at
    assert harness.channel.calls == ["ring:r1:1", "cancel:r1"]
    assert harness.events == [ev.OwnerRingCancelled("r1")]
    assert elapsed_seconds < CALL_BOUND_SECONDS / 2


async def test_cancel_of_queued_ring_skips_it() -> None:
    """Fails if a ring cancelled while still queued behind other work rings the owner
    anyway, or if its cancel isn't reported."""
    harness = _Harness(method_modes={"notify": "hang"})
    async with _lane(harness):
        harness.executor.notify(CALL, NOTICE)
        await harness.until_calls(1)
        harness.executor.ring(CALL, RING)
        harness.executor.cancel(CALL, CancelOwnerRing("r1"))
        await harness.until_idle()
    assert not any(call.startswith("ring:r1") for call in harness.channel.calls)
    assert harness.channel.calls[-1] == "cancel:r1"
    assert harness.events[-1] == ev.OwnerRingCancelled("r1")


async def test_cancel_after_rung_still_cancels_on_channel() -> None:
    """Fails if a cancel for a ring that already got through skips the channel's cancel,
    leaving the card ringing on the owner's phone."""
    harness = _Harness()
    async with _lane(harness):
        harness.executor.ring(CALL, RING)
        await harness.until_idle()
        harness.executor.cancel(CALL, CancelOwnerRing("r1"))
        await harness.until_idle()
    assert harness.channel.calls == ["ring:r1:1", "cancel:r1"]
    assert harness.events == [ev.OwnerRung("r1", 1), ev.OwnerRingCancelled("r1")]
    assert harness.channel.ringing_id is None


async def test_cancel_of_another_ring_leaves_current_ring_alone() -> None:
    """Fails if a cancel for one ring id stops the tries of a different ring."""
    harness = _Harness(fail_times=1)
    async with _lane(harness):
        harness.executor.ring(CALL, RING)
        await harness.until_calls(1)
        harness.executor.cancel(CALL, CancelOwnerRing("r0"))
        await harness.until_idle()
    # fail_times=1 fails the first ring and the first cancel; both are retried.
    assert harness.channel.calls == ["ring:r1:1", "ring:r1:1", "cancel:r0", "cancel:r0"]
    assert harness.events == [ev.OwnerRung("r1", 1), ev.OwnerRingCancelled("r0")]


async def test_failed_cancel_is_retried_until_the_card_is_removed() -> None:
    """Fails if a channel cancel that fails once is not tried again, leaving the card on the
    owner's phone where an accept would be ignored as stale (owner ruling R8), or if the
    retry skips the gap."""
    harness = _Harness(fail_times=2)  # the first two rings and the first two cancels fail
    async with _lane(harness):
        harness.executor.ring(CALL, RING)
        await harness.until_idle()
        harness.executor.cancel(CALL, CancelOwnerRing("r1"))
        await harness.until_idle()
    assert harness.channel.calls == [*["ring:r1:1"] * 3, *["cancel:r1"] * 3]
    assert harness.channel.ringing_id is None
    assert harness.events == [ev.OwnerRung("r1", 1), ev.OwnerRingCancelled("r1")]
    _assert_near(
        harness.try_offsets_seconds(harness.channel.cancel_started_at),
        [0.0, GAP_SECONDS, 2 * GAP_SECONDS],
    )


async def test_cancel_that_never_succeeds_is_an_error_and_still_reported() -> None:
    """Fails if a cancel whose every try fails goes unlogged or is logged below error (the
    card stays on the owner's phone), is tried more than `ring_attempts` times, stalls the
    lane, or leaves the state machine without `OwnerRingCancelled` (the tries are stopped
    either way)."""
    harness = _Harness(method_modes={"cancel": "fail"})
    with structlog.testing.capture_logs() as logs:
        await _run(harness, CancelOwnerRing("r1"), NOTICE)
    assert harness.channel.calls == [*["cancel:r1"] * 3, "notify:n1"]
    assert harness.events == [ev.OwnerRingCancelled("r1"), ev.OwnerNotified("n1")]
    [failure] = [r for r in logs if r["event"] == "owner_cancel_failed"]
    assert failure["ring_id"] == "r1"
    assert failure["attempts_made"] == 3
    assert failure["cause"] == "error"
    assert failure["log_level"] == "error"


async def test_hung_cancel_is_bounded_by_the_window() -> None:
    """Fails if a hung channel cancel isn't bounded per try or by the ring window, so the
    lane (and every ring behind it) stalls."""
    harness = _Harness(method_modes={"cancel": "hang"})
    with structlog.testing.capture_logs() as logs:
        await _run(harness, CancelOwnerRing("r1"))
    assert harness.channel.calls == ["cancel:r1"] * 2
    assert harness.events == [ev.OwnerRingCancelled("r1")]
    [failure] = [r for r in logs if r["event"] == "owner_cancel_failed"]
    assert failure["cause"] == "timeout"


# --- Notices ----------------------------------------------------------------------------


async def test_notify_retries_then_reports() -> None:
    """Fails if a notice that gets through on its third try is reported as failed, or one
    that never gets through is tried other than `notify_attempts` times or not reported."""
    flaky = _Harness(fail_times=2)
    await _run(flaky, NOTICE)
    assert flaky.events == [ev.OwnerNotified("n1")]
    assert flaky.channel.calls == ["notify:n1"] * 3

    down = _Harness("fail")
    await _run(down, NOTICE)
    assert down.events == [ev.OwnerNotifyFailed("n1", ERROR)]
    assert down.channel.calls == ["notify:n1"] * 3


async def test_notify_tries_are_spaced_by_the_gap() -> None:
    """Fails if notify tries run back to back, so a briefly unavailable channel fails all of
    them at once (owner ruling R9)."""
    harness = _Harness("fail")
    await _run(harness, NOTICE)
    _assert_near(
        harness.try_offsets_seconds(harness.channel.notify_started_at),
        [0.0, GAP_SECONDS, 2 * GAP_SECONDS],
    )


async def test_hung_notify_is_bounded_and_reported_as_timeout() -> None:
    """Fails if a hung notify isn't bounded per try, or its failure isn't a timeout."""
    harness = _Harness("hang")
    await _run(harness, NOTICE)
    assert harness.events == [ev.OwnerNotifyFailed("n1", TIMEOUT)]
    assert harness.channel.calls == ["notify:n1"] * 3


# --- The lane ---------------------------------------------------------------------------


async def test_lane_runs_commands_in_order() -> None:
    """Fails if the lane runs two owner-channel effects at once or out of order, so a later
    command can overtake an earlier one on the channel."""
    harness = _Harness()
    await _run(harness, NOTICE, RING, CancelOwnerRing("r0"))
    assert harness.channel.calls == ["notify:n1", "ring:r1:1", "cancel:r0"]
    assert harness.events == [
        ev.OwnerNotified("n1"),
        ev.OwnerRung("r1", 1),
        ev.OwnerRingCancelled("r0"),
    ]


async def test_idle_only_when_nothing_queued_or_in_flight() -> None:
    """Fails if `idle()` is true while a command is queued or a channel call is in flight,
    so text mode's run_until_idle returns before the ring's result (D11)."""
    harness = _Harness(method_modes={"ring": "hang"})
    async with _lane(harness):
        assert harness.executor.idle()
        harness.executor.ring(CALL, RING)
        assert not harness.executor.idle()
        await harness.until_calls(1)
        assert not harness.executor.idle()
        harness.executor.cancel(CALL, CancelOwnerRing("r1"))
        await harness.until_idle()


async def test_executor_bug_reports_failure_and_lane_continues() -> None:
    """Fails if a bug inside the executor kills the lane (later effects never run) or ends
    a ring without reporting it (anti-goal: a ring that fails without the state machine
    finding out)."""
    harness = _Harness()
    real_monotonic = harness.clock.monotonic_seconds
    calls = 0

    def broken_once() -> float:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("clock broke")
        return real_monotonic()

    harness.clock.monotonic_seconds = broken_once  # type: ignore[method-assign]  # inject an executor bug
    with structlog.testing.capture_logs() as logs:
        await _run(harness, RING, NOTICE)
    assert harness.events == [ev.OwnerRingFailed("r1", 1, 0, ERROR), ev.OwnerNotified("n1")]
    assert [r["command"] for r in logs if r["event"] == "command_failed"] == ["ring"]


async def test_stop_ends_the_lane_and_drops_later_commands() -> None:
    """Fails if `stop()` leaves the lane task running (the call's task group never exits)
    or a command after stop reaches the channel silently instead of being logged."""
    harness = _Harness(method_modes={"ring": "hang"})
    with structlog.testing.capture_logs() as logs:
        async with asyncio.timeout(1):
            async with asyncio.TaskGroup() as group:
                harness.executor.attach(group)
                harness.executor.ring(CALL, RING)
                await harness.until_calls(1)
                harness.executor.stop()
        harness.executor.notify(CALL, NOTICE)
        await asyncio.sleep(0.01)
    assert harness.channel.calls == ["ring:r1:1"]
    assert harness.events == []
    [dropped] = [r for r in logs if r["event"] == "effect_after_stop"]
    assert dropped["command"] == "notify"
    assert dropped["log_level"] == "error"


async def test_command_before_attach_raises() -> None:
    """Fails if a command given before `attach()` is silently queued with no lane to run
    it, so the ring is never delivered and never reported."""
    harness = _Harness()
    with pytest.raises(RuntimeError, match="attach"):
        harness.executor.ring(CALL, RING)


@pytest.mark.parametrize("method", ["ring", "cancel", "notify", "attach", "idle", "stop"])
def test_command_methods_are_synchronous(method: str) -> None:
    """Fails if a command method becomes a coroutine, so dispatch would await I/O on the
    call actor's loop (the actor rule)."""
    assert not inspect.iscoroutinefunction(getattr(EffectExecutor, method))
