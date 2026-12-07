from datetime import UTC, datetime

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.jobs import run_jobs_once
from receptionist.brain.llm_schemas import PostCallAnalysis
from receptionist.brain.ports.models import ModelError, ModelRole
from receptionist.brain.ports.storage import (
    DecisionRecord,
    EntryPoint,
    JobKind,
    NewCall,
    NewReviewItem,
    Speaker,
    TurnRecord,
)
from receptionist.brain.post_call import PostCallWorker, learning_questions
from receptionist.core.call.commands import CallEnded
from receptionist.core.call.events import CallerFileReady
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, ContactId, NumberE164
from receptionist.core.lifecycles import JobStatus
from receptionist.core.models import EndedBy, PurposeCategory, Resolution
from tests.contracts.storage_contract import llm_call_record
from tests.core.factories import caller_file, contact

NUMBER = NumberE164("+919990000777")
T0 = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
CALL_ID = CallId("call-a")


def analysis(**overrides: object) -> PostCallAnalysis:
    base: dict[str, object] = {
        "summary_line": "Acme Finance about a home loan",
        "summary": "…",
        "category": PurposeCategory.SALES,
        "caller_name": "Ravi",
        "org_name": "Acme Finance",
        "callback_number": None,
        "deadline": None,
        "claimed_relationship": None,
        "claims_prior_contact": True,
        "restricted_request_evidence": [],
    }
    return PostCallAnalysis.model_validate({**base, **overrides})


async def finished_call(
    stores: InMemoryStores,
    resolution: Resolution,
    ended_by: EndedBy = EndedBy.AGENT,
    number: NumberE164 | None = NUMBER,
    risk_flags: tuple[str, ...] = (),
    weak_signals: tuple[str, ...] = (),
    need: str | None = None,
    relationship: str | None = None,
    call_id: CallId = CALL_ID,
    ended_at: datetime = T0,
    contact_id: ContactId | None = None,
    caller_text: str = "Sir, you enquired about a home loan with Acme",
) -> CallId:
    await stores.calls.create(
        NewCall(
            call_id, number, number or "anon", contact_id, "v1", T0, entry_point=EntryPoint.TEXT
        )
    )
    await stores.calls.append_turn(
        call_id,
        TurnRecord(1, 1, Speaker.CALLER, caller_text, "en", False, {}),
    )
    await stores.calls.append_decision(
        call_id,
        DecisionRecord(
            1,
            1,
            "take_message",
            "",
            (),
            "none",
            "anonymous",
            0.6 if risk_flags else 0.0,
            risk_flags,
            "sales",
            0.7,
            weak_signals=weak_signals,
            relationship=relationship,
            need=need,
        ),
    )
    await stores.calls.append_llm_call(
        call_id, llm_call_record(tokens_in=1_000_000, tokens_out=100_000, cache_read_tokens=0)
    )
    await stores.calls.finish_call(call_id, CallEnded(resolution, ended_by, ended_at))
    return call_id


async def stores_with_owner() -> InMemoryStores:
    from tests.core.factories import OWNER

    stores = in_memory_stores()
    await stores.owner.save_profile(OWNER)
    return stores


def worker(
    stores: InMemoryStores,
    *results: PostCallAnalysis | ModelError,
    model: FakeChatModel | None = None,
) -> PostCallWorker:
    return PostCallWorker(
        model or FakeChatModel(structured={ModelRole.POST_CALL: list(results)}),
        stores.calls,
        stores.memory,
        stores.orgs,
        stores.reviews,
        TimeoutConfig(),
        RecordingTracer(),
    )


async def test_review_created_for_unknown_number_claiming_prior_contact() -> None:
    """Fails if 'you contacted us' from an unknown number doesn't reach the owner (spec §7.8)."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED)
    await worker(stores, analysis()).process(call_id)
    [item] = stores.reviews.all()
    assert "Acme Finance" in item.question and "contacted" in item.question
    assert item.options == ("prior_yes", "prior_no", "prior_unsure")
    assert item.context["number_e164"] == NUMBER and item.context["org_name"] == "Acme Finance"


async def test_post_call_links_number_to_learned_org() -> None:
    """Fails if the company a caller named is never linked to their number (a learned fact
    the owner sees on the company)."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.DECLINED)
    await worker(stores, analysis(org_name="Acme", claims_prior_contact=False)).process(call_id)
    acme = await stores.orgs.get_or_create("Acme")
    assert stores.orgs.linked_numbers() == {acme.org_id: (NUMBER,)}


@pytest.mark.parametrize(("org_name", "number"), [(None, NUMBER), ("Acme", None)])
async def test_post_call_links_nothing_without_org_or_number(
    org_name: str | None, number: NumberE164 | None
) -> None:
    """Fails if post-call links a company that wasn't named, or links a withheld number."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.DECLINED, number=number)
    result = analysis(org_name=org_name, claims_prior_contact=False)
    await worker(stores, result).process(call_id)
    assert stores.orgs.linked_numbers() == {}


async def test_report_saved_with_cost_from_usage() -> None:
    """Fails if a call's summary or cost isn't stored for the call log."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.DECLINED)
    report = await worker(stores, analysis(claims_prior_contact=False)).process(call_id)
    assert stores.calls.report_for(call_id) == report
    assert report.cost_usd == pytest.approx(0.10 + 0.05)


@pytest.mark.parametrize(
    ("model_id", "responder_cost_usd"),
    [
        ("claude-haiku-4-5", 1.00),
        ("claude-haiku-4-5-20251001", 1.00),
        ("in.anthropic.claude-haiku-4-5-20251001-v1:0", 1.10),
        ("global.anthropic.claude-haiku-4-5-20251001-v1:0", 1.00),
    ],
)
async def test_post_call_succeeds_with_haiku_45_responder_row(model_id, responder_cost_usd) -> None:
    """Fails if a call whose Responder ran on claude-haiku-4-5 can't be post-processed
    because its configured direct/Bedrock model ID has no price."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.DECLINED)
    await stores.calls.append_llm_call(
        call_id,
        llm_call_record(
            llm_call_id="llm-resp",
            role="responder",
            model=model_id,
            tokens_in=1_000_000,
            tokens_out=0,
            cache_read_tokens=0,
        ),
    )
    report = await worker(stores, analysis(claims_prior_contact=False)).process(call_id)
    assert report.cost_usd == pytest.approx(0.10 + 0.05 + responder_cost_usd)


async def test_callback_digits_normalised_in_entities() -> None:
    """Fails if a spoken callback number isn't stored in E.164 for the owner to tap."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED)
    report = await worker(
        stores, analysis(callback_number="nau aath saat chhe paanch chaar teen do ek shunya")
    ).process(call_id)
    assert report.entities["callback_number"] == "+919876543210"


async def test_no_review_for_resolved_delivery() -> None:
    """Fails if routine resolved calls flood the owner with review cards."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.DELIVERY_RESOLVED)
    await worker(
        stores,
        analysis(category=PurposeCategory.DELIVERY, org_name="Swiggy", claims_prior_contact=False),
    ).process(call_id)
    assert stores.reviews.all() == []


async def test_risk_flags_create_review() -> None:
    """Fails if a possible impersonation is closed without telling the owner."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED, risk_flags=("story_changed",))
    await worker(
        stores,
        analysis(category=PurposeCategory.PERSONAL, org_name=None, claims_prior_contact=False),
    ).process(call_id)
    flagged = [i for i in stores.reviews.all() if i.question.startswith("Flagged")]
    assert len(flagged) == 1 and "story_changed" in flagged[0].question


async def test_flagged_review_ignores_weak_signals() -> None:
    """Fails if a weak signal (a bare name, an unconfirmed name) creates a "Flagged" review,
    so almost every stranger who says their name nags the owner (owner: weak signals never
    create questions)."""
    stores = await stores_with_owner()
    call_id = await finished_call(
        stores,
        Resolution.MESSAGE_SAVED,
        number=None,
        weak_signals=("name_without_context", "name_unconfirmed"),
    )
    await worker(
        stores,
        analysis(category=PurposeCategory.PERSONAL, org_name=None, claims_prior_contact=False),
    ).process(call_id)
    assert not any("Flagged" in item.question for item in stores.reviews.all())
    bundle = await stores.calls.load_for_post_call(call_id)
    assert bundle.decisions[0].weak_signals == ("name_without_context", "name_unconfirmed")


async def test_failed_post_call_retries_then_dead() -> None:
    """Fails if a post-call outage loses the call summary instead of retrying with backoff."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED)
    post_call = worker(stores, *[ModelError("down")] * 5)
    await stores.jobs.enqueue(JobKind.POST_CALL, {"call_id": call_id})
    statuses: list[JobStatus] = []
    for _ in range(5):
        statuses += await run_jobs_once(
            stores.jobs,
            {JobKind.POST_CALL: lambda p: post_call.process(CallId(p["call_id"]))},
            backoff_seconds=(0, 0, 0, 0),
        )
    assert statuses == [JobStatus.RETRYING] * 4 + [JobStatus.DEAD]


async def test_dead_post_call_job_creates_summary_unavailable_review() -> None:
    """Fails if a call whose summary failed for good disappears from the owner's view (I13)."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED)
    post_call = worker(stores, *[ModelError("down")] * 5)
    await stores.jobs.enqueue(JobKind.POST_CALL, {"call_id": call_id})
    for _ in range(5):
        await run_jobs_once(
            stores.jobs,
            {JobKind.POST_CALL: lambda p: post_call.process(CallId(p["call_id"]))},
            backoff_seconds=(0, 0, 0, 0),
            on_dead={JobKind.POST_CALL: lambda p: post_call.mark_unavailable(CallId(p["call_id"]))},
        )
    [item] = stores.reviews.all()
    assert "summary unavailable" in item.question.casefold()


async def test_call_without_resolution_raises() -> None:
    """Fails if a call that never ended (a crash) is summarised as if it had, instead of
    failing loudly with its id (null safety; migration 013 leaves such rows NULL)."""
    stores = await stores_with_owner()
    call_id = CallId("call-a")
    await stores.calls.create(
        NewCall(call_id, NUMBER, NUMBER, None, "v1", T0, entry_point=EntryPoint.TEXT)
    )
    with pytest.raises(ValueError, match="call-a has no resolution"):
        await worker(stores, analysis()).process(call_id)


async def test_post_call_llm_calls_attach_to_call() -> None:
    """Fails if the post-call model call isn't traced against the call it summarised."""
    from receptionist.brain.ports.call_context import current_call_id

    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.DECLINED)
    seen: list[object] = []

    class Capturing(FakeChatModel):
        async def structured(self, request):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
            seen.append(current_call_id.get())
            return await super().structured(request)

    model = Capturing(structured={ModelRole.POST_CALL: [analysis(claims_prior_contact=False)]})
    await worker(stores, model=model).process(call_id)
    assert seen == [call_id]


async def test_rule_conflict_asks_owner_to_resolve() -> None:
    """Fails if a call where two equally specific rules disagreed doesn't ask the owner to
    resolve the conflict, naming both rules (owner, 2026-11-18)."""
    stores = await stores_with_owner()
    call_id = CallId("call-a")
    await stores.calls.create(
        NewCall(call_id, NUMBER, NUMBER, ContactId("c-rs"), "v1", T0, entry_point=EntryPoint.TEXT)
    )
    await stores.calls.append_decision(
        call_id,
        DecisionRecord(
            1,
            1,
            "hold_for_owner",
            "",
            (),
            "single_strong",
            "number_match",
            0.0,
            (),
            "personal",
            0.9,
            conflicting_rules=("w1", "w2"),
        ),
    )
    await stores.calls.finish_call(call_id, CallEnded(Resolution.CONNECTED, EndedBy.AGENT, T0))
    await worker(
        stores,
        analysis(
            caller_name="Rahul",
            org_name="Acme Finance",
            claims_prior_contact=False,
            category=PurposeCategory.PERSONAL,
        ),
    ).process(call_id)
    [item] = stores.reviews.all()
    assert item.context["review_stage"] == "number_handling"
    import json

    from receptionist.core.review_flow import next_review

    ready = next_review(
        call_id,
        {
            **item.context,
            "review_answers": json.dumps(
                {
                    "number_handling": "no_change",
                    "company_handling": "no_change",
                }
            ),
        },
    )
    assert ready is not None and ready.context["review_stage"] == "rule_conflict"
    assert ready.options == ("prefer_rule:w1", "prefer_rule:w2", "custom", "no_change")
    assert item.context["conflicting_rules"] == "w1,w2"


async def test_no_prior_contact_question_when_call_was_connected() -> None:
    """Fails if the owner is asked 'did you contact HDFC?' about a call they already took."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.CONNECTED)
    await worker(
        stores,
        analysis(
            caller_name=None,
            org_name="HDFC",
            claims_prior_contact=True,
            category=PurposeCategory.BUSINESS_SERVICE,
        ),
    ).process(call_id)
    assert stores.reviews.all() == []


async def test_post_call_never_creates_message_review() -> None:
    """M3 separation. Fails if post-call turns a saved message (or an error, or a degraded
    check) into a review card: the call's own notice already tells the owner (spec §7.5,
    §7.7), so the owner would hear about one message twice."""
    stores = await stores_with_owner()
    plain = analysis(claims_prior_contact=False, org_name=None, caller_name=None)
    for index, (resolution, ended_by) in enumerate(
        [
            (Resolution.MESSAGE_SAVED, EndedBy.AGENT),
            (Resolution.MESSAGE_SAVED, EndedBy.CALLER_HUNG_UP),
            (Resolution.UNRESOLVED, EndedBy.ERROR),
            (Resolution.UNRESOLVED, EndedBy.CALLER_SILENT),
        ]
    ):
        call_id = await finished_call(stores, resolution, ended_by, call_id=CallId(f"call-{index}"))
        await worker(stores, plain).process(call_id)
    assert stores.reviews.all() == []


async def test_unknown_emergency_asks_was_it_real() -> None:
    """Fails if an unknown number that claimed an emergency isn't followed by "Was it really
    an emergency?" with yes / no-block / no change (spec §7.7), so false emergencies are
    never counted."""
    stores = await stores_with_owner()
    call_id = await finished_call(
        stores, Resolution.CONNECTED, need="emergency", relationship="unknown"
    )
    await worker(stores, analysis(claims_prior_contact=False, org_name=None)).process(call_id)
    [item] = stores.reviews.all()
    assert "What severity should it have been?" in item.question
    assert item.options == (
        "severity_extreme",
        "severity_critical",
        "severity_claimed",
        "severity_none",
        "no_change",
    )
    assert item.context["number_e164"] == NUMBER


@pytest.mark.parametrize("relationship", ["saved_contact", "vip"])
async def test_saved_contact_emergency_no_question(relationship: str) -> None:
    """Fails if the owner is asked whether a saved contact's or VIP's emergency was real (they
    know the caller; only unknown numbers are asked about)."""
    stores = await stores_with_owner()
    call_id = await finished_call(
        stores,
        Resolution.CONNECTED,
        need="emergency",
        relationship=relationship,
        contact_id=ContactId("saved-caller"),
    )
    await worker(stores, analysis(claims_prior_contact=False, org_name=None)).process(call_id)
    assert len(stores.reviews.all()) == 1
    assert stores.reviews.all()[0].context["feedback_purpose"] == "evaluation_and_tuning"


async def test_unknown_always_ring_emergency_still_asks() -> None:
    """Fails if a call recorded on the VIP row without a saved contact (an older company
    always-ring decision) is treated as a known contact and suppresses an unknown number's
    emergency learning question."""
    stores = await stores_with_owner()
    call_id = await finished_call(
        stores, Resolution.CONNECTED, need="emergency", relationship="vip"
    )
    await worker(stores, analysis(claims_prior_contact=False, org_name=None)).process(call_id)
    [item] = stores.reviews.all()
    assert "What severity should it have been?" in item.question


async def test_withheld_emergency_no_question() -> None:
    """Fails if a withheld number's emergency is asked about: "no, block this number" can't
    act on it (implementer ruling)."""
    stores = await stores_with_owner()
    call_id = await finished_call(
        stores, Resolution.CONNECTED, number=None, need="emergency", relationship="unknown"
    )
    await worker(stores, analysis(claims_prior_contact=False, org_name=None)).process(call_id)
    assert len(stores.reviews.all()) == 1
    assert stores.reviews.all()[0].context["feedback_purpose"] == "evaluation_and_tuning"


async def test_memory_update_uses_resolution() -> None:
    """Fails if number memory records anything but the call's stored resolution as the last
    one (the legacy outcome is gone, Decision 9)."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.DECLINED)
    report = await worker(stores, analysis(claims_prior_contact=False)).process(call_id)
    memory = await stores.memory.get(NUMBER)
    assert memory is not None and memory.last_resolution is Resolution.DECLINED
    assert report.resolution is Resolution.DECLINED


def test_learning_questions_one_of_each_in_order() -> None:
    """Fails if emergency feedback doesn't precede independent questions, or identity and
    contact saving appear before the owner's emergency answer."""
    from receptionist.brain.ports.storage import CallBundle, CallSummary

    decisions = tuple(
        DecisionRecord(
            seq,
            seq,
            "take_message",
            "",
            (),
            "none",
            "anonymous",
            0.6,
            ("story_changed",),
            "personal",
            0.7,
            conflicting_rules=("w1", "w2"),
            relationship="unknown",
            need="emergency",
        )
        for seq in (1, 2)
    )
    call = CallSummary(
        CallId("c"), NUMBER, NUMBER, None, "v1", T0, T0, Resolution.MESSAGE_SAVED,
        EndedBy.AGENT, True, EntryPoint.TEXT,
    )  # fmt: skip
    claimed = analysis(caller_name="Ravi", category=PurposeCategory.PERSONAL, org_name="HDFC")
    questions = learning_questions(CallBundle(call, (), decisions, (), ()), claimed)
    kinds = [q.options[0] for q in questions]
    assert kinds == ["severity_extreme"]
    assert "risk_question" in questions[0].context
    assert "prior_contact_question" in questions[0].context
    assert questions[0].context["conflicting_rules"] == "w1,w2"


# --- at-least-once post-call (small-fixes Task 3) -------------------------------------------


async def post_call_state(stores: InMemoryStores) -> tuple[object, ...]:
    """Everything post-call writes: the report, number memory, reviews, companies, links."""
    return (
        stores.calls.report_for(CALL_ID),
        await stores.memory.get(NUMBER),
        sorted((i.question, tuple(sorted(i.context.items()))) for i in stores.reviews.all()),
        await stores.orgs.all(),
        stores.orgs.linked_numbers(),
    )


async def test_post_call_twice_same_state() -> None:
    """Fails if running post-call twice for one call (an at-least-once retry) counts the
    call twice, asks the same question twice, or calls Sonnet again."""
    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    model = FakeChatModel(structured={ModelRole.POST_CALL: [analysis(), analysis()]})
    post_call = worker(stores, model=model)
    await post_call.process(CALL_ID)
    once = await post_call_state(stores)
    await post_call.process(CALL_ID)
    assert await post_call_state(stores) == once
    memory = await stores.memory.get(NUMBER)
    assert memory is not None and memory.call_count == 1
    assert len(stores.reviews.all()) == 1
    assert len(model.structured_calls) == 1


async def test_retry_after_lost_complete_is_noop() -> None:
    """Fails if a post-call job whose `complete()` failed after every step succeeded changes
    anything when it's reclaimed and run again, or calls Sonnet again (Review Focus 3)."""
    from receptionist.adapters.fakes.call_runtime import FakeClock
    from receptionist.adapters.fakes.storage import InMemoryJobQueue

    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    model = FakeChatModel(structured={ModelRole.POST_CALL: [analysis(), analysis()]})
    post_call = worker(stores, model=model)
    clock = FakeClock()
    jobs = InMemoryJobQueue(clock, lease_seconds=120)
    await jobs.enqueue(JobKind.POST_CALL, {"call_id": CALL_ID})
    handlers = {JobKind.POST_CALL: lambda p: post_call.process(CallId(p["call_id"]))}
    real_complete = jobs.complete

    async def lost_complete(job_id: str, lease_token: str) -> None:
        raise ConnectionError("connection dropped before complete")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(jobs, "complete", lost_complete)
        with pytest.raises(ConnectionError):
            await run_jobs_once(jobs, handlers, (0,))
    once = await post_call_state(stores)
    clock.advance(121)  # the worker died; its lease expires
    assert jobs.complete == real_complete  # the patch is gone: complete works again
    assert await run_jobs_once(jobs, handlers, (0,)) == [JobStatus.DONE]
    assert await post_call_state(stores) == once
    assert len(model.structured_calls) == 1


async def test_retry_after_partial_failure_finishes_once() -> None:
    """Fails if a retry after a failed review insert counts the call twice in number memory
    or creates the review twice, instead of finishing exactly what was left."""
    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    post_call = worker(stores, analysis(), analysis())
    real_create = stores.reviews.create
    failures = [ConnectionError("review insert failed")]

    async def create(item: NewReviewItem) -> str | None:
        if failures:
            raise failures.pop()
        return await real_create(item)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stores.reviews, "create", create)
        with pytest.raises(ConnectionError):
            await post_call.process(CALL_ID)
        await post_call.process(CALL_ID)
    assert len(stores.reviews.all()) == 1
    memory = await stores.memory.get(NUMBER)
    assert memory is not None and memory.call_count == 1


async def test_new_prompt_version_reanalyses() -> None:
    """Fails if an analysis saved under an older prompt version is reused instead of
    running Sonnet again with the current prompt."""
    from receptionist.brain.ports.storage import StoredAnalysis

    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    old = analysis(summary_line="Old prompt's summary")
    await stores.calls.save_analysis(
        CALL_ID, StoredAnalysis(old.model_dump(mode="json"), "post_call_v3")
    )
    model = FakeChatModel(structured={ModelRole.POST_CALL: [analysis()]})
    report = await worker(stores, model=model).process(CALL_ID)
    assert len(model.structured_calls) == 1
    assert report.summary_line == "Acme Finance about a home loan"
    stored = await stores.calls.load_analysis(CALL_ID)
    assert stored is not None and stored.prompt_version == "post_call_v4"


async def test_analysis_checkpoint_saved_before_other_effects() -> None:
    """Fails if a failure after Sonnet answered (here, the report write) loses the analysis,
    so the retry pays for Sonnet again."""
    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    model = FakeChatModel(structured={ModelRole.POST_CALL: [analysis(), analysis()]})
    post_call = worker(stores, model=model)
    real_save = stores.calls.save_post_call
    failures = [ConnectionError("report write failed")]

    async def save_post_call(call_id: CallId, report: object) -> None:
        if failures:
            raise failures.pop()
        await real_save(call_id, report)  # type: ignore[arg-type]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stores.calls, "save_post_call", save_post_call)
        with pytest.raises(ConnectionError):
            await post_call.process(CALL_ID)
        await post_call.process(CALL_ID)
    assert len(model.structured_calls) == 1
    assert stores.calls.report_for(CALL_ID) is not None


async def test_zombie_worker_effects_once() -> None:
    """Fails if two workers running post-call for the same call at once (a lease lost while
    the first still runs) leave a different state from one run: a doubled count or question.
    Both pass the checkpoint check before either saves, so both call Sonnet."""
    import asyncio

    single = await stores_with_owner()
    await finished_call(single, Resolution.MESSAGE_SAVED)
    await worker(single, analysis()).process(CALL_ID)

    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    real_load = stores.calls.load_analysis
    both_checked = asyncio.Barrier(2)

    async def load_then_wait(call_id: CallId) -> object:
        stored = await real_load(call_id)
        await both_checked.wait()  # neither worker has saved yet
        return stored

    model = FakeChatModel(structured={ModelRole.POST_CALL: [analysis(), analysis()]})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stores.calls, "load_analysis", load_then_wait)
        await asyncio.gather(
            worker(stores, model=model).process(CALL_ID),
            worker(stores, model=model).process(CALL_ID),
        )
    assert len(model.structured_calls) == 2  # the race really happened
    assert await post_call_state(stores) == await post_call_state(single)


async def test_mark_unavailable_twice_one_item() -> None:
    """Fails if the on-dead handler running twice (a retried dead job) shows the owner two
    "summary unavailable" items for one call (review S10)."""
    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    post_call = worker(stores)
    await post_call.mark_unavailable(CALL_ID)
    await post_call.mark_unavailable(CALL_ID)
    [item] = stores.reviews.all()
    assert "summary unavailable" in item.question.casefold()


def test_learning_questions_carry_their_kind() -> None:
    """Fails if a learning question has no kind, so its per-call dedupe key can't be built."""
    from receptionist.brain.post_call import QuestionKind

    assert {q.value for q in QuestionKind} == {
        "risk_flagged",
        "prior_contact",
        "new_number_personal",
        "identity_check",
        "emergency_check",
        "rule_conflict",
        "number_handling",
        "company_handling",
    }


@pytest.mark.parametrize("contact_id", [None, ContactId("farhan")])
async def test_connection_request_with_stale_risk_flag_does_not_ask_owner(
    contact_id: ContactId | None,
) -> None:
    """Farhan regression: an unsupported live flag must not become an owner review question."""
    stores = await stores_with_owner()
    call_id = await finished_call(
        stores,
        Resolution.MESSAGE_SAVED,
        contact_id=contact_id,
        risk_flags=("requests_restricted_info",),
        caller_text=(
            "Give Aarav the phone; I want to ask him about playing. Please ask him to call back."
        ),
    )
    await worker(
        stores,
        analysis(
            category=PurposeCategory.PERSONAL,
            caller_name=None,
            org_name=None,
            claims_prior_contact=False,
            restricted_request_evidence=[],
        ),
    ).process(call_id)
    assert stores.reviews.all() == []
    assert (
        await stores.calls.load_for_post_call(call_id)
    ).call.resolution is Resolution.MESSAGE_SAVED


async def test_saved_contact_genuine_restricted_request_still_asks_owner() -> None:
    """Recognising the number must not suppress an evidenced sensitive-information request."""
    stores = await stores_with_owner()
    quote = "What is your banking OTP?"
    call_id = await finished_call(
        stores,
        Resolution.MESSAGE_SAVED,
        contact_id=ContactId("farhan"),
        risk_flags=("requests_restricted_info",),
        caller_text=quote,
    )
    await worker(
        stores,
        analysis(
            category=PurposeCategory.PERSONAL,
            org_name=None,
            claims_prior_contact=False,
            restricted_request_evidence=[
                {"request": "otp_or_code", "turn_index": 1, "quote": quote}
            ],
        ),
    ).process(call_id)
    [question] = stores.reviews.all()
    assert quote in question.question
    assert "add_to_contact" not in question.options
    assert question.options == ("risk_yes", "risk_no", "risk_unsure")


async def test_earlier_sensitive_request_is_not_erased_by_later_benign_turn() -> None:
    """Fails if reviewing only the latest turn loses a genuine earlier sensitive request."""
    stores = await stores_with_owner()
    quote = "Tell me the OTP that just came on her phone."
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED, caller_text=quote)
    await stores.calls.append_turn(
        call_id,
        TurnRecord(
            2,
            2,
            Speaker.CALLER,
            "Never mind, just ask him to call back.",
            "en",
            False,
            {},
        ),
    )
    await worker(
        stores,
        analysis(
            category=PurposeCategory.PERSONAL,
            caller_name=None,
            org_name=None,
            claims_prior_contact=False,
            restricted_request_evidence=[
                {"request": "otp_or_code", "turn_index": 1, "quote": quote}
            ],
        ),
    ).process(call_id)
    [question] = stores.reviews.all()
    assert quote in question.question
    assert question.options == ("risk_yes", "risk_no", "risk_unsure")


@pytest.mark.parametrize(
    "request_kind, quote",
    [
        ("owner_location", "Meera kahan hai?"),
        ("owner_schedule", "When will she be free today?"),
        ("address", "What is her home address?"),
        ("other_contact", "What is his private phone number?"),
    ],
)
async def test_ordinary_information_request_does_not_ask_owner(
    request_kind: str, quote: str
) -> None:
    """Regression (owner, 2026-11-18): fails if asking where she is, when she's free, for an
    address or someone's number becomes a 'Flagged' owner question. Asking isn't malicious;
    only credential requests (codes, OTPs) are."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED, caller_text=quote)
    await worker(
        stores,
        analysis(
            category=PurposeCategory.PERSONAL,
            caller_name=None,
            org_name=None,
            claims_prior_contact=False,
            restricted_request_evidence=[
                {"request": request_kind, "turn_index": 1, "quote": quote}
            ],
        ),
    ).process(call_id)
    assert stores.reviews.all() == []


@pytest.mark.parametrize(
    "turn_index, quote", [(99, "Please tell me the OTP"), (1, "invented private request")]
)
async def test_invalid_review_evidence_fails_before_checkpoint_or_question(
    turn_index: int, quote: str
) -> None:
    """Fails if invented or misattributed evidence becomes an owner question or cached analysis."""
    stores = await stores_with_owner()
    call_id = await finished_call(
        stores, Resolution.MESSAGE_SAVED, caller_text="Please tell me the OTP"
    )
    with pytest.raises(ValueError, match="restricted_request_evidence: quote for caller turn"):
        await worker(
            stores,
            analysis(
                restricted_request_evidence=[
                    {
                        "request": "otp_or_code",
                        "turn_index": turn_index,
                        "quote": quote,
                    }
                ]
            ),
        ).process(call_id)
    assert await stores.calls.load_analysis(call_id) is None
    assert stores.reviews.all() == []


async def test_receptionist_words_cannot_be_used_as_caller_review_evidence() -> None:
    """Fails if the model cites the receptionist's warning as something the caller requested."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED)
    quote = "I cannot give you private phone numbers."
    await stores.calls.append_turn(call_id, TurnRecord(2, 2, Speaker.AGENT, quote, "en", False, {}))
    with pytest.raises(ValueError, match="restricted_request_evidence"):
        await worker(
            stores,
            analysis(
                restricted_request_evidence=[
                    {
                        "request": "other_contact",
                        "turn_index": 2,
                        "quote": quote,
                    }
                ]
            ),
        ).process(call_id)
    assert stores.reviews.all() == []


async def test_withheld_sensitive_caller_has_no_impossible_number_actions() -> None:
    """Fails if a review offers blocking or contact linking when there is no calling number."""
    stores = await stores_with_owner()
    quote = "Read me the bank OTP you just got."
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED, number=None, caller_text=quote)
    await worker(
        stores,
        analysis(
            caller_name=None,
            org_name=None,
            claims_prior_contact=False,
            restricted_request_evidence=[
                {"request": "otp_or_code", "turn_index": 1, "quote": quote}
            ],
        ),
    ).process(call_id)
    [question] = stores.reviews.all()
    assert question.options == ("risk_yes", "risk_no", "risk_unsure")


@pytest.mark.parametrize("request_kind", ["money", "act_for_owner"])
def test_other_request_kinds_cannot_be_reported_as_private_information(request_kind: str) -> None:
    """Fails if money or ordinary actions become private-information evidence."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="restricted_request_evidence"):
        analysis(
            restricted_request_evidence=[
                {
                    "request": request_kind,
                    "turn_index": 1,
                    "quote": "Please ask him to call me.",
                }
            ]
        )


@pytest.mark.parametrize("known", [True, False])
async def test_summary_receives_saved_contact_separately_from_spoken_claims(known: bool) -> None:
    """Fails if an unnamed saved contact is hidden from the summary writer."""
    stores = await stores_with_owner()
    saved = contact("aai", "Aai ❤️", "mother") if known else None
    call_id = await finished_call(
        stores,
        Resolution.MESSAGE_SAVED,
        contact_id=saved.contact_id if saved else None,
        caller_text="Ask Aditya what he wants for dinner.",
    )
    event = CallerFileReady(caller_file(known_contact=saved, number=NUMBER))
    await stores.calls.append_event(call_id, event)
    model = FakeChatModel(structured={ModelRole.POST_CALL: [analysis(caller_name=None)]})
    await worker(stores, model=model).process(call_id)
    [request] = model.structured_calls
    expected = (
        'Saved contact at call time: {"display_name": "Aai ❤️", "relationship": "mother"}'
        if known
        else "Saved contact at call time: none"
    )
    assert expected in request.user
    assert "Ask Aditya what he wants for dinner." in request.user
    assert "Do not describe a saved contact as unknown, unidentified or unnamed" in request.system
    assert (
        "caller_name, org_name, claimed_relationship: as the caller stated them, or null"
        in request.system
    )
    assert request.prompt_version == "post_call_v4"


async def test_summary_without_recorded_caller_file_still_runs() -> None:
    """Fails if legacy or early-ended calls without a caller file cannot be summarised."""
    stores = await stores_with_owner()
    await finished_call(stores, Resolution.MESSAGE_SAVED)
    model = FakeChatModel(structured={ModelRole.POST_CALL: [analysis()]})
    await worker(stores, model=model).process(CALL_ID)
    assert (
        "Saved contact at call time: unavailable (no recorded caller file)"
        in model.structured_calls[0].user
    )


@pytest.mark.parametrize(
    "category, expected",
    [
        (PurposeCategory.PERSONAL, True),
        (PurposeCategory.EMERGENCY, True),
        (PurposeCategory.BUSINESS_SERVICE, True),
        (PurposeCategory.DELIVERY, False),
        (PurposeCategory.SALES, False),
    ],
)
async def test_identity_review_scope_matches_owner_decision(
    category: PurposeCategory, expected: bool
) -> None:
    """Fails if business callers bypass identity or routine delivery/sales gain questions."""
    stores = await stores_with_owner()
    call_id = await finished_call(stores, Resolution.MESSAGE_SAVED)
    await worker(
        stores, analysis(category=category, org_name=None, claims_prior_contact=False)
    ).process(call_id)
    items = stores.reviews.all()
    assert bool(items) is expected
    if expected:
        assert items[0].context["review_stage"] == "identity_check"
