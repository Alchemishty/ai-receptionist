"""Targeted owner rules (owner, 2026-11-18): exactly one target, four actions, contact >
number > most specific word, rules override scores and emergency claims, and equal
contradictions take a message for the owner to resolve."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from receptionist.core.directive import Goal
from receptionist.core.models import (
    IdentityRecord,
    IdentityStatus,
    OwnerMode,
    PurposeCategory,
    RiskAssessment,
    Rule,
    RuleAction,
    RuleScope,
    RuleStatus,
    Verification,
)
from receptionist.core.policy import PolicyInput, decide
from receptionist.core.policy_input import EndCallAction, RingOwnerAction
from receptionist.core.rule_matching import resolve_rules
from receptionist.core.triage.types import EmergencySeverity, Route
from tests.core.factories import CONFIG, OWNER, RAHUL_SHARMA, caller_file, claims, rule

AT = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
NONE_ID = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
NUMBER_ID = IdentityRecord(IdentityStatus.SINGLE_STRONG, Verification.NUMBER_MATCH, (), 0)
NO_RISK = RiskAssessment(0.0, ())
CRITICAL = claims(
    name="Vikram",
    surname="Mehta",
    purpose=PurposeCategory.EMERGENCY,
    emergency_severity=EmergencySeverity.CRITICAL,
    has_concrete_reason=True,
)
SALES = claims(name="Ravi", surname="Kumar", org_name="HDFC Bank", purpose=PurposeCategory.SALES)


def word(target: str, action: RuleAction, rule_id: str = "w1") -> Rule:
    return rule(RuleScope.WORD, action, target, rule_id)


def decision_for(
    *,
    contact_rules: tuple[Rule, ...] = (),
    number_rules: tuple[Rule, ...] = (),
    word_rules: tuple[Rule, ...] = (),
    said: tuple[str, ...] = (),
    claim: object = None,
    saved: bool = False,
    **overrides: object,
):  # type: ignore[no-untyped-def]  # returns a PolicyDecision
    file = replace(
        caller_file(RAHUL_SHARMA if saved else None),
        contact_rules=contact_rules,
        number_rules=number_rules,
        word_rules=word_rules,
    )
    chosen = claim if claim is not None else claims(name="Ravi", surname="Kumar")
    base = PolicyInput(
        caller_file=file,
        claims=chosen,  # type: ignore[arg-type]  # a CanonicalClaim
        identity=NUMBER_ID if saved else NONE_ID,
        risk=NO_RISK,
        at=AT,
        claims_history=(chosen,),  # type: ignore[arg-type]
        caller_texts=said,
    )
    return decide(replace(base, **overrides), CONFIG)  # type: ignore[arg-type]


# --- matching ---------------------------------------------------------------------------


def test_word_rule_requires_whole_words() -> None:
    """Fails if a word rule matches inside another word ("bank" in "bankrupt") or misses a
    whole-word match regardless of case and punctuation (no synonyms either way)."""
    rules = (word("bank", RuleAction.DECLINE),)
    file = replace(caller_file(), word_rules=rules)
    assert resolve_rules(file, ("I'm bankrupt, please help",)).rule is None
    assert resolve_rules(file, ("It's about your BANK, sir.",)).rule == rules[0]
    assert resolve_rules(file, ("It's about your lender",)).rule is None


def test_word_rule_matches_saved_contact_details_and_claimed_company() -> None:
    """Fails if a word rule ignores the saved contact's name, aliases or notes, or the
    company the caller claimed (company names are word targets)."""
    office = word("office", RuleAction.TAKE_MESSAGE)
    contact = replace(RAHUL_SHARMA, display_name="Rahul Office", aliases=(), notes=None)
    saved_file = replace(caller_file(contact), word_rules=(office,))
    match = resolve_rules(saved_file)
    assert match.rule == office and match.from_caller_file
    hdfc = word("HDFC Bank", RuleAction.TAKE_MESSAGE)
    decision = decision_for(word_rules=(hdfc,), claim=SALES)
    assert decision.route is Route.MESSAGE
    assert decision.rules_fired == ("w1",)


def test_word_rule_target_is_stored_as_whole_words() -> None:
    """Fails if a word target keeps punctuation or case, so the stored rule and a lookup by
    its words disagree, or an empty word target is accepted."""
    assert word("  HDFC Bank! ", RuleAction.DECLINE).target == "hdfc bank"
    with pytest.raises(ValueError, match="no word or phrase"):
        word("!!", RuleAction.DECLINE)


def test_number_rule_target_must_be_e164() -> None:
    """Fails if a number rule accepts a target that isn't an exact E.164 number."""
    with pytest.raises(ValueError, match=r"E\.164"):
        rule(RuleScope.NUMBER, RuleAction.DECLINE, "98200 41736")


# --- precedence -------------------------------------------------------------------------


def test_contact_beats_number_beats_word() -> None:
    """Fails if a broader rule overrides a narrower one: contact > number > word."""
    contact = rule(RuleScope.CONTACT, RuleAction.TAKE_MESSAGE, rule_id="c1")
    number = rule(RuleScope.NUMBER, RuleAction.DECLINE, rule_id="n1")
    loan = word("loan", RuleAction.ALWAYS_RING)
    both = decision_for(
        saved=True,
        contact_rules=(contact,),
        number_rules=(number,),
        word_rules=(loan,),
        said=("about the loan",),
    )
    assert (both.rules_fired, both.route) == (("c1",), Route.MESSAGE)
    no_contact = decision_for(number_rules=(number,), word_rules=(loan,), said=("loan",))
    assert (no_contact.rules_fired, no_contact.route) == (("n1",), Route.DECLINE)


def test_longer_phrase_beats_shorter_word() -> None:
    """Fails if "hdfc" decides a call that also matched the more specific "hdfc bank"."""
    rules = (
        word("hdfc", RuleAction.DECLINE, "w1"),
        word("hdfc bank", RuleAction.ALWAYS_RING, "w2"),
    )
    decision = decision_for(word_rules=rules, said=("Calling from HDFC Bank",))
    assert (decision.rules_fired, decision.route) == (("w2",), Route.RING)


def test_equal_contradictory_words_take_a_message_and_record_the_conflict() -> None:
    """Fails if two equally specific matching words that disagree pick one silently,
    instead of taking a message and recording both for the owner to resolve."""
    rules = (word("loan", RuleAction.DECLINE, "w1"), word("debt", RuleAction.ALWAYS_RING, "w2"))
    decision = decision_for(word_rules=rules, said=("About the loan debt",))
    assert decision.route is Route.MESSAGE
    assert decision.rules_fired == ()
    assert decision.conflicting_rules == ("w1", "w2")
    assert decision.importance is not None
    assert "rule_conflict:w1,w2" in decision.importance.reasons


def test_equal_agreeing_words_are_not_a_conflict() -> None:
    """Fails if two matching words with the same action are reported as a conflict."""
    rules = (word("loan", RuleAction.DECLINE, "w1"), word("debt", RuleAction.DECLINE, "w2"))
    decision = decision_for(word_rules=rules, said=("About the loan debt",))
    assert (decision.route, decision.conflicting_rules) == (Route.DECLINE, ())


def test_inactive_rules_never_apply() -> None:
    """Fails if a proposed or disabled rule decides a call (only owner-activated rules do)."""
    for status in (RuleStatus.PROPOSED, RuleStatus.DISABLED):
        proposed = replace(word("loan", RuleAction.DECLINE), status=status)
        decision = decision_for(word_rules=(proposed,), said=("loan",))
        assert decision.rules_fired == ()


# --- actions override scores and emergencies --------------------------------------------


@pytest.mark.parametrize(
    ("action", "route"),
    [
        (RuleAction.DECLINE, Route.DECLINE),
        (RuleAction.TAKE_MESSAGE, Route.MESSAGE),
    ],
)
def test_message_and_decline_rules_override_a_concrete_emergency(
    action: RuleAction, route: Route
) -> None:
    """Fails if a concrete emergency (which would ring in any mode) overrides the owner's
    Decline or Always take message rule."""
    number = rule(RuleScope.NUMBER, action, rule_id="n1")
    decision = decision_for(number_rules=(number,), claim=CRITICAL)
    assert decision.route is route
    assert RingOwnerAction() not in decision.actions


def test_never_ring_replaces_ring_but_keeps_scored_routing() -> None:
    """Fails if Never ring rings a concrete emergency, or turns a call that scoring would
    decline into a message (it only removes Ring)."""
    never = rule(RuleScope.NUMBER, RuleAction.NEVER_RING, rule_id="n1")
    emergency = decision_for(number_rules=(never,), claim=CRITICAL)
    assert emergency.route is Route.MESSAGE and emergency.rules_fired == ("n1",)
    sales = decision_for(number_rules=(never,), claim=replace(SALES, org=None))
    assert sales.route is Route.DECLINE


def test_always_ring_overrides_dnd_and_sales_deductions() -> None:
    """Fails if an Always ring rule is still subject to the DND threshold or the sales
    deduction (a permission, never a score)."""
    always = word("hdfc bank", RuleAction.ALWAYS_RING)
    dnd = replace(caller_file(), owner=replace(OWNER, mode=OwnerMode.DND), word_rules=(always,))
    decision = decision_for(caller_file=dnd, claim=SALES)
    assert decision.route is Route.RING
    assert decision.actions == (RingOwnerAction(),)


def test_decline_hold_caps_always_ring_except_concrete_danger() -> None:
    """Fails if an explicit owner decline hold doesn't cap Always ring at Message, or caps
    a concrete emergency (owner, 2026-11-18: the hold remains even for Always ring)."""
    always = rule(RuleScope.NUMBER, RuleAction.ALWAYS_RING, rule_id="n1")
    held = decision_for(number_rules=(always,), decline_hold_active=True)
    assert held.route is Route.MESSAGE
    danger = decision_for(number_rules=(always,), decline_hold_active=True, claim=CRITICAL)
    assert danger.route is Route.RING


def test_ring_is_frozen_against_later_word_matches() -> None:
    """Fails if a word rule matched after Ring was authorised withdraws the ring."""
    decline = word("loan", RuleAction.DECLINE)
    decision = decision_for(word_rules=(decline,), said=("about a loan",), outcome=Route.RING)
    assert decision.route is Route.RING


def test_later_word_match_reopens_a_message() -> None:
    """Fails if an Always ring word said after a message was taken is ignored (only Ring is
    frozen; rules override the scored Message)."""
    always = word("society office", RuleAction.ALWAYS_RING)
    decision = decision_for(
        word_rules=(always,), said=("Calling from the society office",), outcome=Route.MESSAGE
    )
    assert decision.route is Route.RING


def test_ruled_call_skips_clarifying_questions() -> None:
    """Fails if a call an owner rule decides still asks who's calling or why first."""
    decline = rule(RuleScope.NUMBER, RuleAction.DECLINE, rule_id="n1")
    decision = decision_for(number_rules=(decline,), claim=claims())
    assert decision.directive.goal is Goal.DECLINE_POLITELY
    assert decision.actions == (EndCallAction(decision.actions[0].resolution),)  # type: ignore[union-attr]


def test_never_ring_still_asks_clarifying_questions() -> None:
    """Fails if Never ring (scored routing without Ring) skips the identity question an
    unnamed caller would otherwise get."""
    never = rule(RuleScope.NUMBER, RuleAction.NEVER_RING, rule_id="n1")
    decision = decision_for(number_rules=(never,), claim=claims())
    assert decision.route is None
    assert decision.directive.goal in (Goal.LEARN_IDENTITY, Goal.LEARN_PURPOSE)
