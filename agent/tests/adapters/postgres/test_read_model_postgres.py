"""PostgresCallReadModel: the trace reader's SELECTs over every stored call (Plan 3a Task 2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from receptionist.adapters.postgres.read_model import PostgresCallReadModel
from receptionist.adapters.postgres.stores import PostgresStores, postgres_stores
from receptionist.adapters.postgres.tracer import PostgresTracer
from receptionist.brain.ports.call_context import bind_call
from receptionist.brain.ports.read_model import CallListFilter, LabelFilter
from receptionist.brain.ports.storage import (
    ContactImportRow,
    EntryPoint,
    LabelStep,
    NewCall,
    Speaker,
    StepKind,
    TurnRecord,
    Verdict,
)
from receptionist.core.call.commands import CallEnded
from receptionist.core.ids import CallId, ContactId, NumberE164
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.notices import NoticeOutcome, OwnerNotice
from receptionist.core.triage.types import (
    Importance,
    Need,
    NoticeKind,
    Relationship,
)
from tests.adapters.postgres.conftest import STORE_POLICY
from tests.contracts.storage_contract import decision_record, llm_call_record

pytestmark = pytest.mark.db

T0 = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


def _stores(pool: asyncpg.Pool) -> PostgresStores:
    return postgres_stores(pool, STORE_POLICY)


async def _open(
    stores: PostgresStores,
    call_id: str,
    started_at: datetime = T0,
    number: str | None = "+919800000001",
    contact_id: ContactId | None = None,
    config_version: str = "triage-1+responder-haiku-4-5",
    entry_point: EntryPoint = EntryPoint.TEXT,
) -> CallId:
    await stores.calls.create(
        NewCall(
            CallId(call_id),
            NumberE164(number) if number else None,
            number or "anonymous",
            contact_id,
            config_version,
            started_at,
            entry_point,
        )
    )
    return CallId(call_id)


def _turn(turn_seq: int, speaker: Speaker, text: str) -> TurnRecord:
    return TurnRecord(turn_seq, (turn_seq + 1) // 2, speaker, text, "en", False, {"total": 900})


async def _finish(
    stores: PostgresStores, call_id: CallId, resolution: Resolution = Resolution.MESSAGE_SAVED
) -> None:
    await stores.calls.finish_call(
        call_id, CallEnded(resolution, EndedBy.CALLER_HUNG_UP, T0 + timedelta(minutes=2))
    )


async def test_list_newest_first_with_keyset_pages(pg_pool: asyncpg.Pool) -> None:
    """Fails if paging skips or repeats calls that share a started_at."""
    stores = _stores(pg_pool)
    await _open(stores, "call-a", T0)
    await _open(stores, "call-b", T0)  # same started_at as call-a: call_id breaks the tie
    await _open(stores, "call-c", T0 - timedelta(hours=1))
    reader = PostgresCallReadModel(pg_pool)

    first = await reader.list_calls(CallListFilter(limit=2))
    assert [r.call_id for r in first.rows] == ["call-b", "call-a"]
    assert first.next_before == (T0, CallId("call-a"))

    second = await reader.list_calls(CallListFilter(limit=2, before=first.next_before))
    assert [r.call_id for r in second.rows] == ["call-c"]
    assert second.next_before is None


async def test_exact_page_size_has_no_next_cursor(pg_pool: asyncpg.Pool) -> None:
    """Fails if a page that ends exactly at the last call promises a next page that is empty."""
    stores = _stores(pg_pool)
    await _open(stores, "call-a", T0)
    await _open(stores, "call-b", T0 + timedelta(minutes=1))
    page = await PostgresCallReadModel(pg_pool).list_calls(CallListFilter(limit=2))
    assert [r.call_id for r in page.rows] == ["call-b", "call-a"]
    assert page.next_before is None


async def test_label_filters_use_latest_label(pg_pool: asyncpg.Pool) -> None:
    """Fails if a call relabelled fail→pass still matches the fail filter."""
    stores = _stores(pg_pool)
    relabelled = await _open(stores, "call-relabelled", T0)
    failed = await _open(stores, "call-failed", T0 - timedelta(minutes=5))
    await stores.labels.label(relabelled, Verdict.FAIL, "wrong goal", "asha")
    await stores.labels.label(relabelled, Verdict.PASS, "fixed by rerun", "asha")
    await stores.labels.label(failed, Verdict.FAIL, "missed the name", "asha")
    reader = PostgresCallReadModel(pg_pool)

    fails = await reader.list_calls(CallListFilter(label=LabelFilter.FAIL))
    passes = await reader.list_calls(CallListFilter(label=LabelFilter.PASS))
    assert [r.call_id for r in fails.rows] == ["call-failed"]
    assert [r.call_id for r in passes.rows] == ["call-relabelled"]
    latest = passes.rows[0].latest_label
    assert latest is not None
    assert (latest.verdict, latest.note, latest.labeller) == (
        Verdict.PASS,
        "fixed by rerun",
        "asha",
    )


async def test_unlabelled_filter_excludes_any_labelled_call(pg_pool: asyncpg.Pool) -> None:
    """Fails if a call with any label (even an old one) is listed as unlabelled."""
    stores = _stores(pg_pool)
    labelled = await _open(stores, "call-labelled", T0)
    await _open(stores, "call-fresh", T0 - timedelta(minutes=1))
    await stores.labels.label(labelled, Verdict.PASS, "", "asha")
    page = await PostgresCallReadModel(pg_pool).list_calls(
        CallListFilter(label=LabelFilter.UNLABELLED)
    )
    assert [r.call_id for r in page.rows] == ["call-fresh"]
    assert page.rows[0].latest_label is None


async def test_resolution_category_version_and_time_filters(pg_pool: asyncpg.Pool) -> None:
    """Fails if a filter is ignored or the started_at window isn't [from, to)."""
    stores = _stores(pg_pool)
    blocked = await _open(stores, "call-blocked", T0)
    await _finish(stores, blocked, Resolution.BLOCKED)
    saved = await _open(stores, "call-voice", T0 + timedelta(hours=1), config_version="t+voice-1")
    await _finish(stores, saved)
    await pg_pool.execute("UPDATE calls SET category = 'delivery' WHERE call_id = $1", saved)
    await _open(stores, "call-late", T0 + timedelta(hours=2))
    reader = PostgresCallReadModel(pg_pool)

    async def ids(filters: CallListFilter) -> list[str]:
        return [r.call_id for r in (await reader.list_calls(filters)).rows]

    assert await ids(CallListFilter(resolution=Resolution.BLOCKED)) == ["call-blocked"]
    assert await ids(CallListFilter(category="delivery")) == ["call-voice"]
    assert await ids(CallListFilter(config_version="t+voice-1")) == ["call-voice"]
    window = CallListFilter(started_from=T0, started_to=T0 + timedelta(hours=2))
    assert await ids(window) == ["call-voice", "call-blocked"]


async def test_trace_list_filters_by_entry_point(pg_pool: asyncpg.Pool) -> None:
    """Fails if the entry-point filter is ignored, or the listed row and the opened trace
    don't carry the stored entry point, so browser, console and scripted calls can't be told
    apart in the trace reader."""
    stores = _stores(pg_pool)
    await _open(stores, "call-text", T0)
    await _open(stores, "call-room", T0 + timedelta(minutes=1), entry_point=EntryPoint.VOICE_ROOM)
    await _open(stores, "call-script", T0 + timedelta(minutes=2), entry_point=EntryPoint.SCRIPTED)
    reader = PostgresCallReadModel(pg_pool)

    page = await reader.list_calls(CallListFilter(entry_point=EntryPoint.VOICE_ROOM))
    assert [(r.call_id, r.entry_point) for r in page.rows] == [("call-room", EntryPoint.VOICE_ROOM)]
    everything = await reader.list_calls(CallListFilter())
    assert [r.entry_point for r in everything.rows] == [
        EntryPoint.SCRIPTED,
        EntryPoint.VOICE_ROOM,
        EntryPoint.TEXT,
    ]
    trace = await reader.call_trace(CallId("call-script"))
    assert trace.call.entry_point is EntryPoint.SCRIPTED


async def test_unfinished_call_lists_and_loads(pg_pool: asyncpg.Pool) -> None:
    """Fails if a crashed/live call (no ended_at/resolution) breaks the list or the detail."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-live")
    await stores.calls.append_turn(call_id, _turn(1, Speaker.AGENT, "Hello, Asha's assistant."))
    reader = PostgresCallReadModel(pg_pool)

    row = (await reader.list_calls(CallListFilter())).rows[0]
    assert (row.call_id, row.ended_at, row.resolution, row.ended_by) == (
        call_id,
        None,
        None,
        None,
    )
    assert (row.turn_count, row.cost_usd, row.summary_line) == (1, None, None)
    trace = await reader.call_trace(call_id)
    assert trace.call == row
    assert [t.text for t in trace.turns] == ["Hello, Asha's assistant."]
    assert (trace.summary, trace.entities, trace.importance_reasons) == (None, None, None)


async def test_blocked_call_trace_has_no_turns(pg_pool: asyncpg.Pool) -> None:
    """Fails if a blocked minimal record can't be opened (A6)."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-blocked")
    await stores.calls.finish_call(
        call_id, CallEnded(Resolution.BLOCKED, EndedBy.AGENT, T0, was_answered=False)
    )
    trace = await PostgresCallReadModel(pg_pool).call_trace(call_id)
    assert (trace.call.was_answered, trace.call.resolution, trace.call.ended_by) == (
        False,
        Resolution.BLOCKED,
        EndedBy.AGENT,
    )
    assert (trace.turns, trace.decisions, trace.llm_calls, trace.events) == ((), (), (), ())
    assert trace.call.turn_count == 0


async def test_llm_rows_with_null_and_text_output_round_trip(pg_pool: asyncpg.Pool) -> None:
    """Fails if a timed-out row (output None) or a Responder row (str output) breaks the trace."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-llm")
    timed_out = llm_call_record(llm_call_id="llm-1", output=None, result="timeout")
    spoken = llm_call_record(llm_call_id="llm-2", role="responder", output="Who is calling?")
    structured = llm_call_record(llm_call_id="llm-3", output={"purpose": "delivery"})
    for record in (timed_out, spoken, structured):
        await stores.calls.append_llm_call(call_id, record)

    trace = await PostgresCallReadModel(pg_pool).call_trace(call_id)
    assert trace.llm_calls == (timed_out, spoken, structured)


async def test_unknown_event_kind_passes_through_raw(pg_pool: asyncpg.Pool) -> None:
    """Fails if the trace reader decodes events and chokes on old/unknown kinds (L40)."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-old")
    await pg_pool.execute(
        "INSERT INTO call_events (event_id, call_id, kind, payload, occurred_at)"
        " VALUES ('ev-1', $1, 'RetiredEvent', $2, $3)",
        call_id,
        {"x": 1},
        T0,
    )
    trace = await PostgresCallReadModel(pg_pool).call_trace(call_id)
    assert len(trace.events) == 1
    event = trace.events[0]
    assert (event.event_id, event.kind, event.payload, event.occurred_at) == (
        "ev-1",
        "RetiredEvent",
        {"x": 1},
        T0,
    )
    assert event.seq > 0


async def test_non_object_event_payload_fails_naming_it(pg_pool: asyncpg.Pool) -> None:
    """Fails if a stored payload that isn't a JSON object is passed on mistyped, unnoticed."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-bad")
    await pg_pool.execute(
        "INSERT INTO call_events (event_id, call_id, kind, payload) VALUES ('ev-1', $1, 'X', $2)",
        call_id,
        [1, 2],
    )
    with pytest.raises(ValueError, match=r"call_events\.payload.*ev-1"):
        await PostgresCallReadModel(pg_pool).call_trace(call_id)


async def test_trace_includes_spans_notices_and_label_history(pg_pool: asyncpg.Pool) -> None:
    """Fails if the detail drops spans, the call's notices, post-call output or label history."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-full")
    other = await _open(stores, "call-other", T0 - timedelta(hours=1))
    await stores.calls.append_turn(call_id, _turn(1, Speaker.AGENT, "Hello."))
    await stores.calls.append_turn(call_id, _turn(2, Speaker.CALLER, "Parcel for Asha."))
    await stores.calls.append_decision(call_id, decision_record(1, actions=("save_message",)))
    notice = OwnerNotice(
        "notice-1",
        NoticeKind.MESSAGE,
        "Delivery: parcel at the gate",
        "+919800000001",
        ("delivery",),
        None,
        (),
    )
    importance = Importance(0.4, Relationship.DELIVERY, Need.ROUTINE, ("delivery at gate",))
    await stores.calls.finish_call(
        call_id,
        CallEnded(
            Resolution.MESSAGE_SAVED,
            EndedBy.AGENT,
            T0 + timedelta(minutes=1),
            importance=importance,
            notices=NoticeOutcome((notice,), None),
        ),
    )
    await pg_pool.execute(
        "UPDATE calls SET summary_line = 'Parcel', summary = 'A parcel came.',"
        " category = 'delivery', entities = $2, cost_usd = 0.0042 WHERE call_id = $1",
        call_id,
        {"courier": "BlueDart"},
    )
    tracer = PostgresTracer(pg_pool)
    with bind_call(call_id, "v1"):
        async with (
            tracer.span("call.event", kind="CallerTurnFinal"),
            tracer.span("screener.extract") as inner,
        ):
            inner.error("timeout: slow")
    with bind_call(other, "v1"):
        async with tracer.span("other.call"):
            pass
    await tracer.flush()
    await stores.labels.label(call_id, Verdict.FAIL, "too slow", "asha")
    await stores.labels.label(call_id, Verdict.PASS, "ok on rerun", "ravi")

    trace = await PostgresCallReadModel(pg_pool).call_trace(call_id)

    assert [s.name for s in trace.spans] == ["call.event", "screener.extract"]
    outer, inner_span = trace.spans
    assert inner_span.parent_span_id == outer.span_id
    assert (inner_span.error, outer.attributes) == ("timeout: slow", {"kind": "CallerTurnFinal"})
    assert len(trace.notices) == 1
    stored_notice = trace.notices[0]
    assert (stored_notice.notice_id, stored_notice.kind) == (
        "notice-1",
        "message",
    )
    assert (stored_notice.text, stored_notice.flags, stored_notice.seen_at) == (
        "Delivery: parcel at the gate",
        ("delivery",),
        None,
    )
    assert [(lab.verdict, lab.labeller) for lab in trace.labels] == [
        (Verdict.FAIL, "asha"),
        (Verdict.PASS, "ravi"),
    ]
    assert trace.call.latest_label == trace.labels[-1]
    assert (trace.summary, trace.entities) == ("A parcel came.", {"courier": "BlueDart"})
    assert trace.importance_reasons == ["delivery at gate"]
    assert (trace.relationship, trace.need) == ("delivery", "routine")
    assert (trace.call.summary_line, trace.call.category) == ("Parcel", "delivery")
    assert trace.call.cost_usd == pytest.approx(0.0042)
    assert trace.call.importance_score == pytest.approx(0.4)
    assert [t.speaker for t in trace.turns] == [Speaker.AGENT, Speaker.CALLER]
    assert trace.decisions == (decision_record(1, actions=("save_message",)),)
    assert trace.call.turn_count == 2


async def test_saved_message_shown_as_stored(pg_pool: asyncpg.Pool) -> None:
    """Fails if the call's saved message is missing from the detail."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-msg")
    stored = {"who": "Ravi", "what": "call back", "callback_e164": None}
    await pg_pool.execute("UPDATE calls SET saved_message = $2 WHERE call_id = $1", call_id, stored)
    trace = await PostgresCallReadModel(pg_pool).call_trace(call_id)
    assert trace.saved_message == stored


async def test_trace_includes_only_this_calls_eval_scores(pg_pool: asyncpg.Pool) -> None:
    """Fails if the trace view's automatic checks are missing, out of order, or include another
    call's scores (the review: this query had no database test)."""
    from receptionist.adapters.postgres.eval_scores import PostgresEvalScores
    from receptionist.brain.ports.storage import CheckVerdict, EvalScore

    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-scored")
    other = await _open(stores, "call-other-scored")
    await PostgresEvalScores(pg_pool).save_scores(
        (
            EvalScore("s1", call_id, "said_did_match", CheckVerdict.PASS, "", T0),
            EvalScore("s2", call_id, "ai_disclosure", CheckVerdict.FAIL, "no disclosure", T0),
            EvalScore("s3", other, "ai_disclosure", CheckVerdict.PASS, "", T0),
        )
    )
    trace = await PostgresCallReadModel(pg_pool).call_trace(call_id)
    assert [(s.check_name, s.verdict) for s in trace.eval_scores] == [
        ("ai_disclosure", CheckVerdict.FAIL),
        ("said_did_match", CheckVerdict.PASS),
    ]


async def test_call_trace_unknown_id_raises_key_error(pg_pool: asyncpg.Pool) -> None:
    """Fails if a missing call returns an empty trace instead of a not-found the API can map."""
    with pytest.raises(KeyError, match="call-missing"):
        await PostgresCallReadModel(pg_pool).call_trace(CallId("call-missing"))


async def test_contact_name_joined_for_saved_contact(pg_pool: asyncpg.Pool) -> None:
    """Fails if a saved contact's call lists without the contact's name."""
    stores = _stores(pg_pool)
    await stores.contacts.upsert_contacts(
        [ContactImportRow("Ravi Kumar", (NumberE164("+919800000002"),), None, (), False, None)]
    )
    contact = await stores.contacts.find_by_number(NumberE164("+919800000002"))
    assert contact is not None
    await _open(stores, "call-ravi", number="+919800000002", contact_id=contact.contact_id)
    await _open(stores, "call-anon", T0 - timedelta(minutes=1), number=None)
    rows = (await PostgresCallReadModel(pg_pool).list_calls(CallListFilter())).rows
    assert [(r.call_id, r.contact_id, r.contact_name) for r in rows] == [
        ("call-ravi", contact.contact_id, "Ravi Kumar"),
        ("call-anon", None, None),
    ]
    assert (rows[1].number_e164, rows[1].raw_number) == (None, "anonymous")


async def test_driver_failure_is_typed_storage_error(pg_pool: asyncpg.Pool) -> None:
    """Fails if a closed pool leaks an asyncpg error instead of the port's storage error."""
    from receptionist.brain.ports.storage import TransientStorageError

    reader = PostgresCallReadModel(pg_pool)
    await pg_pool.close()
    with pytest.raises(TransientStorageError, match="list_calls"):
        await reader.list_calls(CallListFilter())
    with pytest.raises(TransientStorageError, match="call_trace"):
        await reader.call_trace(CallId("call-a"))


def test_filter_limit_outside_1_to_200_rejected() -> None:
    """Fails if a caller can request an unbounded page."""
    with pytest.raises(ValueError, match="limit"):
        CallListFilter(limit=201)
    with pytest.raises(ValueError, match="limit"):
        CallListFilter(limit=0)
    assert CallListFilter(limit=200).limit == 200


def test_filter_naive_times_rejected() -> None:
    """Fails if a naive datetime slips into a UTC window and shifts it by the server's zone."""
    naive = datetime(2026, 11, 13, 10, 0)
    with pytest.raises(ValueError, match="started_from"):
        CallListFilter(started_from=naive)
    with pytest.raises(ValueError, match="started_to"):
        CallListFilter(started_to=naive)
    with pytest.raises(ValueError, match="before"):
        CallListFilter(before=(naive, CallId("call-a")))


async def test_spans_with_equal_start_order_by_span_id(pg_pool: asyncpg.Pool) -> None:
    """Fails if spans that started in the same microsecond come back in an unstable order."""
    stores = _stores(pg_pool)
    call_id = await _open(stores, "call-ties")
    for span_id in ("span-c", "span-a", "span-b"):
        await pg_pool.execute(
            "INSERT INTO spans (span_id, call_id, name, started_at) VALUES ($1, $2, 'tie', $3)",
            span_id,
            call_id,
            T0,
        )

    trace = await PostgresCallReadModel(pg_pool).call_trace(call_id)

    assert [span.span_id for span in trace.spans] == ["span-a", "span-b", "span-c"]


async def test_active_rings_meet_recent_ring_contract(pg_pool: asyncpg.Pool) -> None:
    """Fails if durable recent rings lose call outcomes or differ from the API double's window."""
    from tests.contracts.ring_reader_contract import SINCE, contract_recent_rings, rings

    await pg_pool.execute(
        "INSERT INTO calls"
        " (call_id, raw_number, config_version, started_at, resolution, ended_by, ended_at)"
        " VALUES ('c1', 'x', 'v1', $1, 'message_saved', 'agent', $2)",
        SINCE,
        SINCE + timedelta(minutes=2),
    )
    for ring in rings():
        await pg_pool.execute(
            "INSERT INTO owner_rings"
            " (ring_id, call_id, attempt, card, status, created_at, answered_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7)",
            ring.ring_id,
            ring.call_id,
            ring.attempt,
            dict(ring.card),
            ring.status.value,
            ring.created_at,
            ring.answered_at,
        )
    await contract_recent_rings(PostgresCallReadModel(pg_pool))


async def test_recent_notices_meet_notice_reader_contract(pg_pool: asyncpg.Pool) -> None:
    """Fails if the durable console list differs from the API double's window, order or limit."""
    from tests.contracts.notice_reader_contract import contract_recent_notices, notices

    for notice in notices():
        await pg_pool.execute(
            "INSERT INTO owner_notices (notice_id, call_id, number_e164, kind, text, flags,"
            " brief, options, created_at, seen_at, superseded_at, response, response_reply)"
            " VALUES ($1, $2, $3, $4, $5, $6, NULL, $7, $8, $9, $10, $11, $12)",
            notice.notice_id,
            notice.call_id,
            notice.number_e164,
            notice.kind.value,
            notice.text,
            list(notice.flags),
            [option.value for option in notice.options],
            notice.created_at,
            notice.seen_at,
            notice.superseded_at,
            notice.response.value if notice.response else None,
            notice.response_reply,
        )
    await contract_recent_notices(PostgresCallReadModel(pg_pool))


async def test_simulator_reads_meet_contract(pg_pool: asyncpg.Pool) -> None:
    """Fails if the durable picker or transcript differ from the API double's contract."""
    from tests.contracts.simulator_reader_contract import (
        contacts,
        contract_simulator_reads,
        stored_decisions,
        transcript,
    )

    for contact in reversed(contacts()):  # insertion order must not decide the order
        await pg_pool.execute(
            "INSERT INTO contacts (contact_id, display_name) VALUES ($1, $2)",
            contact.contact_id,
            contact.display_name,
        )
        for number in reversed(contact.numbers_e164):
            await pg_pool.execute(
                "INSERT INTO contact_phones (number_e164, contact_id, source)"
                " VALUES ($1, $2, 'import')",
                number,
                contact.contact_id,
            )
    expected = transcript()
    await pg_pool.execute(
        "INSERT INTO calls"
        " (call_id, raw_number, config_version, started_at, resolution, ended_by, ended_at)"
        " VALUES ($1, 'x', 'v1', $2, $3, $4, $2)",
        expected.call_id,
        expected.ended_at,
        expected.resolution.value if expected.resolution else None,
        expected.ended_by.value if expected.ended_by else None,
    )
    for turn in expected.turns:
        await pg_pool.execute(
            "INSERT INTO call_turns"
            " (turn_seq, call_id, turn_index, speaker, text, language, was_interrupted, latency_ms)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            turn.turn_seq,
            expected.call_id,
            turn.turn_index,
            turn.speaker.value,
            turn.text,
            turn.language,
            turn.was_interrupted,
            dict(turn.latency_ms),
        )
    from receptionist.adapters.postgres.calls import PostgresCallStore
    from tests.adapters.postgres.conftest import STORE_POLICY

    calls = PostgresCallStore(pg_pool, STORE_POLICY)
    for decision in reversed(stored_decisions()):  # write order must not decide "latest"
        await calls.append_decision(expected.call_id, decision)
    await contract_simulator_reads(PostgresCallReadModel(pg_pool))


async def test_worker_last_seen_meets_contract(pg_pool: asyncpg.Pool) -> None:
    """Fails if the durable heartbeat read differs from the API double's contract."""
    from tests.contracts.worker_status_contract import contract_worker_last_seen, heartbeats

    for worker_id, agent_name, last_seen_at in heartbeats():
        await pg_pool.execute(
            "INSERT INTO worker_status (worker_id, agent_name, last_seen_at) VALUES ($1, $2, $3)",
            worker_id,
            agent_name,
            last_seen_at,
        )
    await contract_worker_last_seen(PostgresCallReadModel(pg_pool))


async def test_review_callers_read_number_words_outcome_and_count(pg_pool: asyncpg.Pool) -> None:
    """Fails if a review card's caller block reads the wrong turn (it must be the caller's
    longest line, cut to 240 characters), drops the outcome or the call count, or invents a
    block for a call that doesn't exist."""
    from receptionist.brain.ports.read_model import ReviewCaller

    started = datetime(2026, 11, 17, 10, 42, tzinfo=UTC)
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, number_e164, config_version, started_at,"
        " resolution) VALUES ('rc-1', 'x', '+919811120430', 'v1', $1, 'message_saved')",
        started,
    )
    long_line = "It's an emergency. " + "x" * 300
    lines = ((1, "agent", "A" * 400), (2, "caller", "Hi"), (3, "caller", long_line))
    for seq, speaker, text in lines:
        await pg_pool.execute(
            "INSERT INTO call_turns (turn_seq, call_id, turn_index, speaker, text, language,"
            " was_interrupted, latency_ms) VALUES ($1, 'rc-1', 1, $2, $3, 'en', false, '{}')",
            seq,
            speaker,
            text,
        )
    await pg_pool.execute(
        "INSERT INTO number_memory (number_e164, call_count) VALUES ('+919811120430', 2)"
    )
    callers = await PostgresCallReadModel(pg_pool).review_callers(
        [CallId("rc-1"), CallId("missing")]
    )
    assert callers == {
        CallId("rc-1"): ReviewCaller(
            CallId("rc-1"),
            NumberE164("+919811120430"),
            long_line[:239] + "…",
            Resolution.MESSAGE_SAVED,
            2,
            started,
        )
    }


async def test_existing_label_without_step_is_call_verdict(pg_pool: asyncpg.Pool) -> None:
    """Fails if a step label (redesign spec §9) replaces the call's verdict in the list or its
    pass/fail filter, or the list can't count the steps labelled so far (latest per step)."""
    stores = _stores(pg_pool)
    call = await _open(stores, "call-steps", T0)
    await stores.labels.label(call, Verdict.PASS, "fine overall", "asha")
    screening = LabelStep(StepKind.SCREENING, "ev-2")
    await stores.labels.label(call, Verdict.FAIL, "over-escalated", "asha", screening)
    await stores.labels.label(call, Verdict.PASS, "ok after all", "asha", screening)
    await stores.labels.label(call, Verdict.PASS, "", "asha", LabelStep(StepKind.DECISION, "3"))
    reader = PostgresCallReadModel(pg_pool)
    row = (await reader.list_calls(CallListFilter())).rows[0]
    assert row.latest_label is not None and row.latest_label.note == "fine overall"
    assert (row.labelled_steps, row.has_failed_step) == (2, False)
    passes = await reader.list_calls(CallListFilter(label=LabelFilter.PASS))
    assert [r.call_id for r in passes.rows] == ["call-steps"]
    history = await stores.labels.history(call)
    assert history[1].step == LabelStep(StepKind.SCREENING, "ev-2")
    assert history[0].step is None


async def test_has_fail_filter_finds_a_failed_step(pg_pool: asyncpg.Pool) -> None:
    """Fails if a call whose latest label on some step is fail can't be found with Has a fail
    while its call verdict is pass, or a step later relabelled pass still counts."""
    stores = _stores(pg_pool)
    failing = await _open(stores, "call-failing-step", T0)
    fixed = await _open(stores, "call-fixed-step", T0 - timedelta(minutes=1))
    await _open(stores, "call-clean", T0 - timedelta(minutes=2))
    await stores.labels.label(failing, Verdict.PASS, "", "asha")
    await stores.labels.label(failing, Verdict.FAIL, "", "asha", LabelStep(StepKind.TURN, "4"))
    await stores.labels.label(fixed, Verdict.FAIL, "", "asha", LabelStep(StepKind.TURN, "2"))
    await stores.labels.label(fixed, Verdict.PASS, "", "asha", LabelStep(StepKind.TURN, "2"))
    page = await PostgresCallReadModel(pg_pool).list_calls(
        CallListFilter(label=LabelFilter.HAS_FAIL)
    )
    assert [r.call_id for r in page.rows] == ["call-failing-step"]
    assert page.rows[0].has_failed_step is True
