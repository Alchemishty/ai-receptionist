"""The approved per-call review contract, shared by real Postgres and in-memory storage."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.learning import LearningService
from receptionist.brain.llm_schemas import ParsedRule
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import EntryPoint, NewCall, NewReviewItem, ReviewAnswer
from receptionist.brain.review_sequences import ReviewSequences
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, NumberE164, RuleId
from receptionist.core.learning_plan import PreconditionFailed
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from receptionist.core.review_flow import next_review
from tests.contracts.stores import MakeStores, Stores

T0 = datetime(2026, 11, 19, tzinfo=UTC)

NUMBER = NumberE164("+919494645123")
CALL = CallId("structured-review")


def service(stores: Stores, custom: bool = False) -> LearningService:
    model = (
        FakeChatModel(
            structured={
                ModelRole.RULE_PARSER: [
                    ParsedRule(
                        scope=RuleScope.NUMBER,
                        target=NUMBER,
                        action=RuleAction.TAKE_MESSAGE,
                        summary="Take a message from this number",
                        unsupported=None,
                    )
                ]
            }
        )
        if custom
        else FakeChatModel()
    )
    return LearningService(
        stores.reviews,
        stores.rules,
        stores.contacts,
        stores.learning,
        model,
        TimeoutConfig(),
        RecordingTracer(),
    )


async def create(stores: Stores, context: dict[str, str]) -> str:
    await stores.calls.create(NewCall(CALL, NUMBER, NUMBER, None, "v1", T0, EntryPoint.TEXT))
    step = next_review(CALL, {"number_e164": NUMBER, **context})
    assert step is not None
    review_id = await stores.reviews.create(
        NewReviewItem(
            CALL,
            step.question,
            step.options,
            step.context,
            step.dedupe_key,
        )
    )
    assert review_id is not None
    return review_id


async def answer(stores: Stores, stage: str, choice: str, custom: bool = False) -> None:
    [item] = await stores.reviews.list_open()
    assert item.context["review_stage"] == stage
    await service(stores, custom).apply_answer(
        item.review_id,
        ReviewAnswer(
            choice,
            "Take a message from this number" if custom else None,
            None,
        ),
    )


async def contract_all_review_facts_precede_actions(make: MakeStores) -> None:
    """Fails if parallel risk/company reviews bypass identity or infer number/company rules."""
    stores = await make()
    await create(
        stores,
        {
            "emergency_question": "Emergency?",
            "risk_question": "Flagged: changed story.",
            "identity_question": "Really Adesh?",
            "caller_name": "Adesh Singh",
            "prior_contact_question": "Did you contact Bank?",
            "org_name": "Bank",
        },
    )
    await answer(stores, "emergency_check", "no_change")
    await answer(stores, "risk_flagged", "risk_yes")
    assert await stores.blocks.all() == ()
    await answer(stores, "block_suspicious", "keep_unblocked")
    await answer(stores, "identity_check", "identity_confirmed")
    await answer(stores, "prior_contact", "prior_no")
    await answer(stores, "block_false_prior_contact", "keep_unblocked")
    assert await stores.contacts.find_by_number(NUMBER) is None
    assert (await stores.rules.for_caller(NUMBER, None)).number_rules == ()
    await answer(stores, "new_number_personal", "no_change")
    await answer(stores, "number_handling", "take_message")
    assert await stores.rules.for_target(RuleScope.WORD, "bank") == ()
    await answer(stores, "company_handling", "decline_company")
    assert await stores.reviews.list_open() == []
    assert len(await stores.rules.for_target(RuleScope.NUMBER, NUMBER)) == 1
    assert len(await stores.rules.for_target(RuleScope.WORD, "bank")) == 1


async def contract_custom_proposal_persists_until_explicit_confirmation(make: MakeStores) -> None:
    """Fails if refresh loses Confirm/Discard, advances early, or activates before confirmation."""
    stores = await make()
    await create(stores, {"org_name": "Bank"})
    await answer(stores, "number_handling", "custom", custom=True)
    [pending] = await stores.reviews.list_open()
    assert pending.context["review_stage"].startswith("confirm_proposed_rule:")
    rule_id = RuleId(pending.context["pending_rule_id"])
    assert (await stores.rules.get(rule_id)).status is RuleStatus.PROPOSED
    sequences = ReviewSequences(stores.calls, stores.reviews, stores.learning, stores.rules)
    assert not await sequences.convert_call(CALL)
    [reopened] = await stores.reviews.list_open()
    assert reopened == pending
    await answer(stores, pending.context["review_stage"], "confirm_rule")
    assert (await stores.rules.get(rule_id)).status is RuleStatus.ACTIVE
    await answer(stores, "company_handling", "no_change")
    assert await stores.reviews.list_open() == []


async def contract_custom_discard_keeps_routing_unchanged(make: MakeStores) -> None:
    """Fails if discarding a proposal activates a rule or finishes unrelated feedback."""
    stores = await make()
    await create(stores, {"org_name": "Bank"})
    await answer(stores, "number_handling", "custom", custom=True)
    [pending] = await stores.reviews.list_open()
    await answer(stores, pending.context["review_stage"], "discard_rule")
    assert (
        await stores.rules.get(RuleId(pending.context["pending_rule_id"]))
    ).status is RuleStatus.DISABLED
    await answer(stores, "company_handling", "no_change")


async def _conflict(stores: Stores, skip_handling: bool = True) -> tuple[Rule, Rule]:
    rules = tuple(
        Rule(
            RuleId(name),
            RuleScope.WORD,
            word,
            action,
            instruction,
            RuleStatus.ACTIVE,
            "owner",
            None,
        )
        for name, word, action, instruction in (
            ("a", "bank", RuleAction.ALWAYS_RING, "Always ring for banks"),
            ("b", "loan", RuleAction.DECLINE, "Decline loan calls"),
        )
    )
    for rule in rules:
        await stores.rules.save(rule)
    await create(
        stores,
        {
            "conflicting_rules": "a,b",
            "review_answers": json.dumps({"number_handling": "no_change"} if skip_handling else {}),
        },
    )
    return rules[0], rules[1]


async def contract_conflict_preview_never_disables_before_confirmation(make: MakeStores) -> None:
    """Fails if choosing a winner changes routing before the effects are shown and confirmed."""
    stores = await make()
    winner, loser = await _conflict(stores)
    await answer(stores, "rule_conflict", "prefer_rule:a")
    [preview] = await stores.reviews.list_open()
    assert winner.instruction in preview.question and loser.instruction in preview.question
    assert "every future call" in preview.question
    assert (await stores.rules.get(loser.rule_id)).status is RuleStatus.ACTIVE
    await answer(stores, "confirm_rule_conflict", "confirm_conflict")
    assert (await stores.rules.get(winner.rule_id)).status is RuleStatus.ACTIVE
    assert (await stores.rules.get(loser.rule_id)).status is RuleStatus.DISABLED
    assert await stores.reviews.list_open() == []


async def contract_conflict_changed_after_preview_cannot_be_confirmed(make: MakeStores) -> None:
    """Fails if a stale confirmation disables a rule whose definition changed after preview."""
    stores = await make()
    _, loser = await _conflict(stores)
    await answer(stores, "rule_conflict", "prefer_rule:a")
    await stores.rules.save(replace(loser, instruction="Updated rule"))
    with pytest.raises(ValueError, match="changed since the preview"):
        await answer(stores, "confirm_rule_conflict", "confirm_conflict")
    assert (await stores.rules.get(loser.rule_id)).status is RuleStatus.ACTIVE
    await answer(stores, "confirm_rule_conflict", "change_selection")
    await answer(stores, "rule_conflict", "prefer_rule:b")


async def contract_legacy_conversion_preserves_answers_and_effects(make: MakeStores) -> None:
    """Fails if old answers are replayed, lost, or asked again, or conversion duplicates steps."""
    stores = await make()
    await stores.calls.create(NewCall(CALL, NUMBER, NUMBER, None, "v1", T0, EntryPoint.TEXT))
    context = {"number_e164": NUMBER, "caller_name": "Adesh Singh"}
    for stage, question, options, recorded in (
        (
            "emergency_check",
            "Real emergency?",
            ("severity_none", "severity_extreme"),
            "severity_none",
        ),
        (
            "identity_check",
            "Really Adesh?",
            ("identity_confirmed", "identity_incorrect"),
            "identity_confirmed",
        ),
        (
            "new_number_personal",
            "Save Adesh?",
            ("save_contact", "add_to_contact", "no_change"),
            None,
        ),
    ):
        review_id = await stores.reviews.create(
            NewReviewItem(CALL, question, options, context, f"{CALL}:{stage}")
        )
        assert review_id is not None
        if recorded:
            await service(stores).apply_answer(review_id, ReviewAnswer(recorded, None, None))
    before = {i.review_id: i for i in await stores.reviews.for_call(CALL) if i.answer}
    sequences = ReviewSequences(stores.calls, stores.reviews, stores.learning, stores.rules)
    converted = await asyncio.gather(sequences.convert_call(CALL), sequences.convert_call(CALL))
    assert sum(converted) == 1
    for review_id, original in before.items():
        assert await stores.reviews.get(review_id) == original
    [current] = await stores.reviews.list_open()
    assert current.context["review_stage"] == "block_false_emergency"
    assert await stores.blocks.all() == ()
    await answer(stores, "block_false_emergency", "keep_unblocked")
    await answer(stores, "new_number_personal", "no_change")
    assert await stores.contacts.find_by_number(NUMBER) is None
    # A late legacy worker must not resurrect old decisions or leak closed-card labels.
    await stores.reviews.create(
        NewReviewItem(
            CALL,
            "Flagged: changed story",
            ("block", "no_change"),
            context,
            f"{CALL}:risk_flagged",
        )
    )
    assert await sequences.convert_call(CALL)
    [current] = await stores.reviews.list_open()
    assert current.context["review_stage"] == "risk_flagged"
    assert "review_closed_reason" not in current.context
    await answer(stores, "risk_flagged", "risk_no")
    await answer(stores, "number_handling", "no_change")
    for review_id, original in before.items():
        assert await stores.reviews.get(review_id) == original


async def contract_block_closes_other_questions_and_rejects_stale_answers(make: MakeStores) -> None:
    """Fails if blocking leaves an independently created save question usable in another tab."""
    stores = await make()
    root = await create(stores, {"emergency_question": "Emergency?"})
    stale = await stores.reviews.create(
        NewReviewItem(
            CALL, "Save?", ("save_contact",), {"number_e164": NUMBER, "caller_name": "Adesh"}
        )
    )
    assert stale is not None
    await service(stores).apply_answer(root, ReviewAnswer("severity_none", None, None))
    pending = [i for i in await stores.reviews.list_open() if i.review_id != stale]
    assert len(pending) == 1
    await service(stores).apply_answer(pending[0].review_id, ReviewAnswer("block", None, None))
    assert (await stores.reviews.get(stale)).status is ReviewStatus.DISMISSED
    assert await stores.reviews.list_open() == []
    with pytest.raises(PreconditionFailed):
        await service(stores).apply_answer(stale, ReviewAnswer("save_contact", None, None))
    assert await stores.contacts.find_by_number(NUMBER) is None


async def contract_unoffered_actions_rejected_on_every_review_type(make: MakeStores) -> None:
    """Fails if an acknowledgement-only or legacy review accepts a hidden action."""
    stores = await make()
    await stores.calls.create(NewCall(CALL, NUMBER, NUMBER, None, "v1", T0, EntryPoint.TEXT))
    review_id = await stores.reviews.create(
        NewReviewItem(CALL, "Summary unavailable", ("no_change",), {"number_e164": NUMBER})
    )
    assert review_id is not None
    with pytest.raises(ValueError, match="not offered"):
        await service(stores).apply_answer(review_id, ReviewAnswer("block", None, None))
    assert await stores.blocks.all() == ()


async def contract_conversion_recovers_an_old_lost_custom_confirmation(make: MakeStores) -> None:
    """Fails if an already answered legacy custom review loses its still-proposed rule."""
    stores = await make()
    await stores.calls.create(NewCall(CALL, NUMBER, NUMBER, None, "v1", T0, EntryPoint.TEXT))
    review_id = await stores.reviews.create(
        NewReviewItem(
            CALL,
            "Flagged: suspicious",
            ("custom",),
            {"number_e164": NUMBER},
            f"{CALL}:risk_flagged",
        )
    )
    assert review_id is not None
    result = await service(stores, custom=True).apply_answer(
        review_id,
        ReviewAnswer("custom", "Take a message from this number", None),
    )
    original = await stores.reviews.get(review_id)
    sequences = ReviewSequences(stores.calls, stores.reviews, stores.learning, stores.rules)
    assert await sequences.convert_call(CALL)
    [pending] = await stores.reviews.list_open()
    assert pending.context["pending_rule_id"] == result.rules[0].rule_id
    assert await stores.reviews.get(review_id) == original
    assert not await sequences.convert_call(CALL)
    await answer(stores, pending.context["review_stage"], "discard_rule")
    assert (await stores.rules.get(result.rules[0].rule_id)).status is RuleStatus.DISABLED


async def contract_conflict_rule_change_between_planning_and_commit_is_rejected(
    make: MakeStores,
) -> None:
    """Fails if a rule edited during confirmation passes an unlocked stale precondition."""
    from receptionist.core.learning_plan import LearningFacts, plan_answer

    stores = await make()
    winner, loser = await _conflict(stores)
    await answer(stores, "rule_conflict", "prefer_rule:a")
    [preview] = await stores.reviews.list_open()
    plan = plan_answer(
        preview,
        ReviewAnswer("confirm_conflict", None, None),
        LearningFacts(None, (), (winner, loser)),
        None,
        lambda: RuleId("unused"),
    )
    await stores.rules.save(replace(loser, instruction="Changed concurrently"))
    with pytest.raises(PreconditionFailed, match="changed since"):
        await stores.learning.apply(plan)
    assert (await stores.rules.get(winner.rule_id)).status is RuleStatus.ACTIVE
    assert (await stores.rules.get(loser.rule_id)).status is RuleStatus.ACTIVE
    assert (await stores.reviews.get(preview.review_id)).status is ReviewStatus.OPEN


async def contract_changed_proposal_requires_a_fresh_confirmation(make: MakeStores) -> None:
    """Fails if confirming an old preview activates an edited proposal without showing it."""
    stores = await make()
    await create(stores, {})
    await answer(stores, "number_handling", "custom", custom=True)
    [pending] = await stores.reviews.list_open()
    rule = await stores.rules.get(RuleId(pending.context["pending_rule_id"]))
    await stores.rules.save(
        replace(rule, instruction="A different proposal", action=RuleAction.DECLINE)
    )
    await answer(stores, pending.context["review_stage"], "confirm_rule")
    assert (await stores.rules.get(rule.rule_id)).status is RuleStatus.PROPOSED
    [updated] = await stores.reviews.list_open()
    assert "proposal changed" in updated.question
    assert "A different proposal" in updated.question and "Decline" in updated.question
    await answer(stores, updated.context["review_stage"], "confirm_rule")
    assert (await stores.rules.get(rule.rule_id)).status is RuleStatus.ACTIVE


async def contract_custom_confirmation_does_not_hide_later_conflicting_rules(
    make: MakeStores,
) -> None:
    """Fails if a resolved proposal id leaks into later conflict reads and prevents selection."""
    stores = await make()
    winner, loser = await _conflict(stores, skip_handling=False)
    await answer(stores, "number_handling", "custom", custom=True)
    [pending] = await stores.reviews.list_open()
    await answer(stores, pending.context["review_stage"], "confirm_rule")
    await answer(stores, "rule_conflict", "prefer_rule:a")
    await answer(stores, "confirm_rule_conflict", "confirm_conflict")
    assert (await stores.rules.get(winner.rule_id)).status is RuleStatus.ACTIVE
    assert (await stores.rules.get(loser.rule_id)).status is RuleStatus.DISABLED
