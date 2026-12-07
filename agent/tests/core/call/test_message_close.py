"""The message closing line, rather than caller silence, ends a completed message call."""

from receptionist.core.call import events as ev
from receptionist.core.call.commands import CallEnded, Persist
from receptionist.core.call.state import Phase
from receptionist.core.models import EndedBy, Resolution
from tests.core.call.test_triage_phase import _message_call


def test_saved_message_closes_when_thanks_finishes() -> None:
    """Fails if a completed message waits for another caller turn or a silence timer."""
    call, _ = _message_call()
    commands = call.finish_current()
    assert call.phase is Phase.ENDED
    ended = [c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, CallEnded)]
    assert len(ended) == 1
    assert (ended[0].resolution, ended[0].ended_by) == (Resolution.MESSAGE_SAVED, EndedBy.AGENT)
    assert call.state.timers == {}


def test_interrupted_message_closing_does_not_drop_new_caller_turn() -> None:
    """Fails if cutting off the thanks ends the call before an added request is screened."""
    call, _ = _message_call()
    call.end_current(ev.Interrupted("I'll pass your message on.", final_sentence_played=False))
    call.turn("Actually, this is urgent")
    assert call.phase is Phase.SCREENING
    assert call.state.phase.running_screenings == frozenset({1})


def test_pending_caller_turn_is_screened_before_message_close() -> None:
    """Fails if a finished thanks drops a caller turn already committed for screening."""
    call, _ = _message_call()
    # A committed turn can arrive before the audio-end event from an uninterruptible line.
    call.send(ev.CallerTurnFinal(1, "Actually, I need her now", "en"))
    commands = call.finish_current()
    assert call.phase is Phase.SCREENING
    assert call.state.phase.running_screenings == frozenset({1})
    assert not any(isinstance(c, Persist) and isinstance(c.item, CallEnded) for c in commands)


def test_message_closing_tts_failure_waits_for_retry() -> None:
    """Fails if a failed thanks hangs up instead of letting the floor speak its fallback."""
    call, _ = _message_call()
    call.end_current(
        ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), "", final_sentence_played=False)
    )
    assert call.phase is Phase.SCREENING
    commands = call.finish_current()
    assert call.phase is Phase.ENDED
    assert any(isinstance(c, Persist) and isinstance(c.item, CallEnded) for c in commands)


def test_queued_message_close_is_superseded_by_emergency_ring() -> None:
    """Fails if queued message thanks can survive a newer Ring decision and cancel the ring."""
    from receptionist.core.call.commands import RingOwner
    from tests.core.call.driver import Call, of_type
    from tests.core.call.test_triage_phase import EMERGENCY, INVOICE
    from tests.core.factories import caller_file

    call = Call()
    call.answer(caller_file())
    call.turn("I'm calling about the invoice")
    call.finish_current()
    call.send(ev.CallerSpeechStarted())
    call.screen(0, INVOICE)  # message closing is queued while the caller speaks
    assert call.state.floor.queued is not None
    assert call.state.phase.closing is not None
    assert call.state.phase.closing.interruptible_message
    call.turn("Actually, my father just collapsed")
    commands = call.screen(1, EMERGENCY)
    assert of_type(commands, RingOwner)
    assert call.phase is Phase.HOLDING
    assert call.state.phase.closing is None
    call.finish_current()  # any already-playing message line cannot end the authorised ring
    assert call.phase is Phase.HOLDING
