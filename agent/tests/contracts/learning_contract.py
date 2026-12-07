"""`LearningWriter`: a review answer's plan is applied once, in one transaction, or not at all.
Every contract runs on the fakes and Postgres: `storage_contract.ALL_CONTRACTS` includes them."""

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from receptionist.brain.ports.storage import (
    ContactImportRow,
    EntryPoint,
    NewCall,
    NewReviewItem,
    ReviewAnswer,
)
from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.learning_plan import (
    AttachNumber,
    BlockNumber,
    CreateRule,
    DisableRule,
    Effect,
    LearningPlan,
    MarkApplied,
    NumberUnowned,
    Precondition,
    PreconditionFailed,
    ReviewOpen,
    RuleActive,
    SaveContact,
)
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from tests.contracts.stores import MakeStores, Stores

T0 = datetime(2026, 11, 16, 9, tzinfo=UTC)
NUMBER = NumberE164("+919990000777")
BLOCK = ReviewAnswer("block", None, None)


def block_rule(rule_id: str, action: RuleAction = RuleAction.DECLINE) -> Rule:
    """A number rule (Decline by default) the plans write; the manual block is not a rule."""
    return Rule(
        RuleId(rule_id),
        RuleScope.NUMBER,
        NUMBER,
        action,
        "Did you?",
        RuleStatus.ACTIVE,
        "owner",
        CallId("call-l"),
    )


async def open_review(stores: Stores) -> str:
    await stores.calls.create(
        NewCall(CallId("call-l"), NUMBER, NUMBER, None, "v1", T0, entry_point=EntryPoint.TEXT)
    )
    review_id = await stores.reviews.create(
        NewReviewItem(CallId("call-l"), "Did you?", ("block",), {"number_e164": NUMBER})
    )
    assert review_id is not None
    return review_id


def plan(
    review_id: str,
    preconditions: tuple[Precondition, ...] = (),
    effects: tuple[Effect, ...] = (),
    answer: ReviewAnswer = BLOCK,
) -> LearningPlan:
    return LearningPlan(
        review_id,
        (ReviewOpen(review_id), *preconditions),
        (*effects, MarkApplied(review_id, answer)),
    )


async def two_contacts(stores: Stores) -> tuple[ContactId, ContactId]:
    await stores.writer.upsert_contacts(
        [
            ContactImportRow("Rahul Sharma", (NumberE164("+919990000101"),), None, (), False, None),
            ContactImportRow("Asha Rao", (NumberE164("+919990000102"),), None, (), False, None),
        ]
    )
    rahul = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    asha = await stores.contacts.find_by_number(NumberE164("+919990000102"))
    assert rahul is not None and asha is not None
    return rahul.contact_id, asha.contact_id


async def number_rules(stores: Stores) -> tuple[Rule, ...]:
    return (await stores.rules.for_caller(NUMBER, None)).number_rules


async def contract_writer_rolls_back_on_precondition_failure(make: MakeStores) -> None:
    """Fails if a plan whose number now belongs to someone else writes its rule or closes
    the review before the conflict is found, or the error doesn't name the owner."""
    stores = await make()
    rahul, asha = await two_contacts(stores)
    await stores.writer.attach_number(asha, NUMBER)
    review_id = await open_review(stores)
    failing = plan(
        review_id,
        (NumberUnowned(NUMBER),),
        (CreateRule(block_rule("new-block")), AttachNumber(rahul, NUMBER)),
    )
    with pytest.raises(
        PreconditionFailed, match=re.escape(f"number {NUMBER} now belongs to Asha Rao")
    ):
        await stores.learning.apply(failing)
    assert await number_rules(stores) == ()
    item = await stores.reviews.get(review_id)
    assert (item.status, item.answer) == (ReviewStatus.OPEN, None)


async def contract_writer_rolls_back_when_an_effect_fails(make: MakeStores) -> None:
    """Fails if an effect failing midway (a contact that doesn't exist) leaves the earlier
    rule saved: the effects commit together or not at all."""
    stores = await make()
    review_id = await open_review(stores)
    failing = plan(
        review_id,
        effects=(CreateRule(block_rule("new-block")), AttachNumber(ContactId("ghost"), NUMBER)),
    )
    with pytest.raises(KeyError, match="ghost"):
        await stores.learning.apply(failing)
    assert await number_rules(stores) == ()
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.OPEN


async def contract_writer_applies_once_under_concurrency(make: MakeStores) -> None:
    """Fails if two applies of one review at once both write (two block rules) instead of
    the second returning the first's result with nothing changed."""
    stores = await make()
    review_id = await open_review(stores)
    first, second = await asyncio.gather(
        stores.learning.apply(plan(review_id, effects=(CreateRule(block_rule("one")),))),
        stores.learning.apply(plan(review_id, effects=(CreateRule(block_rule("two")),))),
    )
    assert sorted([first.already_applied, second.already_applied]) == [False, True]
    assert first.rules == second.rules
    assert [r.rule_id for r in await number_rules(stores)] == [first.rules[0].rule_id]


async def contract_writer_retry_returns_stored_result(make: MakeStores) -> None:
    """Fails if a retried apply after a lost reply errors or writes again, or the stored
    result doesn't round-trip (rules and replaced ids)."""
    stores = await make()
    review_id = await open_review(stores)
    old = block_rule("old", RuleAction.TAKE_MESSAGE)
    await stores.rules.save(old)
    new = block_rule("new")
    applied = plan(
        review_id,
        (RuleActive(old.rule_id),),
        (CreateRule(new), DisableRule(old.rule_id, new.rule_id)),
    )
    first = await stores.learning.apply(applied)
    assert (first.rules, first.replaced, first.already_applied) == ((new,), (old.rule_id,), False)
    assert await stores.learning.apply(applied) == replace(first, already_applied=True)
    item = await stores.reviews.get(review_id)
    assert (item.status, item.answer) == (ReviewStatus.APPLIED, BLOCK)
    assert [(r.rule_id, r.status) for r in await number_rules(stores)] == [
        (new.rule_id, RuleStatus.ACTIVE)
    ]


async def contract_writer_replaced_rule_must_still_be_active(make: MakeStores) -> None:
    """Fails if a plan replacing a rule the owner disabled meanwhile is applied anyway."""
    stores = await make()
    review_id = await open_review(stores)
    old = block_rule("old")
    await stores.rules.save(replace(old, status=RuleStatus.DISABLED))
    new = block_rule("new")
    with pytest.raises(PreconditionFailed, match="rule old is no longer active"):
        await stores.learning.apply(
            plan(
                review_id,
                (RuleActive(old.rule_id),),
                (CreateRule(new), DisableRule(old.rule_id, new.rule_id)),
            )
        )
    assert await number_rules(stores) == ()


async def contract_writer_refuses_review_no_longer_open(make: MakeStores) -> None:
    """Fails if a review left `answered` (by the old non-atomic path, D5) is applied."""
    stores = await make()
    review_id = await open_review(stores)
    await stores.reviews.answer(review_id, BLOCK)
    with pytest.raises(PreconditionFailed, match=f"review {review_id} is answered"):
        await stores.learning.apply(plan(review_id, effects=(CreateRule(block_rule("x")),)))
    assert await number_rules(stores) == ()


async def contract_writer_blocks_with_the_answer(make: MakeStores) -> None:
    """Fails if a block answer doesn't put the number on the manual block list, records no
    origin call, or a failing later effect leaves the block written (one transaction)."""
    stores = await make()
    review_id = await open_review(stores)
    failing = plan(
        review_id,
        effects=(BlockNumber(NUMBER, CallId("call-l")), AttachNumber(ContactId("ghost"), NUMBER)),
    )
    with pytest.raises(KeyError, match="ghost"):
        await stores.learning.apply(failing)
    assert await stores.blocks.all() == ()
    await stores.learning.apply(plan(review_id, effects=(BlockNumber(NUMBER, CallId("call-l")),)))
    (blocked,) = await stores.blocks.all()
    assert (blocked.number_e164, blocked.origin_call_id) == (NUMBER, CallId("call-l"))
    assert await number_rules(stores) == ()


async def contract_writer_save_contact_requires_explicit_effect_and_is_idempotent(
    make: MakeStores,
) -> None:
    """Fails if an explicit save-contact answer does not save exactly one contact on retry."""
    stores = await make()
    review_id = await open_review(stores)
    answer = ReviewAnswer("save_contact", None, None)
    save = plan(review_id, (NumberUnowned(NUMBER),), (SaveContact("Vikram Mehta", NUMBER),), answer)
    await stores.learning.apply(save)
    retry = await stores.learning.apply(save)
    assert retry.already_applied
    contact = await stores.contacts.find_by_number(NUMBER)
    assert contact is not None and contact.display_name == "Vikram Mehta"
    assert len(await stores.contacts.find_by_name("Vikram Mehta", limit=10)) == 1


async def contract_writer_save_contact_rolls_back_with_later_failure(make: MakeStores) -> None:
    """Fails if a later effect failure leaves a new contact or attached number behind."""
    stores = await make()
    review_id = await open_review(stores)
    save = plan(
        review_id,
        (NumberUnowned(NUMBER),),
        (
            SaveContact("Vikram Mehta", NUMBER),
            AttachNumber(ContactId("missing"), NumberE164("+919990000778")),
        ),
        ReviewAnswer("save_contact", None, None),
    )
    with pytest.raises(KeyError, match="missing"):
        await stores.learning.apply(save)
    assert await stores.contacts.find_by_number(NUMBER) is None
    assert await stores.contacts.find_by_name("Vikram Mehta", limit=10) == []
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.OPEN


async def contract_followup_review_rolls_back_and_retries_atomically(make: MakeStores) -> None:
    """Fails if a failed answer leaks its follow-up or consumes its dedupe key on retry."""
    from receptionist.core.review_flow import CreateReview

    stores = await make()
    review_id = await open_review(stores)
    followup = CreateReview(
        CallId("call-l"),
        "Block this number?",
        ("block", "keep_unblocked"),
        {"number_e164": NUMBER},
        "call-l:block_false_emergency",
    )
    with pytest.raises(KeyError, match="ghost"):
        await stores.learning.apply(
            plan(
                review_id,
                effects=(
                    followup,
                    AttachNumber(ContactId("ghost"), NUMBER),
                ),
            )
        )
    assert [r.review_id for r in await stores.reviews.list_open()] == [review_id]
    assert (await stores.reviews.get(review_id)).answer is None
    successful = plan(review_id, effects=(followup,))
    await stores.learning.apply(successful)
    assert (await stores.learning.apply(successful)).already_applied
    [created] = await stores.reviews.list_open()
    assert created.question == followup.question
