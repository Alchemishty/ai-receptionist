import asyncio
import re
from dataclasses import replace

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.learning import LearningService
from receptionist.brain.llm_schemas import ParsedRule
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import (
    ContactImportRow,
    EntryPoint,
    MemoryUpdate,
    NewCall,
    NewReviewItem,
    ReviewAnswer,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.learning_plan import (
    ApplyResult,
    LearningPlan,
    PreconditionFailed,
)
from receptionist.core.lifecycles import ReviewAction, ReviewStatus, RuleLifecycleAction
from receptionist.core.models import Resolution, Rule, RuleAction, RuleScope, RuleStatus
from tests.brain.test_post_call import T0

NUMBER = NumberE164("+919990000777")


async def review(stores: InMemoryStores, options: tuple[str, ...]) -> str:
    call_id = CallId("call-a")
    await stores.calls.create(
        NewCall(call_id, NUMBER, NUMBER, None, "v1", T0, entry_point=EntryPoint.TEXT)
    )
    await stores.memory.record_call(
        call_id, MemoryUpdate(NUMBER, "Ravi", "Acme Finance", Resolution.MESSAGE_SAVED)
    )
    return await stores.reviews.create(
        NewReviewItem(
            call_id,
            "Acme Finance says you contacted them. Did you?",
            options,
            {"number_e164": NUMBER, "org_name": "Acme Finance"},
        )
    )


def service(stores: InMemoryStores, model: FakeChatModel | None = None) -> LearningService:
    return LearningService(
        stores.reviews,
        stores.rules,
        stores.contacts,
        stores.learning,
        model or FakeChatModel(),
        TimeoutConfig(),
        RecordingTracer(),
    )


def parsed(
    scope: RuleScope,
    target: str,
    action: RuleAction,
    summary: str = "x",
    unsupported: str | None = None,
) -> ParsedRule:
    return ParsedRule(
        scope=scope, target=target, action=action, summary=summary, unsupported=unsupported
    )


async def test_block_answer_blocks_number_and_declines_company() -> None:
    """Fails if the owner's 'block + decline Acme' answer doesn't put the number on the
    manual block list and add a Decline word rule on the company's name."""
    stores = in_memory_stores()
    review_id = await review(stores, ("always_ring", "take_message", "block+decline_company"))
    result = await service(stores).apply_answer(
        review_id, ReviewAnswer("block+decline_company", None, None)
    )
    assert [(r.scope, r.target, r.action, r.status) for r in result.rules] == [
        (RuleScope.WORD, "acme finance", RuleAction.DECLINE, RuleStatus.ACTIVE)
    ]
    assert [b.number_e164 for b in await stores.blocks.all()] == [NUMBER]
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.APPLIED


async def test_always_ring_company_and_number_choice() -> None:
    """Fails if "Always ring me" for the company and the number doesn't create both rules
    (a word rule on the company's name and a number rule)."""
    stores = in_memory_stores()
    review_id = await review(
        stores, ("always_ring_company+always_ring", "always_ring_company", "always_ring")
    )
    result = await service(stores).apply_answer(
        review_id, ReviewAnswer("always_ring_company+always_ring", None, None)
    )
    assert {(r.scope, r.target, r.action) for r in result.rules} == {
        (RuleScope.WORD, "acme finance", RuleAction.ALWAYS_RING),
        (RuleScope.NUMBER, NUMBER, RuleAction.ALWAYS_RING),
    }


async def test_parsed_word_rule_is_stored_as_whole_words() -> None:
    """Fails if a parsed company rule keeps the owner's case and punctuation, so two
    spellings of one company become two rules that look different."""
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [
                parsed(RuleScope.WORD, "HDFC Bank!", RuleAction.DECLINE),
                parsed(RuleScope.WORD, "hdfc   bank", RuleAction.TAKE_MESSAGE),
            ]
        }
    )
    learning = service(in_memory_stores(), model)
    first = await learning.propose_from_text("decline HDFC Bank!")
    second = await learning.propose_from_text("take messages from hdfc bank")
    assert first.target == second.target == "hdfc bank"


async def test_unknown_choice_rejected() -> None:
    """Fails if a typo in an answer is silently treated as 'no change'."""
    stores = in_memory_stores()
    review_id = await review(stores, ("block",))
    with pytest.raises(ValueError, match="blok"):
        await service(stores).apply_answer(review_id, ReviewAnswer("blok", None, None))


async def test_add_to_contact_attaches_number() -> None:
    """Fails if 'it was Rahul from a new number' doesn't make the number recognised next time."""
    stores = in_memory_stores()
    await stores.contacts.upsert_contacts(
        [ContactImportRow("Rahul Sharma", (NumberE164("+919990000101"),), None, (), False, None)]
    )
    rahul = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert rahul is not None
    review_id = await review(stores, ("add_to_contact",))
    await service(stores).apply_answer(
        review_id, ReviewAnswer("add_to_contact", None, rahul.contact_id)
    )
    found = await stores.contacts.find_by_number(NUMBER)
    assert found is not None and found.contact_id == rahul.contact_id


async def test_add_to_contact_requires_contact() -> None:
    """Fails if 'add to contact' without a chosen contact silently does nothing."""
    stores = in_memory_stores()
    review_id = await review(stores, ("add_to_contact",))
    with pytest.raises(ValueError, match="contact_id"):
        await service(stores).apply_answer(review_id, ReviewAnswer("add_to_contact", None, None))


async def test_free_text_rule_is_proposed_not_active() -> None:
    """Fails if a parsed natural-language rule activates before the owner confirms it."""
    stores = in_memory_stores()
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [
                parsed(RuleScope.WORD, "loan offer", RuleAction.DECLINE, "Decline loan offers")
            ]
        }
    )
    rule = await service(stores, model).propose_from_text("decline anyone with a loan offer")
    assert rule.status is RuleStatus.PROPOSED
    assert (await stores.rules.for_caller(None, None)).word_rules == ()


async def test_custom_answer_creates_proposed_rule() -> None:
    """Fails if a custom instruction on a review bypasses owner confirmation."""
    stores = in_memory_stores()
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [
                parsed(RuleScope.NUMBER, NUMBER, RuleAction.TAKE_MESSAGE, "Always take a message")
            ]
        }
    )
    review_id = await review(stores, ("custom",))
    rules = list(
        (
            await service(stores, model).apply_answer(
                review_id, ReviewAnswer("custom", "just take a message from them", None)
            )
        ).rules
    )
    assert [r.status for r in rules] == [RuleStatus.PROPOSED]


async def test_failed_custom_parse_leaves_review_open_and_saves_nothing() -> None:
    """Fails if a half-applied answer hides the review or keeps the block (I9)."""
    from receptionist.brain.ports.models import ModelTimeout

    stores = in_memory_stores()
    model = FakeChatModel(structured={ModelRole.RULE_PARSER: [ModelTimeout("slow")]})
    review_id = await review(stores, ("block+custom",))
    with pytest.raises(ModelTimeout):
        await service(stores, model).apply_answer(
            review_id, ReviewAnswer("block+custom", "and tell them to email", None)
        )
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.OPEN
    assert await stores.blocks.all() == ()


async def test_number_rule_target_normalised() -> None:
    """Fails if a parsed number rule is saved in a form lookups never match (I9)."""
    stores = in_memory_stores()
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [parsed(RuleScope.NUMBER, "98765 43210", RuleAction.DECLINE)]
        }
    )
    rule = await service(stores, model).propose_from_text("decline 98765 43210")
    assert rule.target == "+919876543210"


async def test_contact_rule_target_resolved_to_contact_id() -> None:
    """Fails if a contact rule targets a name instead of the contact it means (I9)."""
    stores = in_memory_stores()
    await stores.contacts.upsert_contacts(
        [ContactImportRow("Mom", (NumberE164("+919990000001"),), "mother", (), True, None)]
    )
    mom = await stores.contacts.find_by_number(NumberE164("+919990000001"))
    assert mom is not None
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [parsed(RuleScope.CONTACT, "Mom", RuleAction.ALWAYS_RING)]
        }
    )
    rule = await service(stores, model).propose_from_text("always ring me for Mom")
    assert rule.target == mom.contact_id


@pytest.mark.parametrize(
    "rule_parse",
    [
        parsed(RuleScope.CONTACT, "Nobody Known", RuleAction.DECLINE),
        parsed(RuleScope.NUMBER, "call me maybe", RuleAction.DECLINE),
        parsed(RuleScope.WORD, "?!", RuleAction.DECLINE),
    ],
    ids=["unknown_contact", "bad_number", "no_word"],
)
async def test_unresolvable_rule_targets_rejected(rule_parse: ParsedRule) -> None:
    """Fails if the owner can confirm a rule that will silently never apply (I9)."""
    stores = in_memory_stores()
    model = FakeChatModel(structured={ModelRole.RULE_PARSER: [rule_parse]})
    with pytest.raises(ValueError, match="rephrase"):
        await service(stores, model).propose_from_text("some rule")


async def test_unsupported_instruction_is_refused_with_the_reason() -> None:
    """Fails if an instruction that can't be one targeted rule (a block, a category, no
    single target) is saved as a rule instead of refused with the parser's reason."""
    stores = in_memory_stores()
    reason = "Blocking is the Block button, not a rule."
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [
                parsed(RuleScope.NUMBER, NUMBER, RuleAction.DECLINE, "Block", unsupported=reason)
            ]
        }
    )
    with pytest.raises(ValueError, match="Block button"):
        await service(stores, model).propose_from_text("block +919990000777")
    assert stores.rules.all_rules() == ()


async def test_false_emergency_rate() -> None:
    """Fails if the owner's emergency answers don't feed the false-emergency rate, or "no,
    block this number" doesn't block the number (spec §7.7)."""
    stores = in_memory_stores()
    options = ("emergency_yes", "emergency_no_block", "no_change")
    yes = await review(stores, options)
    no = await stores.reviews.create(
        NewReviewItem(
            CallId("call-a"), "Was it really an emergency?", options, {"number_e164": NUMBER}
        )
    )
    assert no is not None
    learning = service(stores)
    assert (await learning.apply_answer(yes, ReviewAnswer("emergency_yes", None, None))).rules == ()
    await learning.apply_answer(no, ReviewAnswer("emergency_no_block", None, None))
    assert [b.number_e164 for b in await stores.blocks.all()] == [NUMBER]
    assert await stores.reviews.false_emergency_rate() == (1, 2)


# --- atomic application (small-fixes Task 1) -----------------------------------------------


async def rahul_and_asha(stores: InMemoryStores) -> tuple[ContactId, ContactId]:
    await stores.contacts.upsert_contacts(
        [
            ContactImportRow("Rahul Sharma", (NumberE164("+919990000101"),), None, (), False, None),
            ContactImportRow("Asha Rao", (NumberE164("+919990000102"),), None, (), False, None),
        ]
    )
    rahul = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    asha = await stores.contacts.find_by_number(NumberE164("+919990000102"))
    assert rahul is not None and asha is not None
    return rahul.contact_id, asha.contact_id


async def test_number_owned_elsewhere_fails_before_any_write() -> None:
    """Fails if "add to Rahul" for a number Asha already has saves the answer's rules or
    closes the review before the conflict is found (the data-contract FAIL)."""
    stores = in_memory_stores()
    rahul, asha = await rahul_and_asha(stores)
    await stores.contacts.attach_number(asha, NUMBER)
    review_id = await review(stores, ("decline+add_to_contact",))
    with pytest.raises(
        PreconditionFailed, match=re.escape(f"number {NUMBER} now belongs to Asha Rao")
    ):
        await service(stores).apply_answer(
            review_id, ReviewAnswer("decline+add_to_contact", None, rahul)
        )
    assert (await stores.rules.for_caller(NUMBER, None)).number_rules == ()
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.OPEN
    owner = await stores.contacts.find_by_number(NUMBER)
    assert owner is not None and owner.contact_id == asha


async def test_fact_changed_between_read_and_apply() -> None:
    """Fails if a number attached by another writer after the facts were read is
    overwritten or half-applied instead of refusing the whole answer."""
    stores = in_memory_stores()
    rahul, asha = await rahul_and_asha(stores)
    review_id = await review(stores, ("decline+add_to_contact",))
    real_apply = stores.learning.apply

    async def attach_first(plan: LearningPlan) -> ApplyResult:
        await stores.contacts.attach_number(asha, NUMBER)  # another writer, after the read
        return await real_apply(plan)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stores.learning, "apply", attach_first)
        with pytest.raises(PreconditionFailed, match="now belongs to Asha Rao"):
            await service(stores).apply_answer(
                review_id, ReviewAnswer("decline+add_to_contact", None, rahul)
            )
    assert (await stores.rules.for_caller(NUMBER, None)).number_rules == ()
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.OPEN


async def test_concurrent_answers_apply_once() -> None:
    """Fails if the same review answered from two places at once applies twice (two
    decline rules) instead of the second getting "already answered" and changing nothing."""
    stores = in_memory_stores()
    review_id = await review(stores, ("decline",))
    learning = service(stores)
    first, second = await asyncio.gather(
        learning.apply_answer(review_id, ReviewAnswer("decline", None, None)),
        learning.apply_answer(review_id, ReviewAnswer("decline", None, None)),
    )
    assert sorted([first.already_applied, second.already_applied]) == [False, True]
    assert first.rules == second.rules
    assert len((await stores.rules.for_caller(NUMBER, None)).number_rules) == 1


async def test_retry_after_lost_ack_returns_same_result() -> None:
    """Fails if retrying an answer whose reply was lost errors or writes a second rule,
    instead of returning the stored result."""
    stores = in_memory_stores()
    review_id = await review(stores, ("decline",))
    learning = service(stores)
    first = await learning.apply_answer(review_id, ReviewAnswer("decline", None, None))
    retry = await learning.apply_answer(review_id, ReviewAnswer("decline", None, None))
    assert retry == replace(first, already_applied=True)
    assert len((await stores.rules.for_caller(NUMBER, None)).number_rules) == 1


async def test_latest_answer_replaces_rule_for_target() -> None:
    """Fails if "always ring" for a number an earlier answer declined leaves the decline
    active, or forgets what replaced it (Review Focus 4)."""
    stores = in_memory_stores()
    learning = service(stores)
    declined = await learning.apply_answer(
        await review(stores, ("decline",)), ReviewAnswer("decline", None, None)
    )
    second = await stores.reviews.create(
        NewReviewItem(
            CallId("call-a"), "Put them through?", ("always_ring",), {"number_e164": NUMBER}
        )
    )
    assert second is not None
    allowed = await learning.apply_answer(second, ReviewAnswer("always_ring", None, None))
    [decline] = declined.rules
    [always] = allowed.rules
    assert allowed.replaced == (decline.rule_id,)
    [active] = (await stores.rules.for_caller(NUMBER, None)).number_rules
    assert active.rule_id == always.rule_id
    assert stores.learning.replaced_by[decline.rule_id] == always.rule_id
    assert {r.rule_id: r.status for r in stores.rules.all_rules()} == {
        decline.rule_id: RuleStatus.DISABLED,
        always.rule_id: RuleStatus.ACTIVE,
    }


async def test_statuses_go_through_lifecycle() -> None:
    """Fails if a rule or review status is written directly instead of through the
    lifecycle functions (enforcement/state-and-events.md)."""
    import receptionist.adapters.fakes.storage as fake_storage
    import receptionist.core.learning_plan as learning_plan
    from receptionist.core import lifecycles

    calls: list[tuple[str, str, str]] = []

    def recording_rule(status, action, actor):  # type: ignore[no-untyped-def]
        calls.append(("rule", status, action))
        return lifecycles.rule_transition(status, action, actor)

    def recording_review(status, action):  # type: ignore[no-untyped-def]
        calls.append(("review", status, action))
        return lifecycles.review_transition(status, action)

    stores = in_memory_stores()
    learning = service(stores)
    await learning.apply_answer(
        await review(stores, ("decline",)), ReviewAnswer("decline", None, None)
    )
    second = await stores.reviews.create(
        NewReviewItem(CallId("call-a"), "Again?", ("always_ring",), {"number_e164": NUMBER})
    )
    assert second is not None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(learning_plan, "rule_transition", recording_rule)
        patch.setattr(fake_storage, "rule_transition", recording_rule)
        patch.setattr(fake_storage, "review_transition", recording_review)
        await learning.apply_answer(second, ReviewAnswer("always_ring", None, None))
    assert calls == [
        ("rule", RuleStatus.PROPOSED, RuleLifecycleAction.ACTIVATE),
        ("rule", RuleStatus.ACTIVE, RuleLifecycleAction.DISABLE),
        ("review", ReviewStatus.OPEN, ReviewAction.ANSWER),
        ("review", ReviewStatus.ANSWERED, ReviewAction.APPLY),
    ]


async def test_differing_second_answer_reports_already_answered() -> None:
    """Fails if a second answer with a different choice to an applied review is planned
    against the changed facts instead of returning the first result as already answered
    (Review Focus 1)."""
    stores = in_memory_stores()
    review_id = await review(stores, ("decline", "always_ring"))
    learning = service(stores)
    first = await learning.apply_answer(review_id, ReviewAnswer("decline", None, None))
    second = await learning.apply_answer(review_id, ReviewAnswer("always_ring", None, None))
    assert second == replace(first, already_applied=True)


# --- edits as proposed replacements (Plan 3c Task 4) ----------------------------------------


def _parser(summary: str) -> FakeChatModel:
    return FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [
                parsed(RuleScope.WORD, "loan offer", RuleAction.TAKE_MESSAGE, summary)
            ]
        }
    )


async def test_edit_is_a_proposed_replacement_keeping_the_origin_call() -> None:
    """Fails if an edit changes the active rule before Confirm (A7), or the replacement loses
    the call the rule came from (its link in Rules & Memory)."""
    stores = in_memory_stores()
    old = Rule(
        RuleId("old"),
        RuleScope.WORD,
        "loan offer",
        RuleAction.DECLINE,
        "Decline loan offers",
        RuleStatus.ACTIVE,
        "owner",
        CallId("call-a"),
    )
    await stores.rules.save(old)
    replacement = await service(
        stores, _parser("Take messages about loan offers")
    ).propose_replacement(RuleId("old"), "take messages about loan offers instead")
    assert (replacement.status, replacement.origin_call_id) == (RuleStatus.PROPOSED, "call-a")
    assert stores.rules.replaces[replacement.rule_id] == "old"
    assert (await stores.rules.for_caller(None, None)).word_rules == (old,)


async def test_edit_of_unknown_rule_fails_before_the_model_call() -> None:
    """Fails if editing a deleted rule spends a model call or saves an orphan replacement."""
    stores = in_memory_stores()
    model = _parser("unused")
    with pytest.raises(KeyError, match="ghost"):
        await service(stores, model).propose_replacement(RuleId("ghost"), "anything")
    assert model.structured_calls == []


async def test_landlord_instruction_becomes_a_word_rule() -> None:
    """Regression (Swiggy call): "take a message when the landlord calls" must keep its
    condition as the word "landlord", never become a rule for every caller (owner,
    2026-11-18: landlord is a word rule)."""
    stores = in_memory_stores()
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [
                parsed(
                    RuleScope.WORD,
                    "landlord",
                    RuleAction.TAKE_MESSAGE,
                    "Take a message when the landlord calls.",
                )
            ]
        }
    )
    proposed = await service(stores, model).propose_from_text(
        "Take a message when the landlord calls."
    )
    assert (proposed.scope, proposed.target) == (RuleScope.WORD, "landlord")
    assert proposed.status is RuleStatus.PROPOSED
    assert model.structured_calls[0].prompt_version == "parse_rule_v5"


async def test_rechecking_same_instruction_reuses_proposal_and_active_rule() -> None:
    """Fails if revisiting onboarding creates a second pending copy of an existing rule."""
    stores = in_memory_stores()
    model = FakeChatModel(
        structured={
            ModelRole.RULE_PARSER: [
                parsed(RuleScope.WORD, "hospital", RuleAction.ALWAYS_RING),
                parsed(RuleScope.WORD, "hospital", RuleAction.ALWAYS_RING),
                parsed(RuleScope.WORD, "hospital", RuleAction.ALWAYS_RING),
            ]
        }
    )
    learning = service(stores, model)
    first = await learning.propose_from_text("Ring for hospital calls")
    again = await learning.propose_from_text("Ring for hospital calls")
    assert again.rule_id == first.rule_id
    from receptionist.core.lifecycles import Actor, RuleLifecycleAction

    active = await stores.rules.change_status(
        first.rule_id, RuleLifecycleAction.ACTIVATE, Actor.OWNER
    )
    assert await learning.propose_from_text("Always ring if a hospital calls") == active
    assert len(stores.rules.all_rules()) == 1
