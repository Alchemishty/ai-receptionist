"""A fixed question may word a screened purpose decision, never choose the decision."""

from dataclasses import replace

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import FixedSpeech, Speak
from receptionist.core.directive import Goal
from receptionist.core.models import PurposeCategory
from tests.core.call.driver import Call, of_type, only
from tests.core.factories import caller_file, claims


def missing_purpose():
    return claims(
        name="Ravi",
        surname="Patel",
        purpose=PurposeCategory.UNKNOWN,
        purpose_summary="",
        has_concrete_reason=False,
    )


@pytest.mark.parametrize(
    "language,text,expected",
    [
        ("en", "Hi, this is Ravi Patel.", "May I ask what it's about?"),
        ("hi", "नमस्ते, मैं रवि पटेल हूँ।", "किस बारे में बात करनी है?"),
        ("hi", "Namaste, main Ravi Patel bol raha hoon.", "किस बारे में बात करनी है?"),
    ],
    ids=["english", "hindi", "hinglish"],
)
def test_needed_purpose_question_is_fixed_only_after_screening(language, text, expected):
    """Fails if an unscreened turn asks a question or an approved purpose ask needs an LLM."""
    call = Call()
    call.answer(caller_file())
    pending = call.turn(text, language)
    assert of_type(pending, Speak) == []
    assert call.state.phase.asks == ()
    approved = call.screen(0, missing_purpose())
    assert only(approved, Speak).content == FixedSpeech(expected)
    [ask] = call.state.phase.asks
    assert ask.goal is Goal.LEARN_PURPOSE
    call.finish_current(expected)
    assert call.state.phase.asks[0].delivered


@pytest.mark.parametrize(
    "case", ["given", "refused", "goodbye", "other_recipient", "emergency", "delivery"]
)
def test_shortcut_does_not_create_an_unneeded_purpose_question(case):
    """Fails if fixed wording overrides a reason, refusal, closing, recipient or urgent decision."""
    claim = missing_purpose()
    if case == "given":
        claim = claims(name="Ravi", surname="Patel", purpose_summary="The invoice is overdue.")
    elif case == "refused":
        claim = replace(claim, intent=replace(claim.intent, reason_refused=True))
    elif case == "goodbye":
        claim = replace(claim, intent=replace(claim.intent, caller_said_goodbye=True))
    elif case == "other_recipient":
        claim = replace(claim, intent=replace(claim.intent, requested_person="Aarav"))
    elif case == "emergency":
        claim = claims(purpose=PurposeCategory.EMERGENCY, purpose_summary="Her father collapsed.")
    else:
        claim = claims(purpose=PurposeCategory.DELIVERY, purpose_summary="Parcel at the gate.")
    call = Call()
    call.answer(caller_file())
    call.turn("Caller gives a reason, refuses, closes, or asks for someone else.")
    call.screen(0, claim)
    assert call.state.phase.directive.goal is not Goal.LEARN_PURPOSE
    assert all(ask.goal is not Goal.LEARN_PURPOSE for ask in call.state.phase.asks)


def test_purpose_given_while_fixed_question_is_queued_discards_that_question():
    """Fails if a queued fixed question survives an answer and creates an unnecessary turn."""
    call = Call()
    call.answer(caller_file())
    call.turn("Ravi Patel here.")
    call.fire(ev.TimerName.SCREENING_WAIT)  # filler holds the floor
    call.screen(0, missing_purpose())
    assert call.state.floor.queued is not None
    assert call.state.floor.queued.request.content == FixedSpeech("May I ask what it's about?")
    call.turn("It's about the overdue invoice.")
    call.screen(1, claims(name="Ravi", surname="Patel", purpose_summary="The invoice is overdue."))
    assert call.state.phase.directive.goal is not Goal.LEARN_PURPOSE
    queued = call.state.floor.queued
    assert queued is None or queued.intent.goal is not Goal.LEARN_PURPOSE
    assert all(ask.goal is not Goal.LEARN_PURPOSE for ask in call.state.phase.asks)


def test_fixed_purpose_question_keeps_unheard_ai_disclosure_first():
    """Fails if removing the wording model lets the question bypass interrupted disclosure."""
    from receptionist.core.fixed_lines import fixed_lines
    from tests.core.factories import OWNER

    call = Call()
    call.send(ev.CallerFileReady(caller_file()))
    call.turn("नमस्ते, मैं रवि पटेल हूँ।", "hi")
    call.end_current(ev.Interrupted(""))
    command = only(call.screen(0, missing_purpose()), Speak)
    assert command.prefix == fixed_lines("hi", OWNER).disclosure_sentence
    assert command.content == FixedSpeech("किस बारे में बात करनी है?")
    assert not call.state.floor.disclosure_heard


def test_answer_over_interrupted_fixed_question_prevents_a_repeat():
    """Fails if a partial fixed question loses its answer and adds an unnecessary caller turn."""
    from receptionist.core.call.asks import AskStatus

    call = Call()
    call.answer(caller_file())
    call.turn("Ravi Patel here.")
    call.screen(0, missing_purpose())
    call.end_current(ev.Interrupted("May I", final_sentence_played=False))
    assert call.state.phase.asks[0].status is AskStatus.NOT_MADE
    call.turn("It's about the overdue invoice.")
    call.screen(1, claims(name="Ravi", surname="Patel", purpose_summary="The invoice is overdue."))
    assert call.state.phase.asks[0].status is AskStatus.ANSWERED
    assert call.state.phase.directive.goal is not Goal.LEARN_PURPOSE
