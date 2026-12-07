"""The Aarav call through the phase: the recipient question, then a callback request that
closes the call once heard, without asking for a refused message."""

from dataclasses import replace

from receptionist.core.call.commands import CallEnded, DirectiveSpeech, FixedSpeech, Persist, Speak
from receptionist.core.call.state import Phase
from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import EndedBy, PurposeCategory, Resolution
from tests.core.call.driver import Call, only
from tests.core.factories import caller_file, claims


def _kid(**intent: object) -> CanonicalClaim:
    claim = claims(
        purpose=PurposeCategory.PERSONAL,
        purpose_summary="Wants Aarav to come and play",
        identity_refused=True,
    )
    return replace(claim, intent=replace(claim.intent, **intent))  # type: ignore[arg-type]  # Intent fields as kwargs


def _goal(commands: tuple[object, ...]) -> Goal:
    speak = only(commands, Speak)
    assert isinstance(speak.content, DirectiveSpeech)
    return speak.content.directive.goal


def test_recipient_question_then_wrong_recipient_close() -> None:
    """Fails if the call saves a message for the owner before asking who the caller wants, or
    after the caller still wants someone the owner doesn't know; or stays open after saying
    this isn't that person's phone."""
    call = Call()
    call.answer(caller_file())
    call.turn("Aarav ko phone do")
    call.finish_current()
    asked = call.screen(0, _kid(requested_person="Aarav"))
    assert _goal(asked) is Goal.CLARIFY_RECIPIENT
    assert call.state.phase.message is None
    call.finish_current()

    call.turn("Aarav se. Usko bolo mujhe call back kare")
    reply = call.screen(1, _kid(requested_person="Aarav", wants_callback=True))
    assert _goal(reply) is Goal.DECLINE_POLITELY
    assert call.state.phase.message is None
    ended = call.finish_current()
    assert call.phase is Phase.ENDED
    calls_ended = [
        c.item for c in ended if isinstance(c, Persist) and isinstance(c.item, CallEnded)
    ]
    assert [(e.resolution, e.ended_by) for e in calls_ended] == [
        (Resolution.DECLINED, EndedBy.AGENT)
    ]


def test_callback_offer_waits_for_the_caller() -> None:
    """Fails if offering a call back for a family member ends the call once heard, so the
    record says a message was saved for an offer the caller never answered (live eval)."""
    call = Call()
    call.answer(caller_file())
    call.turn("Aarav ko phone do")
    call.finish_current()
    opener = call.screen(0, _kid(requested_person="Aarav", requested_person_known=True))
    assert _goal(opener) is Goal.CLARIFY_RECIPIENT  # the same opener for every name
    call.finish_current()
    call.turn("Aarav se, uska dost hoon")
    offer = call.screen(1, _kid(requested_person="Aarav", requested_person_known=True))
    assert _goal(offer) is Goal.CALLBACK_REQUEST
    call.finish_current()
    assert call.phase is Phase.SCREENING


def test_goodbye_closes_with_the_fixed_thanks_and_hangs_up() -> None:
    """Fails if a caller's goodbye gets a Responder line (which asked "your full name?" in a
    live eval run) instead of the fixed thanks, or the call stays open after it."""
    call = Call()
    call.answer(caller_file())
    call.turn("Aarav ko phone do")
    call.finish_current()
    opener = call.screen(0, _kid(requested_person="Aarav", requested_person_known=True))
    assert _goal(opener) is Goal.CLARIFY_RECIPIENT  # the same opener for every name
    call.finish_current()
    call.turn("Aarav se, uska dost hoon")
    call.screen(1, _kid(requested_person="Aarav", requested_person_known=True))
    call.finish_current()
    call.turn("Bol do usko call back kare. Bye!")
    closing = only(
        call.screen(
            2,
            _kid(
                requested_person="Aarav",
                requested_person_known=True,
                wants_callback=True,
                caller_said_goodbye=True,
            ),
        ),
        Speak,
    )
    assert isinstance(closing.content, FixedSpeech)
    call.finish_current()
    assert call.phase is Phase.ENDED


def _planning(**intent: object) -> CanonicalClaim:
    claim = claims(
        name="Sneha Rao",
        purpose=PurposeCategory.BUSINESS_SERVICE,
        purpose_summary="Next week's team planning",
    )
    return replace(claim, intent=replace(claim.intent, asked_to_be_connected=True, **intent))  # type: ignore[arg-type]  # Intent fields as kwargs


def test_connect_request_stays_open_until_handled_then_closes() -> None:
    """Fails if a complete message from a caller who asked to be put through ends the call
    once its line is heard (she was never told she can't be connected), or if, after the
    offer is answered, the call doesn't close on its own."""
    call = Call()
    call.answer(caller_file())
    call.turn("Sneha here, about next week's planning. Can you put me through?")
    call.finish_current()
    offer = call.screen(0, _planning())
    assert _goal(offer) is Goal.CALLBACK_REQUEST
    assert call.state.phase.message is not None  # saved durably at once
    call.finish_current()
    assert call.phase is Phase.SCREENING  # the request is still outstanding

    call.turn("Okay. Tell her to move it to Tuesday 11.")
    closing = call.screen(1, _planning())
    assert _goal(closing) is Goal.MESSAGE_FOLLOWUP
    call.finish_current()
    assert call.phase is Phase.ENDED


def test_declined_every_option_ends_with_the_fixed_line() -> None:
    """Fails if a caller who refused the message and the offered call back gets a Responder
    line (which re-offered a message, promised contact or asked for a name in live evals),
    or the call stays open after it."""
    call = Call()
    call.answer(caller_file())
    call.turn("Sneha here, about planning. Put me through?")
    call.finish_current()
    call.screen(0, _planning())  # the offer
    call.finish_current()
    call.turn("No message. I need to talk to her now.")
    commands = call.screen(1, _planning(declined_message=True))
    closing = only(commands, Speak)  # exactly one line: no Responder speech requested
    assert isinstance(closing.content, FixedSpeech)
    assert closing.content.text == fixed_lines("en", caller_file().owner).for_goal(
        Goal.OPTIONS_DECLINED, is_final_line=True
    )
    call.finish_current()
    assert call.phase is Phase.ENDED
