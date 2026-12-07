"""Targeted rules in the call phase (owner, 2026-11-18): an Always ring that needs nothing
the caller says rings at the greeting, after the disclosure; words the caller says match
word rules; the manual block is never answered."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from receptionist.core.call import events as ev
from receptionist.core.call.commands import DirectiveSpeech, FixedSpeech, RingOwner, Speak
from receptionist.core.call.state import Phase
from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.ids import NumberE164
from receptionist.core.models import NumberMemory, Resolution, RuleAction, RuleScope
from receptionist.core.triage.types import DeclineHold, Route
from tests.core.call.driver import AT, Call, of_type, only
from tests.core.factories import OWNER, RAHUL_SHARMA, caller_file, claims, rule

ALWAYS_RING_NUMBER = rule(RuleScope.NUMBER, RuleAction.ALWAYS_RING, rule_id="n1")
DISCLOSURE = fixed_lines("en", OWNER).disclosure_sentence


def test_always_ring_number_rings_at_greeting_after_disclosure() -> None:
    """Fails if an Always ring number rule waits for screening instead of ringing at once,
    or the greeting skips the disclosure (AI disclosure always comes first)."""
    call = Call()
    file = replace(caller_file(), number_rules=(ALWAYS_RING_NUMBER,))
    commands = call.send(ev.CallerFileReady(file))
    greeting = only(commands, Speak)
    assert isinstance(greeting.content, FixedSpeech)
    assert DISCLOSURE[1:] in greeting.content.text
    assert "connect you" in greeting.content.text
    assert len(of_type(commands, RingOwner)) == 1
    assert call.phase is Phase.HOLDING
    importance = call.state.phase.importance
    assert importance is not None and "rule:always_ring:n1" in importance.reasons


def test_saved_name_word_rule_rings_at_greeting() -> None:
    """Fails if a word rule found in the saved contact's name ("Society Office HSR" for the
    rule "society office") doesn't ring at the greeting like a contact rule would."""
    society = replace(RAHUL_SHARMA, display_name="Society Office HSR", aliases=())
    always = rule(RuleScope.WORD, RuleAction.ALWAYS_RING, "society office", "w1")
    call = Call()
    commands = call.send(ev.CallerFileReady(replace(caller_file(society), word_rules=(always,))))
    assert len(of_type(commands, RingOwner)) == 1
    assert call.phase is Phase.HOLDING


def test_decline_hold_stops_greeting_ring() -> None:
    """Fails if an Always ring rings at the greeting while the owner's explicit decline hold
    is active (the hold remains even for Always ring)."""
    memory = NumberMemory(
        NumberE164("+919990000001"),
        1,
        (),
        None,
        None,
        decline_hold=DeclineHold(AT + timedelta(minutes=10)),
    )
    file = replace(caller_file(), number_rules=(ALWAYS_RING_NUMBER,), memory=memory)
    call = Call()
    commands = call.send(ev.CallerFileReady(file))
    assert of_type(commands, RingOwner) == []
    assert call.phase is Phase.SCREENING


def test_spoken_word_rule_needs_the_caller_to_say_it() -> None:
    """Fails if a word rule that only the caller's speech can match acts at the greeting, or
    doesn't act once the caller says it (the screener's claim alone doesn't carry it)."""
    loan = rule(RuleScope.WORD, RuleAction.DECLINE, "loan offer", "w1")
    call = Call()
    call.answer(replace(caller_file(), word_rules=(loan,)))
    assert call.phase is Phase.SCREENING
    call.turn("Hi, I have a great loan offer for you")
    call.finish_current()
    commands = call.screen(0, claims(name="Ravi", surname="Kumar"))
    line = only(commands, Speak)
    assert isinstance(line.content, DirectiveSpeech)
    assert line.content.directive.goal is Goal.DECLINE_POLITELY
    assert call.state.phase.outcome is Route.DECLINE


def test_manual_block_is_never_answered_above_rules() -> None:
    """Fails if a blocked number with an Always ring rule is answered: the manual block is
    above every rule."""
    file = replace(caller_file(is_blocked=True), number_rules=(ALWAYS_RING_NUMBER,))
    call = Call()
    commands = call.send(ev.CallerFileReady(file))
    assert of_type(commands, Speak) == [] and of_type(commands, RingOwner) == []
    assert (call.phase, call.state.phase.resolution) == (Phase.ENDED, Resolution.BLOCKED)
