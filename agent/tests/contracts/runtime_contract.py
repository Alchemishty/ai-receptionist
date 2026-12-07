"""Behaviour every runtime adapter and its fake must share (timers, owner phone, speech, clock)."""

from collections.abc import Callable
from datetime import UTC
from typing import Protocol

import pytest

from receptionist.brain.ports import call_runtime as new_ports
from receptionist.brain.ports.call_runtime import Clock, SpeechOutput
from receptionist.core.call.commands import HandoffCard
from receptionist.core.call.events import Event as NewEvent
from receptionist.core.call.events import OwnerAnswered as NewOwnerAnswered
from receptionist.core.call.events import OwnerDeclined as NewOwnerDeclined
from receptionist.core.call.events import TimerFired as NewTimerFired
from receptionist.core.call.events import TimerName as NewTimerName
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import NoticeKind


async def contract_speech_speak_then_stop(make_speech: Callable[[], SpeechOutput]) -> None:
    """Fails if a speech output can't play a sentence and then be stopped twice safely."""
    speech = make_speech()
    await speech.speak("u1", "Hello.")
    await speech.stop()
    await speech.stop()


def contract_clock_utc_and_monotonic(make_clock: Callable[[], Clock]) -> None:
    """Fails if a clock gives naive times or monotonic time that goes backwards."""
    clock = make_clock()
    assert clock.now().tzinfo == UTC
    first = clock.monotonic_seconds()
    assert clock.monotonic_seconds() >= first


# --- Timers and the owner's phone (runtime design §7.3, §7.5, §9) ------------------------


class FireableTimers(new_ports.Timers, Protocol):
    """The new Timers port plus the test control every manual implementation offers."""

    def fire(self, timer: NewTimerName) -> bool: ...


class AnswerableChannel(new_ports.OwnerChannel, Protocol):
    """The new OwnerChannel port plus the owner's tap that fakes and the console offer."""

    def answer(self, accept: bool) -> bool: ...


NEW_CARD = HandoffCard("Rahul Sharma", "+919990000101", "number_match", "catch up", ())


def _collect(events: list[NewEvent]) -> new_ports.EventSink:
    return events.append


def contract_timer_fire_carries_generation(make_timers: Callable[[], FireableTimers]) -> None:
    """Fails if a fired timer loses its generation, so the core can't tell a stale fire."""
    events: list[NewEvent] = []
    timers = make_timers()
    timers.bind(_collect(events))
    timers.start(NewTimerName.SILENCE_PROMPT, 5, 7)
    assert timers.fire(NewTimerName.SILENCE_PROMPT)
    assert events == [NewTimerFired(NewTimerName.SILENCE_PROMPT, 7)]


def contract_restarted_timer_fires_once_with_latest_generation(
    make_timers: Callable[[], FireableTimers],
) -> None:
    """Fails if restarting a timer leaves two running, or fires the older generation."""
    events: list[NewEvent] = []
    timers = make_timers()
    timers.bind(_collect(events))
    timers.start(NewTimerName.SILENCE_END, 12, 1)
    timers.start(NewTimerName.SILENCE_END, 12, 2)
    assert timers.fire(NewTimerName.SILENCE_END)
    assert not timers.fire(NewTimerName.SILENCE_END)
    assert events == [NewTimerFired(NewTimerName.SILENCE_END, 2)]


def contract_cancelled_timers_never_fire(make_timers: Callable[[], FireableTimers]) -> None:
    """Fails if a cancelled timer, or one cleared by cancel_all, can still reach the call."""
    events: list[NewEvent] = []
    timers = make_timers()
    timers.bind(_collect(events))
    timers.start(NewTimerName.SILENCE_PROMPT, 5, 1)
    timers.cancel(NewTimerName.SILENCE_PROMPT)
    timers.start(NewTimerName.HANDOFF_TIMEOUT, 20, 1)
    timers.start(NewTimerName.RING_RETRY, 3, 1)
    timers.cancel_all()
    assert not timers.fire(NewTimerName.SILENCE_PROMPT)
    assert not timers.fire(NewTimerName.HANDOFF_TIMEOUT)
    assert not timers.fire(NewTimerName.RING_RETRY)
    assert events == []


def contract_unbound_timer_fire_fails_loudly(make_timers: Callable[[], FireableTimers]) -> None:
    """Fails if a timer fired before bind() is silently lost instead of raising."""
    timers = make_timers()
    timers.start(NewTimerName.SILENCE_PROMPT, 5, 1)
    with pytest.raises(RuntimeError, match="bind"):
        timers.fire(NewTimerName.SILENCE_PROMPT)


async def contract_owner_answer_carries_ring_id(
    make_channel: Callable[[], AnswerableChannel],
) -> None:
    """Fails if an owner answer can't be matched to the ring it answers (answers match on
    ring_id)."""
    events: list[NewEvent] = []
    channel = make_channel()
    channel.bind(_collect(events))
    await channel.ring(CallId("c1"), "r1", 1, NEW_CARD)
    assert channel.answer(True)
    await channel.ring(CallId("c1"), "r2", 1, NEW_CARD)
    assert channel.answer(False)
    assert events == [NewOwnerAnswered("r1"), NewOwnerDeclined("r2")]


async def contract_new_owner_answers_only_while_ringing(
    make_channel: Callable[[], AnswerableChannel],
) -> None:
    """Fails if an owner answer with no ringing card, or a second tap, reaches the call."""
    events: list[NewEvent] = []
    channel = make_channel()
    channel.bind(_collect(events))
    assert not channel.answer(True)
    await channel.ring(CallId("c1"), "r1", 1, NEW_CARD)
    assert channel.answer(True)
    assert not channel.answer(False)
    assert events == [NewOwnerAnswered("r1")]


async def contract_cancelled_ring_cannot_be_answered_new(
    make_channel: Callable[[], AnswerableChannel],
) -> None:
    """Fails if the owner can pick up a ring the call already cancelled."""
    events: list[NewEvent] = []
    channel = make_channel()
    channel.bind(_collect(events))
    await channel.ring(CallId("c1"), "r1", 1, NEW_CARD)
    await channel.cancel(CallId("c1"), "r1")
    assert not channel.answer(True)
    assert events == []


async def contract_cancel_of_other_ring_keeps_current(
    make_channel: Callable[[], AnswerableChannel],
) -> None:
    """Fails if cancelling an earlier ring takes down the card of the ring that replaced it."""
    events: list[NewEvent] = []
    channel = make_channel()
    channel.bind(_collect(events))
    await channel.ring(CallId("c1"), "r1", 1, NEW_CARD)
    await channel.ring(CallId("c1"), "r2", 1, NEW_CARD)
    await channel.cancel(CallId("c1"), "r1")
    assert channel.answer(True)
    assert events == [NewOwnerAnswered("r2")]


async def contract_retried_ring_stays_answerable(
    make_channel: Callable[[], AnswerableChannel],
) -> None:
    """Fails if a retry attempt of the same ring (upsert by ring_id) loses or duplicates the
    owner's answer."""
    events: list[NewEvent] = []
    channel = make_channel()
    channel.bind(_collect(events))
    await channel.ring(CallId("c1"), "r1", 1, NEW_CARD)
    await channel.ring(CallId("c1"), "r1", 2, NEW_CARD)
    assert channel.answer(True)
    assert not channel.answer(True)
    assert events == [NewOwnerAnswered("r1")]


async def contract_unbound_owner_answer_fails_loudly(
    make_channel: Callable[[], AnswerableChannel],
) -> None:
    """Fails if an owner answer on a channel that was never bound is silently dropped."""
    channel = make_channel()
    await channel.ring(CallId("c1"), "r1", 1, NEW_CARD)
    with pytest.raises(RuntimeError, match="bind"):
        channel.answer(True)


async def contract_notify_returns(make_channel: Callable[[], AnswerableChannel]) -> None:
    """Fails if an owner channel can't take a notice, or a notice turns into a ring."""
    events: list[NewEvent] = []
    channel = make_channel()
    channel.bind(_collect(events))
    await channel.notify(
        CallId("c1"),
        "e1",
        OwnerNotice("c1:call", NoticeKind.MESSAGE, "Hi.", None, (), None, ()),
    )
    assert not channel.answer(True)
    assert events == []


async def contract_notify_system(make_channel: Callable[[], AnswerableChannel]) -> None:
    """Fails if an owner channel can't take a system notice (no call, no effect id; spec
    §7.5 `system`), or a system notice turns into a ring."""
    events: list[NewEvent] = []
    channel = make_channel()
    channel.bind(_collect(events))
    await channel.notify_system(
        OwnerNotice(
            "directory_stale:1",
            NoticeKind.SYSTEM,
            "Stale.",
            None,
            (),
            None,
            (),
        )
    )
    assert not channel.answer(True)
    assert events == []
