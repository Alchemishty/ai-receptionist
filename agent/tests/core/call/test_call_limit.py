"""The call-duration limit (Plan 3d Task 3): two lifetime timers armed when an answered
call starts. The goodbye begins the fixed polite ending; the hard deadline finishes the call
through the normal end path. Neither is reset by speech, barge-in or phase changes."""

from __future__ import annotations

from dataclasses import replace

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import (
    CallEnded,
    CancelOwnerRing,
    CancelTimer,
    EnqueuePostCall,
    FixedSpeech,
    Persist,
    RingOwner,
    Speak,
    StartTimer,
    StopSpeaking,
)
from receptionist.core.call.events import TimerName
from receptionist.core.call.state import HoldEnd, Phase
from receptionist.core.config import TimeoutConfig
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.models import EndedBy, PurposeCategory, Resolution
from tests.core.call.driver import STRONG_NUMBER_MATCH, Call, of_type, only
from tests.core.factories import OWNER, RAHUL_SHARMA, caller_file, claims

LIMITED = replace(TimeoutConfig(), max_call_seconds=60.0, call_limit_goodbye_seconds=10.0)
LINES = fixed_lines("en", OWNER)
PERSONAL = claims(purpose=PurposeCategory.PERSONAL, purpose_confidence=0.9)
INVOICE = claims(
    purpose=PurposeCategory.BUSINESS_SERVICE, purpose_summary="the invoice", identity_refused=True
)
LIMIT_TIMERS = (TimerName.CALL_LIMIT_GOODBYE, TimerName.CALL_LIMIT_HARD)


def _ended(commands: tuple[object, ...]) -> CallEnded:
    ends = [c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, CallEnded)]
    assert len(ends) == 1, commands
    return ends[0]


def _goodbye_after_stop(call: Call, fired: tuple[object, ...]) -> Speak:
    """The limit stops the line playing; once that line reports its end (the executor's
    answer to StopSpeaking), the floor plays the queued goodbye."""
    stopped = only(fired, StopSpeaking)  # type: ignore[arg-type]  # commands
    assert of_type(fired, Speak) == []  # type: ignore[arg-type]  # commands
    after = call.send(ev.UtteranceEnded(stopped.utterance_id, ev.Interrupted("")))
    return only(after, Speak)


def _limited_call() -> Call:
    call = Call(timeouts=LIMITED)
    call.answer(caller_file())
    return call


def _holding_call() -> tuple[Call, RingOwner]:
    call = Call(timeouts=LIMITED)
    call.answer(caller_file(RAHUL_SHARMA))
    call.turn("Hi, it's Rahul, about dinner tonight")
    call.finish_current()
    commands = call.screen(0, PERSONAL, STRONG_NUMBER_MATCH)
    assert call.phase is Phase.HOLDING
    return call, only(commands, RingOwner)


# --- Configuration and arming ------------------------------------------------------------


def test_limit_is_off_by_default() -> None:
    """Fails if local consoles, scripted calls and text mode suddenly end calls on a timer
    nobody configured."""
    assert TimeoutConfig().max_call_seconds is None
    call = Call()
    commands = call.send(ev.CallerFileReady(caller_file()))
    assert [t for t in LIMIT_TIMERS if t in call.state.timers] == []
    assert [s.timer for s in of_type(commands, StartTimer) if s.timer in LIMIT_TIMERS] == []


def test_answering_arms_goodbye_and_hard_deadline_from_call_start() -> None:
    """Fails if the lifetime timers aren't started when the call is answered, or at the wrong
    offsets (goodbye at max minus the goodbye budget, hard at max)."""
    call = Call(timeouts=LIMITED)
    commands = call.send(ev.CallerFileReady(caller_file()))
    starts = {s.timer: s.seconds for s in of_type(commands, StartTimer)}
    assert starts[TimerName.CALL_LIMIT_GOODBYE] == 50.0
    assert starts[TimerName.CALL_LIMIT_HARD] == 60.0


def test_blocked_call_gets_no_timers_and_no_audio() -> None:
    """Fails if a blocked number's call (never answered, audio-free, spec A6) arms limit
    timers that would later speak a goodbye."""
    call = Call(timeouts=LIMITED)
    commands = call.send(ev.CallerFileReady(caller_file(is_blocked=True)))
    assert call.phase is Phase.ENDED
    assert of_type(commands, StartTimer) == [] and of_type(commands, Speak) == []
    assert call.send(ev.TimerFired(TimerName.CALL_LIMIT_GOODBYE, 1)) == ()


@pytest.mark.parametrize(
    ("max_seconds", "goodbye_seconds", "message"),
    [
        (0.0, 10.0, "max_call_seconds"),
        (float("inf"), 10.0, "max_call_seconds"),
        (60.0, 0.0, "call_limit_goodbye_seconds"),
        (60.0, 60.0, "call_limit_goodbye_seconds"),
        (60.0, 61.0, "call_limit_goodbye_seconds"),
    ],
)
def test_limit_configuration_is_validated(
    max_seconds: float, goodbye_seconds: float, message: str
) -> None:
    """Fails if a limit that can never fire, or a goodbye that starts at or before the call
    does (so the polite ending never plays), is accepted."""
    with pytest.raises(ValueError, match=message):
        TimeoutConfig(max_call_seconds=max_seconds, call_limit_goodbye_seconds=goodbye_seconds)


def test_speech_barge_in_and_phase_changes_never_reset_the_budget() -> None:
    """Fails if caller speech, a barge-in, turns or the move to holding restart or cancel
    the lifetime timers (a talkative caller could stay on forever)."""
    call, _ = _holding_call()
    before = {t: call.state.timers[t] for t in LIMIT_TIMERS}
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Interrupted("still"))
    call.turn("Is he there?")
    assert {t: call.state.timers[t] for t in LIMIT_TIMERS} == before


# --- The polite goodbye -----------------------------------------------------------------


def test_goodbye_in_screening_ends_unresolved_by_agent() -> None:
    """Fails if the limit goodbye isn't the fixed line, keeps screening, or the finished
    call is recorded as a hang-up, silence or error instead of agent / unresolved."""
    call = _limited_call()
    call.turn("Hello, I want to ask something")
    # Under screening-first no reply is playing: the goodbye Speak arrives directly.
    commands = call.fire(TimerName.CALL_LIMIT_GOODBYE)
    assert call.phase is Phase.ENDING
    goodbye = only(commands, Speak)
    assert goodbye.content == FixedSpeech(LINES.call_limit_goodbye)
    assert call.send(ev.CallerTurnFinal(5, "wait, one more thing", "en")) == ()
    finished = call.finish_current()
    ended = _ended(finished)
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.AGENT)
    assert finished.count(Persist(EnqueuePostCall())) == 1
    assert CancelTimer(TimerName.CALL_LIMIT_HARD) in finished


def test_goodbye_keeps_a_saved_message() -> None:
    """Fails if a call whose message was already saved is downgraded to unresolved by the
    time limit (the owner would lose the message's outcome)."""
    call = _limited_call()
    call.turn("I'm calling about the invoice")
    call.finish_current()
    call.screen(0, INVOICE)
    assert call.state.phase.message is not None
    _goodbye_after_stop(call, call.fire(TimerName.CALL_LIMIT_GOODBYE))
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.MESSAGE_SAVED, EndedBy.AGENT)


def test_goodbye_while_holding_cancels_the_live_ring_as_a_missed_call() -> None:
    """Fails if the owner's phone keeps ringing after the call is ending, or the unanswered
    ring isn't recorded as timed out (the owner must not miss it silently)."""
    call, ring = _holding_call()
    commands = call.fire(TimerName.CALL_LIMIT_GOODBYE)
    assert CancelOwnerRing(ring.ring_id) in commands
    assert CancelTimer(TimerName.HANDOFF_TIMEOUT) in commands
    assert call.state.phase.hold_end is HoldEnd.TIMED_OUT
    assert call.send(ev.OwnerAnswered(ring.ring_id)) == ()  # too late to connect
    _goodbye_after_stop(call, commands)
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.AGENT)


def test_goodbye_during_an_existing_closing_line_changes_nothing() -> None:
    """Fails if the limit talks over a closing line already playing (silence goodbye) or
    overwrites its cause; the hard deadline still bounds it."""
    call = _limited_call()
    call.turn("Hello")
    call.finish_current()
    call.fire(TimerName.SILENCE_END)
    assert call.phase is Phase.ENDING
    assert call.fire(TimerName.CALL_LIMIT_GOODBYE) == ()
    ended = _ended(call.fire(TimerName.CALL_LIMIT_HARD))
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.CALLER_SILENT)


def test_goodbye_with_no_voice_left_ends_at_once() -> None:
    """Fails if a call whose voice is gone waits for a goodbye nobody can hear."""
    call, _ = _holding_call()
    call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    assert call.state.phase.voice_gone
    ended = _ended(call.fire(TimerName.CALL_LIMIT_GOODBYE))
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.AGENT)
    assert call.phase is Phase.ENDED


def test_goodbye_is_spoken_in_the_callers_language() -> None:
    """Fails if a Hindi caller hears the time-limit goodbye in English."""
    call = Call(timeouts=LIMITED)
    call.answer(caller_file())
    call.turn("नमस्ते, मुझे कुछ पूछना है", language="hi")
    # Under screening-first no reply is playing: the goodbye Speak arrives directly.
    commands = call.fire(TimerName.CALL_LIMIT_GOODBYE)
    goodbye = only(commands, Speak)
    hindi = fixed_lines("hi", OWNER).call_limit_goodbye
    assert goodbye.content == FixedSpeech(hindi)
    assert hindi != LINES.call_limit_goodbye


# --- The hard deadline ------------------------------------------------------------------


def test_hung_goodbye_is_cut_at_the_hard_deadline_once() -> None:
    """Fails if a goodbye that never finishes keeps the call open past the limit, or the
    deadline writes a second call end or post-call job when the line's end arrives late."""
    call = _limited_call()
    call.fire(TimerName.CALL_LIMIT_GOODBYE)
    goodbye = call.current_id()
    commands = call.fire(TimerName.CALL_LIMIT_HARD)
    assert StopSpeaking(goodbye) in commands
    ended = _ended(commands)
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.AGENT)
    assert commands.count(Persist(EnqueuePostCall())) == 1
    assert call.phase is Phase.ENDED
    assert call.send(ev.UtteranceEnded(goodbye, ev.Interrupted("We've reached"))) == ()


def test_hard_deadline_while_connecting_keeps_connected() -> None:
    """Fails if the deadline turns a connected call into an unresolved one."""
    call, ring = _holding_call()
    call.send(ev.OwnerAnswered(ring.ring_id))
    assert call.phase is Phase.CONNECTING
    ended = _ended(call.fire(TimerName.CALL_LIMIT_HARD))
    assert (ended.resolution, ended.ended_by) == (Resolution.CONNECTED, EndedBy.AGENT)


def test_abort_keeps_its_error_outcome() -> None:
    """Fails if a limit timer fired after an abort overwrites the error with a normal limit
    exit (or speaks over the apology)."""
    call = _limited_call()
    hard_generation = call.state.timers[TimerName.CALL_LIMIT_HARD]
    call.send(ev.CallAborted("boom"))
    assert call.phase is Phase.ABORTING
    assert call.send(ev.TimerFired(TimerName.CALL_LIMIT_HARD, hard_generation)) == ()
    ended = _ended(call.fire(TimerName.ABORT_DEADLINE))
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.ERROR)


def test_stale_and_after_end_fires_are_no_ops() -> None:
    """Fails if a fire with an old generation, or any fire after the call ended, acts."""
    call = _limited_call()
    goodbye_generation = call.state.timers[TimerName.CALL_LIMIT_GOODBYE]
    assert call.send(ev.TimerFired(TimerName.CALL_LIMIT_GOODBYE, goodbye_generation + 99)) == ()
    assert call.phase is Phase.SCREENING
    call.send(ev.CallerHungUp())
    assert call.send(ev.TimerFired(TimerName.CALL_LIMIT_GOODBYE, goodbye_generation)) == ()


def test_goodbye_after_the_hold_ends_before_the_pending_decision() -> None:
    """Fails if the limit doesn't take over a call in after_hold (the owner didn't answer
    and the hold turn is being screened): the late screening result must not decide or
    speak, and the call ends once, unresolved, by the agent."""
    call, ring = _holding_call()
    call.finish_current()
    call.turn("Is he coming?")
    call.fire(TimerName.HANDOFF_TIMEOUT)
    assert call.phase is Phase.AFTER_HOLD
    commands = call.fire(TimerName.CALL_LIMIT_GOODBYE)
    assert call.phase is Phase.ENDING
    assert of_type(commands, CancelOwnerRing) == []  # the ring already ended with the hold
    speak = of_type(commands, Speak) or [_goodbye_after_stop(call, commands)]
    assert speak[0].content == FixedSpeech(LINES.call_limit_goodbye)
    late = call.screen(1, PERSONAL, STRONG_NUMBER_MATCH)
    assert of_type(late, Speak) == [] and call.phase is Phase.ENDING
    finished = call.finish_current()
    ended = _ended(finished)
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.AGENT)
    assert finished.count(Persist(EnqueuePostCall())) == 1
    assert ring.ring_id  # the hold existed


def test_goodbye_while_connecting_leaves_the_connecting_line() -> None:
    """Fails if the limit talks over "Connecting you now" or changes a connected result."""
    call, ring = _holding_call()
    call.send(ev.OwnerAnswered(ring.ring_id))
    assert call.phase is Phase.CONNECTING
    connecting = only(call.finish_current(), Speak)  # the stopped hold line ends first
    assert connecting.content == FixedSpeech(LINES.connecting)
    assert call.fire(TimerName.CALL_LIMIT_GOODBYE) == ()
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.CONNECTED, EndedBy.AGENT)
