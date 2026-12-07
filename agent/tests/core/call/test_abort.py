"""The abort path: an impossible event ends the call with an apology (design §7.8)."""

from __future__ import annotations

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import (
    CallEnded,
    CancelOwnerRing,
    CancelTimer,
    FixedSpeech,
    Persist,
    Speak,
    StartTimer,
    StopSpeaking,
)
from receptionist.core.call.events import TimerName
from receptionist.core.call.state import Phase
from receptionist.core.greeting import GENERIC_INTERNAL_ERROR_EN, internal_error_line
from receptionist.core.models import EndedBy, PurposeCategory, Resolution
from tests.core.call.driver import STRONG_NUMBER_MATCH, Call, only
from tests.core.factories import RAHUL_SHARMA, caller_file, claims


def _holding() -> Call:
    call = Call()
    call.answer(caller_file(RAHUL_SHARMA))
    call.turn("Hi, it's Rahul")
    call.finish_current()
    call.screen(0, claims(purpose=PurposeCategory.PERSONAL), STRONG_NUMBER_MATCH)
    assert call.phase is Phase.HOLDING
    return call


def test_abort_speaks_apology_and_cancels_ring() -> None:
    """Fails if an aborted call goes silent, leaves the owner's phone ringing, keeps a timer
    running, or isn't bounded by the abort deadline (design §7.8)."""
    call = _holding()
    hold_line = call.current_id()
    running = sorted(call.state.timers)
    commands = call.send(ev.CallAborted("illegal_transition"))

    apology = only(commands, Speak)
    deadline = only(commands, StartTimer)
    assert commands == (
        StopSpeaking(hold_line),
        *(CancelTimer(t) for t in running),
        CancelOwnerRing("c1:r1"),
        apology,
        deadline,
    )
    assert apology.content == FixedSpeech(internal_error_line("en"))
    assert (deadline.timer, deadline.seconds) == (TimerName.ABORT_DEADLINE, 5)
    assert call.phase is Phase.ABORTING
    assert call.state.had_internal_error


def test_abort_before_caller_file() -> None:
    """Fails if an abort before the caller file (no owner, no lines) raises or is silent."""
    call = Call()
    commands = call.send(ev.CallAborted("transition_crashed: KeyError"))
    assert only(commands, Speak).content == FixedSpeech(GENERIC_INTERNAL_ERROR_EN)
    assert call.phase is Phase.ABORTING


def test_abort_after_pickup_discloses_before_the_apology() -> None:
    """Fails if an abort after Hello but before the introduction speaks undisclosed."""
    call = Call()
    call.send(ev.CallerFileReady(caller_file()))
    call.finish_current("Hello?")
    commands = call.send(ev.CallAborted("transition_crashed"))
    apology = only(commands, Speak)
    assert only(commands, StartTimer).seconds > call.timeouts.abort_deadline_seconds
    assert apology.prefix == "This is Asha's AI assistant, answering for her."


@pytest.mark.parametrize("ending", ["apology_ends", "hang_up", "deadline"])
def test_aborting_ends_on_apology_hangup_or_deadline(ending: str) -> None:
    """Fails if an aborting call never ends (or ends with the wrong cause) once the apology
    has played, the caller hangs up, or the abort deadline fires."""
    call = _holding()
    call.send(ev.CallAborted("x"))
    match ending:
        case "apology_ends":
            commands = call.finish_current("Sorry, something went wrong on my side.")
        case "hang_up":
            commands = call.send(ev.CallerHungUp())
        case _:
            commands = call.fire(TimerName.ABORT_DEADLINE)
    ended = [c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, CallEnded)]
    assert [(e.resolution, e.ended_by) for e in ended] == [(Resolution.UNRESOLVED, EndedBy.ERROR)]
    assert call.phase is Phase.ENDED


def test_other_events_while_aborting_are_noops() -> None:
    """Fails if anything but the apology's end, a hang-up or the deadline acts on an
    aborting call (for example, a late owner answer reconnecting it)."""
    call = _holding()
    call.send(ev.CallAborted("x"))
    before = call.state
    for event in (
        ev.OwnerAnswered("c1:r1"),
        ev.CallerTurnFinal(5, "hello?", "en"),
        ev.ScreeningFailed(0, ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT)),
        ev.CallAborted("again"),
    ):
        assert call.send(event) == ()
    assert call.state == before
