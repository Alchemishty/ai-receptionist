"""Regressions from unknown-number Swiggy call 01a1ea4924ff768bbc4585950890d561."""

from dataclasses import replace

from receptionist.core.call import events as ev
from receptionist.core.call.commands import DecisionRecorded, Persist, RingOwner, Speak
from receptionist.core.directive import Goal
from receptionist.core.models import PurposeCategory, RuleAction, RuleScope
from receptionist.core.triage.types import Urgency
from tests.core.call.driver import Call, of_type, only
from tests.core.factories import caller_file, claims, rule


def test_landlord_rule_does_not_intercept_swiggy_delivery() -> None:
    """A landlord word rule must not turn a routine delivery into message-taking."""
    call = Call()
    landlord_rule = rule(RuleScope.WORD, RuleAction.TAKE_MESSAGE, "landlord", "w-landlord")
    call.answer(replace(caller_file(), word_rules=(landlord_rule,)))
    commands = call.turn("जी, Swiggy से call कर रहा था. Delivery आई है आपकी.", "hi")
    assert of_type(commands, Speak) == []  # screening first: no stale reply before a decision
    commands = call.screen(
        0,
        claims(
            purpose=PurposeCategory.DELIVERY,
            purpose_summary="Swiggy delivery arrived",
            urgency=Urgency.NOW,
        ),
    )
    decision = only(tuple(c.item for c in commands if isinstance(c, Persist)), DecisionRecorded)
    assert decision.directive.goal is Goal.GIVE_DELIVERY_INSTRUCTIONS
    assert decision.rules_fired == ()
    assert of_type(commands, RingOwner) == []


def test_landlord_word_rule_applies_when_the_caller_says_landlord() -> None:
    """A landlord word rule must decide the call once the caller says "landlord"."""
    call = Call()
    landlord_rule = rule(RuleScope.WORD, RuleAction.TAKE_MESSAGE, "landlord", "w-landlord")
    call.answer(replace(caller_file(), word_rules=(landlord_rule,)))
    call.turn("I'm the landlord, please discuss the rent")
    call.finish_current()
    commands = call.screen(
        0, claims(name="Ravi", surname="Hegde", relationship="Landlord", purpose_summary="rent")
    )
    assert of_type(commands, RingOwner) == []
    decision = only(tuple(c.item for c in commands if isinstance(c, Persist)), DecisionRecorded)
    assert decision.rules_fired == (landlord_rule.rule_id,)


def _interrupted_message_call(language: str = "en") -> tuple[Call, object]:
    call = Call()
    call.answer(caller_file())
    first = claims(purpose_summary="invoice", identity_refused=True)
    call.turn("About the invoice", language)
    call.finish_current()
    call.screen(0, first)
    call.end_current(
        ev.Interrupted("message recorded", final_sentence_played=False)
    )  # caller interrupts before goodbye
    assert not call.state.phase.wrap_up_line_made
    return call, first


def test_question_interrupting_message_closing_gets_a_responder_answer() -> None:
    """Fails if any MESSAGE_FOLLOWUP after a heard message line becomes the fixed "Okay, got
    it." even when nothing was re-saved: a question ("When will he call back?") would get a
    non-answer and the Responder would never run for that goal."""
    from receptionist.core.call.commands import DirectiveSpeech

    call, first = _interrupted_message_call()
    call.turn("When will he call me back?")
    commands = call.screen(1, first)  # unchanged brief: no re-save
    decision = only(tuple(c.item for c in commands if isinstance(c, Persist)), DecisionRecorded)
    assert decision.directive.goal is Goal.MESSAGE_FOLLOWUP
    content = only(commands, Speak).content
    assert isinstance(content, DirectiveSpeech)
    assert content.directive.goal is Goal.MESSAGE_FOLLOWUP
