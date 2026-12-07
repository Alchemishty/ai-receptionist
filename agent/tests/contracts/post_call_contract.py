"""Post-call learning must survive real storage and fresh directory snapshots."""

from dataclasses import replace
from datetime import UTC, datetime

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.call.write_queue import decision_record
from receptionist.brain.learning import LearningService
from receptionist.brain.llm_schemas import PostCallAnalysis
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import (
    DecisionRecord,
    EntryPoint,
    NewCall,
    ReviewAnswer,
)
from receptionist.brain.post_call import PostCallWorker
from receptionist.core.call.commands import CallEnded, DecisionRecorded
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, NumberE164, RuleId
from receptionist.core.models import (
    EndedBy,
    IdentityRecord,
    IdentityStatus,
    PurposeCategory,
    Resolution,
    RiskAssessment,
    Rule,
    RuleAction,
    RuleScope,
    RuleStatus,
    Verification,
)
from receptionist.core.policy import PolicyInput, decide
from receptionist.core.triage.types import Need, Urgency
from tests.contracts.stores import MakeStores, Stores
from tests.core.factories import CONFIG, OWNER, caller_file, claims

T0 = datetime(2026, 11, 15, 10, tzinfo=UTC)
NUMBER = NumberE164("+919990000777")


def learning(stores: Stores) -> LearningService:
    return LearningService(
        stores.reviews,
        stores.rules,
        stores.contacts,
        stores.learning,
        FakeChatModel(),
        TimeoutConfig(),
        RecordingTracer(),
    )


def worker(stores: Stores, org_name: str | None) -> PostCallWorker:
    analysis = PostCallAnalysis(
        summary_line="An urgent request",
        summary="Please call back",
        category=PurposeCategory.BUSINESS_SERVICE,
        caller_name=None,
        org_name=org_name,
        callback_number=None,
        deadline=None,
        claimed_relationship=None,
        claims_prior_contact=False,
        restricted_request_evidence=(),
    )

    return PostCallWorker(
        FakeChatModel(structured={ModelRole.POST_CALL: [analysis] * 4}),
        stores.calls,
        stores.memory,
        stores.orgs,
        stores.reviews,
        TimeoutConfig(),
        RecordingTracer(),
    )


async def finish(stores: Stores, name: str, emergency: bool = False) -> CallId:
    call_id = CallId(name)
    await stores.calls.create(
        NewCall(call_id, NUMBER, NUMBER, None, "test", T0, entry_point=EntryPoint.TEXT)
    )
    if emergency:
        await stores.calls.append_decision(
            call_id,
            DecisionRecord(
                1,
                1,
                "hold_for_owner",
                "",
                (),
                "none",
                "anonymous",
                0.0,
                (),
                "business_service",
                0.9,
                relationship="unknown",
                need="emergency",
                importance=0.95,
                mode="dnd",
                actions=("ring_owner",),
            ),
        )
    await stores.calls.finish_call(call_id, CallEnded(Resolution.CONNECTED, EndedBy.AGENT, T0))
    return call_id


async def contract_post_call_emergency_from_stored_decision(make: MakeStores) -> None:
    """Fails if a real stored emergency loses its triage fields on load and never asks
    the owner whether it was real."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    await worker(stores, None).process(await finish(stores, "emergency", emergency=True))
    [item] = await stores.reviews.list_open()
    assert "What severity should it have been?" in item.question
    assert item.options == (
        "severity_extreme",
        "severity_critical",
        "severity_claimed",
        "severity_none",
        "no_change",
    )


async def contract_declined_emergency_still_gets_severity_feedback(make: MakeStores) -> None:
    """Fails if an unknown emergency closed by a number DECLINE before scoring loses
    its purpose/word/urgency signal on the policy→record→store→post-call path."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    declined = Rule(
        RuleId("decline"),
        RuleScope.NUMBER,
        NUMBER,
        RuleAction.DECLINE,
        "decline",
        RuleStatus.ACTIVE,
        "owner",
        None,
    )
    caller = replace(caller_file(number=NUMBER), number_rules=(declined,))
    identity = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
    risk = RiskAssessment(0.0, ())
    for signal in ("purpose", "words", "urgency"):
        claim = claims(
            purpose=PurposeCategory.EMERGENCY
            if signal == "purpose"
            else PurposeCategory.BUSINESS_SERVICE,
            mentions_emergency=signal == "words",
            urgency=Urgency.EMERGENCY if signal == "urgency" else Urgency.NONE,
        )
        decision = decide(PolicyInput(caller, claim, identity, risk, T0), CONFIG)
        call_id = CallId(f"closed-emergency-{signal}")
        await stores.calls.create(
            NewCall(call_id, NUMBER, NUMBER, None, "test", T0, entry_point=EntryPoint.TEXT)
        )
        await stores.calls.append_decision(
            call_id,
            decision_record(
                DecisionRecorded(
                    1,
                    1,
                    decision.directive,
                    decision.rules_fired,
                    decision.conflicting_rules,
                    identity,
                    risk,
                    claim,
                    relationship=decision.relationship,
                    need=decision.need,
                    importance=decision.importance,
                    mode=caller.owner.mode,
                    actions=decision.actions,
                )
            ),
        )
        await stores.calls.finish_call(call_id, CallEnded(Resolution.DECLINED, EndedBy.AGENT, T0))
        await worker(stores, None).process(call_id)
        items = [i for i in await stores.reviews.list_open() if i.call_id == call_id]
        assert len(items) == 1 and "What severity should it have been?" in items[0].question
        [stored] = (await stores.calls.load_for_post_call(call_id)).decisions
        assert stored.need == Need.EMERGENCY.value
        assert stored.goal == "decline_politely"


async def contract_post_call_twice_same_state(make: MakeStores) -> None:
    """Fails if post-call run twice for one call (an at-least-once retry) on real storage
    counts the call twice in number memory, asks its question twice, or links twice."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    post_call = worker(stores, "HDFC")
    call_id = await finish(stores, "twice", emergency=True)
    await post_call.process(call_id)
    memory, reviews = await stores.memory.get(NUMBER), await stores.reviews.list_open()
    snapshot = await stores.directory.load()
    await post_call.process(call_id)
    assert await stores.memory.get(NUMBER) == memory
    assert memory is not None and memory.call_count == 1
    assert await stores.reviews.list_open() == reviews and len(reviews) == 1
    again = await stores.directory.load()
    assert again.org_index == snapshot.org_index


async def _emergency_review(stores: Stores) -> PostCallWorker:
    model = PostCallAnalysis(
        summary_line="Adesh Singh — fire at his bank",
        summary="The caller claimed an emergency.",
        category=PurposeCategory.EMERGENCY,
        caller_name="Adesh Singh",
        org_name=None,
        callback_number=None,
        deadline=None,
        claimed_relationship=None,
        claims_prior_contact=False,
        restricted_request_evidence=(),
    )
    post_call = PostCallWorker(
        FakeChatModel(structured={ModelRole.POST_CALL: [model]}),
        stores.calls,
        stores.memory,
        stores.orgs,
        stores.reviews,
        TimeoutConfig(),
        RecordingTracer(),
    )
    await post_call.process(await finish(stores, "review-flow", emergency=True))
    return post_call


async def _answer_stage(stores: Stores, stage: str, choice: str) -> None:
    [item] = await stores.reviews.list_open()
    assert item.context["review_stage"] == stage
    await learning(stores).apply_answer(item.review_id, ReviewAnswer(choice, None, None))


async def contract_false_emergency_review_is_sequential_and_retry_safe(make: MakeStores) -> None:
    """Adesh regression: false-emergency feedback must offer blocking before identity/save,
    and neither answer retries nor post-call retries may duplicate or bypass a step."""
    stores = await make()
    post_call = await _emergency_review(stores)
    [root] = await stores.reviews.list_open()
    await _answer_stage(stores, "emergency_check", "severity_none")
    [block] = await stores.reviews.list_open()
    assert block.options == ("block", "keep_unblocked")
    assert await stores.blocks.all() == ()
    assert await stores.reviews.false_emergency_rate() == (1, 1)
    retried = await learning(stores).apply_answer(
        root.review_id, ReviewAnswer("severity_extreme", None, None)
    )
    assert retried.already_applied
    await post_call.process(CallId("review-flow"))
    assert await stores.reviews.list_open() == [block]
    await _answer_stage(stores, "block_false_emergency", "keep_unblocked")
    await _answer_stage(stores, "identity_check", "identity_confirmed")
    assert await stores.contacts.find_by_number(NUMBER) is None
    await _answer_stage(stores, "new_number_personal", "save_contact")
    await _answer_stage(stores, "number_handling", "no_change")
    assert await stores.reviews.list_open() == []
    contact = await stores.contacts.find_by_number(NUMBER)
    assert contact is not None and contact.display_name == "Adesh Singh"
    assert await stores.blocks.all() == ()


async def contract_false_emergency_block_ends_contact_review(make: MakeStores) -> None:
    """Fails if explicit blocking leaves identity/save questions open or saves the caller."""
    stores = await make()
    await _emergency_review(stores)
    await _answer_stage(stores, "emergency_check", "severity_none")
    await _answer_stage(stores, "block_false_emergency", "block")
    assert await stores.reviews.list_open() == []
    [blocked] = await stores.blocks.all()
    assert blocked.number_e164 == NUMBER
    assert blocked.origin_call_id == CallId("review-flow")
    assert await stores.contacts.find_by_number(NUMBER) is None


async def contract_real_emergency_wrong_identity_offers_block_without_saving(
    make: MakeStores,
) -> None:
    """Fails if a real emergency skips identity checking, or incorrect identity can be saved."""
    stores = await make()
    await _emergency_review(stores)
    await _answer_stage(stores, "emergency_check", "severity_extreme")
    await _answer_stage(stores, "identity_check", "identity_incorrect")
    await _answer_stage(stores, "block_wrong_identity", "keep_unblocked")
    await _answer_stage(stores, "number_handling", "no_change")
    assert await stores.reviews.list_open() == []
    assert await stores.contacts.find_by_number(NUMBER) is None
    assert await stores.blocks.all() == ()
