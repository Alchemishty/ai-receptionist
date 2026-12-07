"""Repeated extraction failures must execute Message, preserving actual caller words."""

from receptionist.core.call import events as ev
from receptionist.core.call.commands import FixedSpeech, MessageSaved, Persist, Speak
from receptionist.core.directive import Goal
from receptionist.core.models import OwnerMode, Resolution
from receptionist.core.triage.types import Route
from tests.core.call.driver import Call, of_type, only
from tests.core.factories import OWNER, caller_file, claims


def _fail(call: Call, turn_index: int):
    return call.send(ev.ScreeningFailed(turn_index, ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT)))


def test_repeated_failures_save_raw_request_before_fixed_ack() -> None:
    """Without extraction, do not lose the reason, guess a name, or promise an unsaved message."""
    call = Call()
    call.answer(caller_file())
    call.turn("The invoice is overdue")
    call.finish_current()
    _fail(call, 0)
    call.finish_current()
    call.turn("Please ask them to reply today")
    commands = _fail(call, 1)
    saved = [
        c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, MessageSaved)
    ]
    assert len(saved) == 1
    assert saved[0].saved.brief.what == "The invoice is overdue\nPlease ask them to reply today"
    assert call.state.phase.outcome is Route.MESSAGE
    assert call.state.phase.resolution is Resolution.MESSAGE_SAVED
    speak = only(commands, Speak)
    assert isinstance(speak.content, FixedSpeech)
    assert speak.content.text == "I'll pass your message on. Thank you, goodbye."
    assert commands.index(
        next(c for c in commands if isinstance(c, Persist) and isinstance(c.item, MessageSaved))
    ) < commands.index(speak)
    assert call.state.phase.unscreened_turns == ()


def test_message_failure_preserves_existing_brief_and_adds_failed_turns() -> None:
    """An existing Message must not restart identity/purpose questions or discard additions."""
    from dataclasses import replace

    call = Call()
    call.answer(caller_file(owner=replace(OWNER, mode=OwnerMode.DND)))
    call.turn("Ravi Rao, the invoice is overdue")
    call.finish_current()
    call.screen(0, claims(name="Ravi", surname="Rao", purpose_summary="invoice overdue"))
    call.end_current(ev.Interrupted("message recorded", final_sentence_played=False))
    call.turn("The amount is five thousand")
    _fail(call, 1)
    call.finish_current()
    call.turn("Please include the revised invoice")
    commands = _fail(call, 2)
    message = call.state.phase.message
    assert message is not None
    assert (
        message.brief.what
        == "invoice overdue\nThe amount is five thousand\nPlease include the revised invoice"
    )
    assert call.state.phase.directive.goal is Goal.MESSAGE_SAVED
    assert call.state.phase.outcome is Route.MESSAGE
    assert isinstance(only(commands, Speak).content, FixedSpeech)
    assert len(of_type(commands, Speak)) == 1
