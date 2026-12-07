"""The pure plan for a review answer: what must still be true, and what to write."""

import itertools
from collections.abc import Callable
from dataclasses import replace

import pytest

from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.learning_plan import (
    AttachNumber,
    BlockNumber,
    CreateRule,
    DisableRule,
    LearningFacts,
    LearningPlan,
    MarkApplied,
    NumberOwnedBy,
    NumberUnowned,
    ReviewAnswer,
    ReviewChoice,
    ReviewItem,
    ReviewOpen,
    RuleActive,
    plan_answer,
)
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus

NUMBER = NumberE164("+919990000777")
RAHUL = ContactId("contact-rahul")


def item(
    context: dict[str, str] | None = None, status: ReviewStatus = ReviewStatus.OPEN
) -> ReviewItem:
    return ReviewItem(
        "review-1",
        CallId("call-a"),
        "Did you contact Acme?",
        tuple(c.value for c in ReviewChoice),
        context if context is not None else {"number_e164": NUMBER, "org_name": "Acme Finance"},
        status,
        None,
    )


def facts(number_owner: ContactId | None = None, rules: tuple[Rule, ...] = ()) -> LearningFacts:
    return LearningFacts(number_owner, rules)


def ids() -> Callable[[], RuleId]:
    counter = itertools.count(1)
    return lambda: RuleId(f"new-{next(counter)}")


def active(rule_id: str, scope: RuleScope, target: str, action: RuleAction) -> Rule:
    return Rule(RuleId(rule_id), scope, target, action, "", RuleStatus.ACTIVE, "owner", None)


def plan(
    choice: str,
    *,
    free_text: str | None = None,
    contact_id: ContactId | None = None,
    parsed_rule: Rule | None = None,
    review: ReviewItem | None = None,
    known: LearningFacts | None = None,
) -> LearningPlan:
    return plan_answer(
        review if review is not None else replace(item(), options=(choice,)),
        ReviewAnswer(choice, free_text, contact_id),
        known or facts(),
        parsed_rule,
        ids(),
    )


def created(result: LearningPlan) -> list[Rule]:
    return [e.rule for e in result.effects if isinstance(e, CreateRule)]


# --- one test per choice (test_plan_covers_every_choice checks the list) ------------------


@pytest.mark.parametrize(
    ("choice", "action"),
    [
        ("always_ring", RuleAction.ALWAYS_RING),
        ("never_ring", RuleAction.NEVER_RING),
        ("take_message", RuleAction.TAKE_MESSAGE),
        ("decline", RuleAction.DECLINE),
    ],
)
def test_plan_number_choices(choice: str, action: RuleAction) -> None:
    """Fails if a number answer doesn't create one active rule on exactly this number with
    the chosen action, from this call."""
    [rule] = created(plan(choice))
    assert (rule.scope, rule.target, rule.action, rule.status) == (
        RuleScope.NUMBER,
        NUMBER,
        action,
        RuleStatus.ACTIVE,
    )
    assert rule.rule_id == "new-1" and rule.origin_call_id == "call-a"


@pytest.mark.parametrize("choice", ["block", "emergency_no_block"])
def test_plan_block_is_a_manual_block_not_a_rule(choice: str) -> None:
    """Fails if "block" writes a rule instead of the manual block (above every rule), or
    the plan isn't opened by ReviewOpen and closed by MarkApplied."""
    result = plan(choice)
    assert created(result) == []
    assert BlockNumber(NUMBER, CallId("call-a")) in result.effects
    assert result.preconditions == (ReviewOpen("review-1"),)
    assert result.effects[-1] == MarkApplied("review-1", ReviewAnswer(choice, None, None))


@pytest.mark.parametrize(
    ("choice", "action"),
    [
        ("always_ring_company", RuleAction.ALWAYS_RING),
        ("take_message_company", RuleAction.TAKE_MESSAGE),
        ("decline_company", RuleAction.DECLINE),
    ],
)
def test_plan_company_choices_are_word_rules(choice: str, action: RuleAction) -> None:
    """Fails if a company answer doesn't become a word rule on the claimed company's name
    (company names are word targets; owner, 2026-11-18)."""
    [rule] = created(plan(choice))
    assert (rule.scope, rule.target, rule.action) == (RuleScope.WORD, "acme finance", action)


def test_plan_block_plus_company_decline() -> None:
    """Fails if "block this number and decline the company" loses either half."""
    result = plan("block+decline_company")
    [rule] = created(result)
    assert (rule.scope, rule.target, rule.action) == (
        RuleScope.WORD,
        "acme finance",
        RuleAction.DECLINE,
    )
    assert BlockNumber(NUMBER, CallId("call-a")) in result.effects


def test_plan_company_choice_without_company_fails() -> None:
    """Fails if a company answer on a review with no company silently does nothing."""
    with pytest.raises(ValueError, match="no company name for 'decline_company'"):
        plan("decline_company", review=item({"number_e164": NUMBER}))


def test_plan_number_choice_without_number_fails() -> None:
    """Fails if a number answer or a block on a review with no number silently does
    nothing."""
    with pytest.raises(ValueError, match="no number for a 'decline' rule"):
        plan("decline", review=item({"org_name": "Acme"}))
    with pytest.raises(ValueError, match="no number to block"):
        plan("block", review=item({"org_name": "Acme"}))


def test_plan_add_to_contact() -> None:
    """Fails if attaching a number isn't guarded by the number still being unowned."""
    result = plan("add_to_contact", contact_id=RAHUL)
    assert NumberUnowned(NUMBER) in result.preconditions
    assert AttachNumber(RAHUL, NUMBER) in result.effects


def test_plan_add_to_contact_already_owned_by_same_contact() -> None:
    """Fails if re-attaching a number the chosen contact already has is refused."""
    result = plan("add_to_contact", contact_id=RAHUL, known=facts(number_owner=RAHUL))
    assert NumberOwnedBy(NUMBER, RAHUL) in result.preconditions


def test_plan_add_to_contact_needs_contact() -> None:
    """Fails if "add to contact" without a chosen contact silently does nothing."""
    with pytest.raises(ValueError, match="contact_id"):
        plan("add_to_contact")


def test_plan_custom() -> None:
    """Fails if a parsed custom rule isn't created, or is created active."""
    parsed = Rule(
        RuleId("parsed-1"),
        RuleScope.NUMBER,
        NUMBER,
        RuleAction.TAKE_MESSAGE,
        "x",
        RuleStatus.PROPOSED,
        "owner",
        CallId("call-a"),
    )
    result = plan("custom", free_text="take a message", parsed_rule=parsed)
    assert created(result) == [parsed]


def test_plan_custom_needs_text() -> None:
    """Fails if a custom answer without the owner's text is accepted."""
    with pytest.raises(ValueError, match="instruction text"):
        plan("custom", free_text="  ")


def test_plan_no_change() -> None:
    """Fails if "no change" writes anything besides closing the review."""
    result = plan("no_change")
    assert result.effects == (MarkApplied("review-1", ReviewAnswer("no_change", None, None)),)


def test_plan_emergency_yes() -> None:
    """Fails if "yes, it was an emergency" writes a rule."""
    assert created(plan("emergency_yes")) == []


def test_plan_unknown_choice() -> None:
    """Fails if a typo is treated as "no change"."""
    with pytest.raises(ValueError, match="blok"):
        plan("blok")


PLANNED = {
    "always_ring", "never_ring", "take_message", "decline", "block", "emergency_no_block",
    "keep_unblocked", "risk_yes", "risk_no", "risk_unsure", "prior_yes", "prior_no",
    "prior_unsure", "prefer_rule", "confirm_conflict", "change_selection", "confirm_rule",
    "discard_rule",
    "always_ring_company", "take_message_company", "decline_company", "add_to_contact",
    "custom", "no_change", "emergency_yes", "severity_extreme", "severity_critical",
    "severity_claimed", "severity_none", "identity_confirmed", "identity_incorrect",
    "save_contact",
}  # fmt: skip


def test_plan_covers_every_choice() -> None:
    """Fails if a review choice is added without a plan test above."""
    assert {c.value for c in ReviewChoice} == PLANNED


# --- the latest answer replaces --------------------------------------------------------------


def test_latest_answer_replaces_the_earlier_rule_on_the_target() -> None:
    """Fails if "always ring" for a number an earlier answer declined leaves both active."""
    old = active("old-decline", RuleScope.NUMBER, NUMBER, RuleAction.DECLINE)
    result = plan("always_ring", known=facts(rules=(old,)))
    assert RuleActive(RuleId("old-decline")) in result.preconditions
    assert DisableRule(RuleId("old-decline"), RuleId("new-1")) in result.effects
    kinds = [type(e) for e in result.effects]
    assert kinds.index(CreateRule) < kinds.index(DisableRule)  # the replacement exists first


def test_company_answer_replaces_the_earlier_word_rule() -> None:
    """Fails if a company answer leaves an earlier active rule on the same company word."""
    old = active("old-word", RuleScope.WORD, "acme finance", RuleAction.TAKE_MESSAGE)
    result = plan("always_ring_company", known=facts(rules=(old,)))
    assert DisableRule(RuleId("old-word"), RuleId("new-1")) in result.effects


def test_replacement_is_per_scope_and_target() -> None:
    """Fails if a number answer disables a word rule, or another number's rule."""
    word = active("word-decline", RuleScope.WORD, "acme finance", RuleAction.DECLINE)
    other = active("other-number", RuleScope.NUMBER, "+919990000001", RuleAction.DECLINE)
    result = plan("take_message", known=facts(rules=(word, other)))
    assert not any(isinstance(e, DisableRule) for e in result.effects)


def test_block_replaces_no_rule() -> None:
    """Fails if a manual block disables the number's rules (the block sits above them; an
    unblock should find them as they were)."""
    old = active("old", RuleScope.NUMBER, NUMBER, RuleAction.ALWAYS_RING)
    result = plan("block", known=facts(rules=(old,)))
    assert not any(isinstance(e, DisableRule) for e in result.effects)


def test_proposed_rule_replaces_nothing() -> None:
    """Fails if a parsed (proposed) rule disables an active rule before the owner confirms."""
    old = active("old-decline", RuleScope.NUMBER, NUMBER, RuleAction.DECLINE)
    parsed = Rule(
        RuleId("parsed-1"),
        RuleScope.NUMBER,
        NUMBER,
        RuleAction.TAKE_MESSAGE,
        "x",
        RuleStatus.PROPOSED,
        "owner",
        None,
    )
    result = plan("custom", free_text="x", parsed_rule=parsed, known=facts(rules=(old,)))
    assert not any(isinstance(e, DisableRule) for e in result.effects)


def test_two_rules_for_one_target_refused() -> None:
    """Fails if one answer creates two active rules for the same number."""
    with pytest.raises(ValueError, match="'always_ring' and 'decline'"):
        plan("always_ring+decline")


@pytest.mark.parametrize(
    "choice",
    [
        "severity_extreme",
        "severity_critical",
        "severity_claimed",
        "severity_none",
        "identity_confirmed",
        "identity_incorrect",
        "keep_unblocked",
    ],
)
def test_feedback_labels_do_not_create_rules_or_contacts(choice: str) -> None:
    """Fails if evaluation feedback silently changes live routing or trusts a caller."""
    result = plan(choice)
    assert result.effects == (MarkApplied(item().review_id, ReviewAnswer(choice, None, None)),)


def test_explicit_save_contact_is_a_separate_effect() -> None:
    """Fails if saving a contact is inferred from identity/severity confirmation."""
    from receptionist.core.learning_plan import SaveContact

    result = plan(
        "save_contact", review=item({"number_e164": NUMBER, "caller_name": "Vikram Mehta"})
    )
    assert SaveContact("Vikram Mehta", NUMBER) in result.effects
    assert NumberUnowned(NUMBER) in result.preconditions


@pytest.mark.parametrize(
    "choice", ["save_contact", "identity_confirmed", "block", "severity_none+block"]
)
def test_sequential_review_refuses_choices_from_later_steps(choice: str) -> None:
    """Fails if a forged answer bypasses emergency feedback and changes contacts or blocks."""
    review = replace(
        item(),
        options=("severity_none", "no_change"),
        context={
            "review_stage": "emergency_check",
            "number_e164": NUMBER,
        },
    )
    with pytest.raises(ValueError, match="not offered"):
        plan_answer(review, ReviewAnswer(choice, None, None), facts(), None, lambda: RuleId("r"))
