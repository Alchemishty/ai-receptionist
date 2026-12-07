"""Screening authorises replies; a bounded fixed acknowledgement covers slow screening."""

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import (
    CancelTimer,
    FixedSpeech,
    RunScreener,
    Speak,
    StartTimer,
)
from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import fixed_lines, message_saved_line
from receptionist.core.models import PurposeCategory
from tests.core.call.driver import STRONG_NUMBER_MATCH, Call, of_type, only
from tests.core.factories import OWNER, RAHUL_SHARMA, caller_file, claims

LINES = fixed_lines("en", OWNER)


def _call() -> Call:
    call = Call()
    call.answer(caller_file(RAHUL_SHARMA))
    return call


def test_turn_starts_screening_and_delay_without_responder() -> None:
    """Fails if a caller turn starts any speech/model directive before its screening decision."""
    call = _call()
    commands = call.turn("Please leave a message about the tax deadline.")
    assert of_type(commands, RunScreener) == [RunScreener(0)]
    assert of_type(commands, Speak) == []
    delay = [t for t in of_type(commands, StartTimer) if t.timer is ev.TimerName.SCREENING_WAIT]
    assert len(delay) == 1 and delay[0].seconds == 0.4
    assert call.state.phase.asks == ()


def test_fast_screening_cancels_ack_and_starts_informed_reply() -> None:
    """Fails if a fast decision still adds an acknowledgement or leaves a stale timer able to
    speak."""
    call = _call()
    call.turn("Rahul Sharma here, it's about dinner.")
    generation = call.state.timers[ev.TimerName.SCREENING_WAIT]
    commands = call.screen(0, claims(name="Rahul", surname="Sharma"), STRONG_NUMBER_MATCH)
    assert CancelTimer(ev.TimerName.SCREENING_WAIT) in commands
    assert only(commands, Speak).content == FixedSpeech(LINES.for_goal(Goal.HOLD_FOR_OWNER))
    stale = call.send(ev.TimerFired(ev.TimerName.SCREENING_WAIT, generation))
    assert of_type(stale, Speak) == []


def test_slow_screening_plays_one_fixed_ack_then_informed_reply() -> None:
    """Fails if slow screening invokes a model for its acknowledgement or repeats it on
    duplicate fires."""
    call = _call()
    call.turn("Rahul Sharma here, it's about dinner.")
    generation = call.state.timers[ev.TimerName.SCREENING_WAIT]
    commands = call.fire(ev.TimerName.SCREENING_WAIT)
    filler = LINES.filler_for(call.state.phase.latest_turn_index)
    assert only(commands, Speak).content == FixedSpeech(filler)
    assert call.state.floor.current is not None
    assert call.state.floor.current.goal is Goal.ACKNOWLEDGE
    assert call.state.phase.asks == ()
    assert of_type(call.send(ev.TimerFired(ev.TimerName.SCREENING_WAIT, generation)), Speak) == []
    call.finish_current()
    commands = call.screen(0, claims(name="Rahul", surname="Sharma"), STRONG_NUMBER_MATCH)
    assert only(commands, Speak).content == FixedSpeech(LINES.for_goal(Goal.HOLD_FOR_OWNER))


@pytest.mark.parametrize("slow", [False, True])
def test_genuinely_missing_purpose_is_asked_after_screening(slow: bool) -> None:
    """Fails if screening-first suppresses a necessary question, or counts a fixed ack as an ask."""
    call = _call()
    call.turn("Hello there")
    if slow:
        call.fire(ev.TimerName.SCREENING_WAIT)
        call.finish_current()
    commands = call.screen(
        0, claims(purpose=PurposeCategory.UNKNOWN, has_concrete_reason=False), STRONG_NUMBER_MATCH
    )
    assert only(commands, Speak).content == FixedSpeech(LINES.for_goal(Goal.LEARN_PURPOSE))
    assert call.state.phase.directive.goal is Goal.LEARN_PURPOSE
    assert len(call.state.phase.asks) == 1


def test_decision_during_ack_queues_only_informed_reply() -> None:
    """Fails if a decision arriving during fixed playback is lost or launches a second pending
    reply."""
    call = _call()
    call.turn("Hello there")
    call.fire(ev.TimerName.SCREENING_WAIT)
    commands = call.screen(
        0, claims(purpose=PurposeCategory.UNKNOWN, has_concrete_reason=False), STRONG_NUMBER_MATCH
    )
    assert of_type(commands, Speak) == []
    assert call.state.floor.queued is not None
    assert call.state.floor.queued.intent.goal is Goal.LEARN_PURPOSE
    assert only(call.finish_current(), Speak).content == FixedSpeech(
        LINES.for_goal(Goal.LEARN_PURPOSE)
    )


def test_new_speech_cancels_ack_until_a_new_final_turn() -> None:
    """Fails if an old delay interrupts resumed caller speech or fires after a newer turn."""
    call = _call()
    call.turn("First part")
    generation = call.state.timers[ev.TimerName.SCREENING_WAIT]
    commands = call.send(ev.CallerSpeechStarted())
    assert CancelTimer(ev.TimerName.SCREENING_WAIT) in commands
    call.send(ev.CallerSpeechEnded())
    assert of_type(call.send(ev.TimerFired(ev.TimerName.SCREENING_WAIT, generation)), Speak) == []
    call.turn("Second part")
    new_generation = call.state.timers[ev.TimerName.SCREENING_WAIT]
    call.screen(0, claims())  # stale screening cannot cancel the newest wait
    assert call.state.timers[ev.TimerName.SCREENING_WAIT] == new_generation
    filler = LINES.filler_for(call.state.phase.latest_turn_index)
    assert only(call.fire(ev.TimerName.SCREENING_WAIT), Speak).content == FixedSpeech(filler)


def test_hangup_cancels_pending_ack() -> None:
    """Fails if delayed acknowledgement survives call teardown and can speak after hangup."""
    call = _call()
    call.turn("Hello there")
    generation = call.state.timers[ev.TimerName.SCREENING_WAIT]
    commands = call.send(ev.CallerHungUp())
    assert CancelTimer(ev.TimerName.SCREENING_WAIT) in commands
    assert of_type(call.send(ev.TimerFired(ev.TimerName.SCREENING_WAIT, generation)), Speak) == []


def test_first_screening_failure_speaks_fixed_recovery_without_model() -> None:
    """Fails if failed screening leaves a silent caller or invokes a Responder with
    unclassified input."""
    call = _call()
    call.turn("Hello there")
    commands = call.send(ev.ScreeningFailed(0, ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT)))
    assert CancelTimer(ev.TimerName.SCREENING_WAIT) in commands
    assert only(commands, Speak).content == FixedSpeech(LINES.screening_retry)


def test_second_screening_failure_uses_fixed_message_fallback() -> None:
    """Fails if repeated screening errors don't select Message (keeping the caller's actual
    words) with the fixed acknowledgement, or call an uninformed model (owner ruling,
    2026-11-17: repeated screening failures execute Message)."""
    call = _call()
    for index in range(2):
        call.turn("Hello there")
        commands = call.send(
            ev.ScreeningFailed(index, ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT))
        )
        assert isinstance(only(commands, Speak).content, FixedSpeech)
        if index == 0:
            call.finish_current()
    assert only(commands, Speak).content == FixedSpeech(message_saved_line("en"))
    assert call.state.phase.directive.goal is Goal.MESSAGE_SAVED
    message = call.state.phase.message
    assert message is not None and "Hello there" in message.brief.what


def test_new_turn_drops_a_queued_ask_with_its_ledger_entry() -> None:
    """Fails if a new caller turn removes a queued question's ask entry but leaves the line
    queued: it then plays uncounted and the ask limits can be exceeded (property test
    limits_count_made_asks found 3 purpose asks with a limit of 2)."""
    call = _call()
    call.turn("Hello there")
    call.fire(ev.TimerName.SCREENING_WAIT)
    call.screen(
        0, claims(purpose=PurposeCategory.UNKNOWN, has_concrete_reason=False), STRONG_NUMBER_MATCH
    )
    assert call.state.floor.queued is not None
    call.turn("It's Rahul")
    assert call.state.floor.queued is None
    assert call.state.phase.asks == ()
    assert of_type(call.finish_current(), Speak) == []


def test_consecutive_slow_screenings_rotate_the_filler() -> None:
    """Fails if every slow screening plays the same filler, so a caller hears one phrase
    ("One moment.") on every turn of the call."""
    call = _call()
    call.turn("Rahul here.")
    first = only(call.fire(ev.TimerName.SCREENING_WAIT), Speak).content
    call.finish_current()
    call.turn("It's about dinner.")
    second = only(call.fire(ev.TimerName.SCREENING_WAIT), Speak).content
    assert isinstance(first, FixedSpeech) and isinstance(second, FixedSpeech)
    assert first.text in LINES.fillers and second.text in LINES.fillers
    assert first != second
