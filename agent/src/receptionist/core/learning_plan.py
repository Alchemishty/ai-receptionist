"""The owner's answer to a review, planned before anything is written (spec §7.8).

`plan_answer` is pure: it validates the answer against the facts read just before, and
returns what must still hold (preconditions) and what to write (effects). A `LearningWriter`
then checks the preconditions under lock and applies the effects in one transaction.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.lifecycles import (
    Actor,
    ReviewStatus,
    RuleLifecycleAction,
    rule_transition,
)
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from receptionist.core.review_flow import (
    CreateReview,
    checked_stage,
    followup_review,
    next_review,
    recorded_answers,
    review_step,
)

EMERGENCY_YES = "emergency_yes"  # the two answers `false_emergency_rate` counts
EMERGENCY_NO_BLOCK = "emergency_no_block"


class ReviewChoice(StrEnum):
    ALWAYS_RING = "always_ring"  # a rule on this number
    NEVER_RING = "never_ring"
    TAKE_MESSAGE = "take_message"
    DECLINE = "decline"
    BLOCK = "block"  # the manual block, never a rule
    KEEP_UNBLOCKED = "keep_unblocked"
    RISK_YES = "risk_yes"
    RISK_NO = "risk_no"
    RISK_UNSURE = "risk_unsure"
    PRIOR_YES = "prior_yes"
    PRIOR_NO = "prior_no"
    PRIOR_UNSURE = "prior_unsure"
    PREFER_RULE = "prefer_rule"
    CONFIRM_CONFLICT = "confirm_conflict"
    CHANGE_SELECTION = "change_selection"
    CONFIRM_RULE = "confirm_rule"
    DISCARD_RULE = "discard_rule"
    ALWAYS_RING_COMPANY = "always_ring_company"  # a word rule on the claimed company's name
    TAKE_MESSAGE_COMPANY = "take_message_company"
    DECLINE_COMPANY = "decline_company"
    ADD_TO_CONTACT = "add_to_contact"
    CUSTOM = "custom"
    NO_CHANGE = "no_change"
    SEVERITY_EXTREME = "severity_extreme"
    SEVERITY_CRITICAL = "severity_critical"
    SEVERITY_CLAIMED = "severity_claimed"
    SEVERITY_NONE = "severity_none"
    IDENTITY_CONFIRMED = "identity_confirmed"
    IDENTITY_INCORRECT = "identity_incorrect"
    SAVE_CONTACT = "save_contact"
    EMERGENCY_YES = EMERGENCY_YES  # "Was it really an emergency?" (spec §7.7)
    EMERGENCY_NO_BLOCK = EMERGENCY_NO_BLOCK


@dataclass(frozen=True)
class ReviewAnswer:
    choice: str
    free_text: str | None
    contact_id: ContactId | None


@dataclass(frozen=True)
class ReviewItem:
    review_id: str
    call_id: CallId
    question: str
    options: tuple[str, ...]
    context: Mapping[str, str]
    status: ReviewStatus
    answer: ReviewAnswer | None
    dedupe_key: str | None = None
    rule_ids: tuple[RuleId, ...] = ()


# --- preconditions: checked under lock by the writer ----------------------------------------


@dataclass(frozen=True)
class ReviewOpen:
    review_id: str


@dataclass(frozen=True)
class NumberUnowned:
    number_e164: NumberE164


@dataclass(frozen=True)
class NumberOwnedBy:
    number_e164: NumberE164
    contact_id: ContactId


@dataclass(frozen=True)
class RuleActive:
    """A rule this answer replaces is still active."""

    rule_id: RuleId


@dataclass(frozen=True)
class RuleUnchanged:
    rule: Rule


type Precondition = ReviewOpen | NumberUnowned | NumberOwnedBy | RuleActive | RuleUnchanged


# --- effects: applied in order, in one transaction ------------------------------------------


@dataclass(frozen=True)
class CreateRule:
    rule: Rule


@dataclass(frozen=True)
class DisableRule:
    rule_id: RuleId
    replaced_by: RuleId


@dataclass(frozen=True)
class AttachNumber:
    contact_id: ContactId
    number_e164: NumberE164


@dataclass(frozen=True)
class SaveContact:
    display_name: str
    number_e164: NumberE164


@dataclass(frozen=True)
class BlockNumber:
    """The owner's manual block: the number is never answered, above every rule."""

    number_e164: NumberE164
    origin_call_id: CallId


@dataclass(frozen=True)
class MarkApplied:
    review_id: str
    answer: ReviewAnswer


@dataclass(frozen=True)
class ChangeRuleStatus:
    rule_id: RuleId
    action: RuleLifecycleAction


@dataclass(frozen=True)
class CloseCallReviews:
    call_id: CallId
    except_review_id: str


type Effect = (
    CreateRule
    | DisableRule
    | AttachNumber
    | SaveContact
    | BlockNumber
    | CreateReview
    | ChangeRuleStatus
    | CloseCallReviews
    | MarkApplied
)


@dataclass(frozen=True)
class LearningPlan:
    review_id: str
    preconditions: tuple[Precondition, ...]
    effects: tuple[Effect, ...]


@dataclass(frozen=True)
class LearningFacts:
    """What the plan depends on, read just before planning."""

    number_owner: ContactId | None  # the contact holding the review's number
    active_rules_for_target: tuple[Rule, ...]  # active rules on the number and company word
    review_rules: tuple[Rule, ...] = ()


@dataclass(frozen=True)
class ApplyResult:
    rules: tuple[Rule, ...]
    replaced: tuple[RuleId, ...]
    already_applied: bool


class PreconditionFailed(ValueError):
    """A fact the plan relied on changed before it was applied; nothing was written."""

    def __init__(self, precondition: Precondition, detail: str) -> None:
        super().__init__(detail)
        self.precondition = precondition
        self.detail = detail


# --- planning ---------------------------------------------------------------------------------

_NUMBER_ACTIONS = {
    ReviewChoice.ALWAYS_RING: RuleAction.ALWAYS_RING,
    ReviewChoice.NEVER_RING: RuleAction.NEVER_RING,
    ReviewChoice.TAKE_MESSAGE: RuleAction.TAKE_MESSAGE,
    ReviewChoice.DECLINE: RuleAction.DECLINE,
}
COMPANY_CHOICES = {  # "Apply to [company] from any number": a word rule on its name
    ReviewChoice.ALWAYS_RING_COMPANY: RuleAction.ALWAYS_RING,
    ReviewChoice.TAKE_MESSAGE_COMPANY: RuleAction.TAKE_MESSAGE,
    ReviewChoice.DECLINE_COMPANY: RuleAction.DECLINE,
}
_BLOCK_CHOICES = {ReviewChoice.BLOCK, ReviewChoice.EMERGENCY_NO_BLOCK}


def parse_choices(choice: str) -> list[ReviewChoice]:
    if choice.startswith("prefer_rule:") and choice.removeprefix("prefer_rule:"):
        return [ReviewChoice.PREFER_RULE]
    parts = [p.strip() for p in choice.split("+") if p.strip()]
    unknown = [p for p in parts if p not in ReviewChoice.__members__.values()]
    if unknown or not parts:
        raise ValueError(f"unknown review choice(s) {unknown or [choice]}")
    return [ReviewChoice(p) for p in parts]


def _owner_rule(
    new_rule_id: Callable[[], RuleId],
    scope: RuleScope,
    target: str,
    action: RuleAction,
    item: ReviewItem,
) -> Rule:
    status = rule_transition(RuleStatus.PROPOSED, RuleLifecycleAction.ACTIVATE, Actor.OWNER)
    return Rule(
        new_rule_id(),
        scope,
        target,
        action,
        item.question,
        status,
        "owner",
        item.call_id,
    )


def _new_rules(
    item: ReviewItem,
    choices: list[ReviewChoice],
    facts: LearningFacts,
    parsed_rule: Rule | None,
    new_rule_id: Callable[[], RuleId],
) -> list[Rule]:
    number = item.context.get("number_e164")
    rules: list[Rule] = []
    for choice in choices:
        if choice in _NUMBER_ACTIONS:
            if number is None:
                raise ValueError(f"review {item.review_id} has no number for a '{choice}' rule")
            action = _NUMBER_ACTIONS[choice]
            rules.append(_owner_rule(new_rule_id, RuleScope.NUMBER, number, action, item))
        elif choice in COMPANY_CHOICES:
            company = (item.context.get("org_name") or "").strip()
            if not company:
                raise ValueError(f"review {item.review_id} has no company name for '{choice}'")
            action = COMPANY_CHOICES[choice]
            rules.append(_owner_rule(new_rule_id, RuleScope.WORD, company, action, item))
        elif choice is ReviewChoice.CUSTOM:
            if parsed_rule is None:
                raise ValueError(f"review {item.review_id}: the custom rule wasn't parsed")
            rules.append(parsed_rule)
    _refuse_two_routing_rules(choices, rules)
    return rules


def _refuse_two_routing_rules(choices: list[ReviewChoice], rules: list[Rule]) -> None:
    seen: dict[tuple[RuleScope, str], Rule] = {}
    for rule in rules:
        if rule.status is not RuleStatus.ACTIVE:
            continue
        earlier = seen.setdefault((rule.scope, rule.target), rule)
        if earlier is not rule:
            routing = [c.value for c in choices if c in _NUMBER_ACTIONS or c in COMPANY_CHOICES]
            pair = " and ".join(f"'{c}'" for c in routing)
            raise ValueError(f"choose one of {pair} for {rule.target}, not both")


def _replacements(
    rules: list[Rule], facts: LearningFacts
) -> tuple[list[Precondition], list[Effect]]:
    """The latest answer replaces (owner): an earlier active rule on the same scope and
    target is disabled, pointing at the rule that replaced it."""
    preconditions: list[Precondition] = []
    effects: list[Effect] = []
    for new in rules:
        if new.status is not RuleStatus.ACTIVE:
            continue
        for old in facts.active_rules_for_target:
            same_target = (old.scope, old.target) == (new.scope, new.target)
            if same_target and old.rule_id != new.rule_id:
                preconditions.append(RuleActive(old.rule_id))
                effects.append(DisableRule(old.rule_id, new.rule_id))
    return preconditions, effects


def checked_choices(review_id: str, answer: ReviewAnswer) -> list[ReviewChoice]:
    """The answer's choices, refusing what no fact can fix: unknown choices, a missing
    contact or instruction text. Run before any model call, and again by `plan_answer`."""
    choices = parse_choices(answer.choice)
    if ReviewChoice.ADD_TO_CONTACT in choices and answer.contact_id is None:
        raise ValueError("add_to_contact needs the contact_id the owner picked")
    if ReviewChoice.CUSTOM in choices and not (answer.free_text or "").strip():
        raise ValueError("custom answers need the owner's instruction text")
    return choices


def plan_answer(
    item: ReviewItem,
    answer: ReviewAnswer,
    facts: LearningFacts,
    parsed_rule: Rule | None,
    new_rule_id: Callable[[], RuleId],
) -> LearningPlan:
    """Validate the answer and plan it. Raises `ValueError` naming the choice and the missing
    input. The review's status is the writer's precondition, not checked here."""
    choices = checked_choices(item.review_id, answer)
    if answer.choice not in item.options:
        raise ValueError(f"review {item.review_id}: choice {answer.choice!r} is not offered")
    preconditions: list[Precondition] = [ReviewOpen(item.review_id)]
    rules = _new_rules(item, choices, facts, parsed_rule, new_rule_id)
    effects: list[Effect] = [CreateRule(rule) for rule in rules]
    replaced_checks, replacements = _replacements(rules, facts)
    preconditions += replaced_checks
    effects += replacements
    if _BLOCK_CHOICES & set(choices):
        number = item.context.get("number_e164")
        if number is None:
            raise ValueError(f"review {item.review_id} has no number to block")
        effects.append(BlockNumber(NumberE164(number), item.call_id))
        effects.append(CloseCallReviews(item.call_id, item.review_id))
    if ReviewChoice.SAVE_CONTACT in choices:
        number, name = item.context.get("number_e164"), item.context.get("caller_name")
        if not number or not name or not name.strip():
            raise ValueError(
                f"review {item.review_id}: save_contact needs number_e164 and caller_name"
            )
        preconditions.append(NumberUnowned(NumberE164(number)))
        effects.append(SaveContact(name.strip(), NumberE164(number)))
    if ReviewChoice.ADD_TO_CONTACT in choices and answer.contact_id is not None:
        number = item.context.get("number_e164")
        if number is None:
            raise ValueError(f"review {item.review_id} has no number for 'add_to_contact'")
        owned = facts.number_owner == answer.contact_id
        preconditions.append(
            NumberOwnedBy(NumberE164(number), answer.contact_id)
            if owned
            else NumberUnowned(NumberE164(number))
        )
        effects.append(AttachNumber(answer.contact_id, NumberE164(number)))
    extra_checks, extra_effects, followup = _review_followup(item, answer, facts, parsed_rule)
    preconditions.extend(extra_checks)
    effects.extend(extra_effects)
    if followup is not None:
        effects.append(followup)
    effects.append(MarkApplied(item.review_id, answer))
    return LearningPlan(item.review_id, tuple(preconditions), tuple(effects))


def rule_snapshot(rule: Rule) -> dict[str, str]:
    return {
        "rule_id": rule.rule_id,
        "scope": rule.scope.value,
        "target": rule.target,
        "action": rule.action.value,
        "instruction": rule.instruction,
        "status": rule.status.value,
        "source": rule.source,
        "origin_call_id": rule.origin_call_id or "",
    }


def rule_description(rule: Rule) -> str:
    action = {
        RuleAction.ALWAYS_RING: "Always ring",
        RuleAction.NEVER_RING: "Never ring",
        RuleAction.TAKE_MESSAGE: "Take a message",
        RuleAction.DECLINE: "Decline",
    }[rule.action]
    return f"{rule.instruction or action} — {action} ({rule.scope.value}: {rule.target})"


def validate_offered_answer(item: ReviewItem, answer: ReviewAnswer) -> list[ReviewChoice]:
    if answer.choice not in item.options:
        raise ValueError(f"review {item.review_id}: choice {answer.choice!r} is not offered")
    return checked_choices(item.review_id, answer)


def _review_followup(
    item: ReviewItem,
    answer: ReviewAnswer,
    facts: LearningFacts,
    parsed_rule: Rule | None,
) -> tuple[list[Precondition], list[Effect], CreateReview | None]:
    context = dict(item.context)
    choice = answer.choice
    if context.get("review_flow_version") != "2":
        return [], [], None
    rules = {rule.rule_id: rule for rule in facts.review_rules}
    answers = recorded_answers(context)
    answers[checked_stage(context)] = choice
    context["review_answers"] = json.dumps(answers)
    if choice == "custom":
        if parsed_rule is None:
            raise ValueError("custom review is missing its proposed rule")
        pending = json.loads(context.get("pending_rule_ids", "[]"))
        descriptions = json.loads(context.get("pending_rule_descriptions", "{}"))
        if not isinstance(pending, list) or not isinstance(descriptions, dict):
            raise ValueError("pending review rule context is malformed")
        context["pending_rule_ids"] = json.dumps([*pending, parsed_rule.rule_id])
        context["pending_rule_descriptions"] = json.dumps(
            {**descriptions, parsed_rule.rule_id: rule_description(parsed_rule)}
        )
        snapshots = json.loads(context.get("pending_rule_snapshots", "{}"))
        if not isinstance(snapshots, dict):
            raise ValueError("pending_rule_snapshots must map ids to reviewed rule definitions")
        context["pending_rule_snapshots"] = json.dumps(
            {**snapshots, parsed_rule.rule_id: rule_snapshot(parsed_rule)}
        )
        return [], [], next_review(item.call_id, context)
    if choice in ("confirm_rule", "discard_rule"):
        pending_rule = rules.get(RuleId(context["pending_rule_id"]))
        if pending_rule is None:
            if choice == "discard_rule":
                return [], [], next_review(item.call_id, context)
            raise ValueError("the proposed rule was deleted; discard this proposal to continue")
        rule = pending_rule
        target = RuleStatus.ACTIVE if choice == "confirm_rule" else RuleStatus.DISABLED
        effects: list[Effect] = []
        if rule.status is RuleStatus.PROPOSED:
            snapshots = json.loads(context.get("pending_rule_snapshots", "{}"))
            if not isinstance(snapshots, dict):
                raise ValueError("pending_rule_snapshots must map ids to reviewed rule definitions")
            if choice == "confirm_rule" and snapshots.get(rule.rule_id) != rule_snapshot(rule):
                answers.pop(context["review_stage"], None)
                context["review_answers"] = json.dumps(answers)
                descriptions = json.loads(context.get("pending_rule_descriptions", "{}"))
                context["pending_rule_descriptions"] = json.dumps(
                    {**descriptions, rule.rule_id: rule_description(rule)}
                )
                context["pending_rule_snapshots"] = json.dumps(
                    {**snapshots, rule.rule_id: rule_snapshot(rule)}
                )
                refreshed = next_review(item.call_id, context)
                if refreshed is None:
                    raise ValueError("changed proposal has no pending confirmation step")
                return (
                    [RuleUnchanged(rule)],
                    [],
                    replace(
                        refreshed,
                        question="The proposal changed. Please review it again. "
                        + refreshed.question,
                    ),
                )
            action = (
                RuleLifecycleAction.ACTIVATE
                if choice == "confirm_rule"
                else RuleLifecycleAction.DISABLE
            )
            effects.append(ChangeRuleStatus(rule.rule_id, action))
        elif rule.status is not target:
            raise ValueError(
                f"rule {rule.rule_id} is already {rule.status}; "
                "refresh and acknowledge that decision"
            )
        return [RuleUnchanged(rule)], effects, next_review(item.call_id, context)
    if choice.startswith("prefer_rule:"):
        selected = RuleId(choice.removeprefix("prefer_rule:"))
        active = tuple(r for r in facts.review_rules if r.status is RuleStatus.ACTIVE)
        if selected not in {r.rule_id for r in active}:
            raise ValueError(f"rule {selected} is no longer active; refresh the rule conflict")
        context["selected_rule_id"] = selected
        context["conflict_snapshot"] = json.dumps([rule_snapshot(r) for r in facts.review_rules])
        keep = rules[selected]
        disabled = [rule_description(r) for r in active if r.rule_id != selected]
        question = f"Keep active: {rule_description(keep)}. Disable: " + (
            "; ".join(disabled) or "no other active rules"
        )
        question += (
            ". This affects every future call matching the disabled rules, "
            "not just this caller. Confirm these changes?"
        )
        return (
            [],
            [],
            review_step(
                item.call_id,
                context,
                "confirm_rule_conflict",
                question,
                ("confirm_conflict", "change_selection", "no_change"),
            ),
        )
    if choice == "change_selection":
        answers.pop("rule_conflict", None)
        context["review_answers"] = json.dumps(answers)
        return [], [], next_review(item.call_id, context)
    if choice == "confirm_conflict":
        raw = json.loads(context["conflict_snapshot"])
        if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
            raise ValueError("conflict_snapshot must contain the reviewed rules")
        if [rule_snapshot(r) for r in facts.review_rules] != raw:
            raise ValueError(
                "conflicting rules changed since the preview; choose again before confirming"
            )
        selected = RuleId(context["selected_rule_id"])
        checks: list[Precondition] = [RuleUnchanged(r) for r in facts.review_rules]
        changes: list[Effect] = [
            ChangeRuleStatus(r.rule_id, RuleLifecycleAction.DISABLE)
            for r in facts.review_rules
            if r.rule_id != selected and r.status is RuleStatus.ACTIVE
        ]
        return checks, changes, next_review(item.call_id, context)
    return [], [], followup_review(item.call_id, item.context, choice)
