"""The 2026-11-18 "how is your day" call through the state machine: the message offer is a
counted ask, and the reply to a heard offer with no purpose ends the call (owner,
2026-11-19)."""

from receptionist.core.call import events as ev
from receptionist.core.call.asks import ask_counts
from receptionist.core.call.commands import FixedSpeech, Speak
from receptionist.core.call.state import Phase
from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.policy_input import EndCallAction
from receptionist.core.triage.types import NoticeKind
from tests.core.call.driver import Call
from tests.core.call.test_phase import NO_PURPOSE, _decisions, _screening_call
from tests.core.call.test_triage_phase import _ended


def _offered() -> Call:
    """Purpose asked twice and never given; the message offer is now playing."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()
    call.screen(0, NO_PURPOSE)
    call.finish_current()  # first purpose question heard
    call.turn("आज का दिन कैसा है?")
    call.finish_current()
    call.screen(1, NO_PURPOSE)
    call.finish_current()  # second purpose question heard
    call.turn("यही कि आज का दिन कैसा है?")
    call.finish_current()
    offer = call.screen(2, NO_PURPOSE)
    assert _decisions(offer)[0].directive.goal is Goal.TAKE_MESSAGE
    return call


def test_reply_to_a_heard_offer_without_purpose_ends_the_call() -> None:
    """Fails if the message offer isn't recorded as a heard ask, so the caller's reply without
    a purpose gets another offer instead of the call ending (the real call offered eight
    times and stayed open until the caller said bye)."""
    call = _offered()
    call.finish_current()  # the offer is heard
    assert ask_counts(call.state.phase.asks).message_offers_heard == 1
    call.turn("हां, आज का दिन कैसा है?")
    call.finish_current()
    commands = call.screen(3, NO_PURPOSE)
    decided = _decisions(commands)[0]
    assert decided.directive.goal is Goal.NO_MESSAGE_CLOSE
    assert EndCallAction(Resolution.RESOLVED) in decided.actions
    assert call.phase is Phase.ENDING
    assert call.state.phase.message is None


def test_offer_cut_off_before_its_question_is_offered_again() -> None:
    """Fails if an offer the caller talked over before its question counts as heard, ending
    the call before they could answer it."""
    call = _offered()
    call.end_current(ev.Interrupted("Aditya is", final_sentence_played=False))
    call.turn("Hello?")
    call.finish_current()
    decided = _decisions(call.screen(3, NO_PURPOSE))[0]
    assert decided.directive.goal is Goal.TAKE_MESSAGE


def test_no_message_close_is_the_fixed_thank_you_never_a_responder_line() -> None:
    """Fails if the closing line is left to the Responder, which asked "आपका क्या काम है?"
    as the call's last line in the 2026-11-19 eval run, instead of the fixed "thank you
    for calling, goodbye" (owner, 2026-11-19)."""
    call = _offered()
    call.finish_current()
    call.turn("हां, आज का दिन कैसा है?")
    call.finish_current()
    commands = (*call.screen(3, NO_PURPOSE), *call.finish_current())
    spoken = [c for c in commands if isinstance(c, Speak)]
    assert spoken, "the closing line was not spoken"
    file = call.state.phase.caller_file
    assert file is not None
    expected = fixed_lines(call.state.phase.language, file.owner).for_goal(
        Goal.NO_MESSAGE_CLOSE, is_final_line=True
    )
    assert spoken[-1].content == FixedSpeech(expected)


def test_no_message_call_ends_resolved_with_a_summary_notice() -> None:
    """Fails if the call handled without a message isn't recorded `resolved` and ended by the
    agent, or the owner gets no notice of what was learned (the owner ruled: no message, but
    a post-call summary; scoring.md: handled calls produce notices), or a message is saved."""
    call = _offered()
    call.finish_current()
    call.turn("हां, आज का दिन कैसा है?")
    call.finish_current()
    call.screen(3, NO_PURPOSE)
    ended = _ended(call.finish_current())  # the fixed closing line finishes
    assert (ended.resolution, ended.ended_by) == (Resolution.RESOLVED, EndedBy.AGENT)
    [notice] = ended.notices.notices
    assert notice.kind is NoticeKind.SYSTEM
    assert "nothing to pass on" in notice.text
    assert call.state.phase.message is None
