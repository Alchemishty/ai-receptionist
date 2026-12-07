"""The call's write queue: ordered writes, retries, the outage breaker and the post-call
release (runtime design §7.4)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
import structlog

from receptionist.adapters.fakes.call_runtime import FakeCallStore
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.call.write_queue import WriteQueue
from receptionist.brain.ports.call_runtime import (
    CallOpened,
    EventLogged,
    LlmCallRecorded,
    TurnRecorded,
)
from receptionist.brain.ports.storage import (
    EntryPoint,
    JobKind,
    NewCall,
    PermanentStorageError,
    Speaker,
    TransientStorageError,
    TurnRecord,
)
from receptionist.brain.ports.tracing import Tracer
from receptionist.core import directives
from receptionist.core.call import events as ev
from receptionist.core.call.commands import CallEnded, DecisionRecorded, EnqueuePostCall
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId
from receptionist.core.models import (
    EndedBy,
    IdentityRecord,
    IdentityStatus,
    PurposeCategory,
    Resolution,
    RiskAssessment,
    Verification,
)
from tests.contracts.storage_contract import llm_call_record
from tests.core.factories import claims

CALL = CallId("c1")
T0 = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
FAST = TimeoutConfig(
    db_background_write_ms=100,
    write_attempts=3,
    write_retry_backoff_ms=(5, 10),
    write_probe_ms=20,
    write_drain_seconds=2,
)
OPENED = CallOpened(
    NewCall(CALL, None, "+919990000101", None, "v1", T0, entry_point=EntryPoint.TEXT)
)


def _event(n: int) -> EventLogged:
    return EventLogged(ev.CallerSpeechEnded(event_id=f"e{n}", occurred_at=T0))


def _turn(seq: int) -> TurnRecorded:
    return TurnRecorded(TurnRecord(seq, 1, Speaker.CALLER, "Hello", "en", False, {}))


class _Jobs:
    """A job queue that appends to a shared commit log, so order across stores is visible."""

    def __init__(self, log: list[str], is_failing: bool = False) -> None:
        self.log = log
        self.is_failing = is_failing
        self.payloads: list[Mapping[str, str]] = []

    async def enqueue(self, kind: JobKind, payload: Mapping[str, str]) -> str:
        if self.is_failing:
            raise TransientStorageError("enqueue failed: jobs down")
        self.payloads.append(payload)
        self.log.append(f"enqueue:{kind.value}")
        return "job-1"


class _SlowTurns(FakeCallStore):
    async def append_turn(self, call_id: CallId, turn: TurnRecord) -> None:
        await asyncio.sleep(0.05)
        await super().append_turn(call_id, turn)


@asynccontextmanager
async def _running(
    store: FakeCallStore,
    jobs: _Jobs | None = None,
    timeouts: TimeoutConfig = FAST,
    tracer: Tracer | None = None,
) -> AsyncIterator[WriteQueue]:
    queue = WriteQueue(store, jobs or _Jobs(store.committed), timeouts, tracer=tracer)  # type: ignore[arg-type]  # _Jobs implements only enqueue, all the queue uses
    async with asyncio.TaskGroup() as group:
        queue.attach(group)
        try:
            yield queue
        finally:
            queue.stop()


def _events(logs: list[dict[str, object]], name: str) -> list[dict[str, object]]:
    return [r for r in logs if r["event"] == name]


async def test_post_call_enqueued_after_all_prior_writes() -> None:
    """Fails if the post-call job can be enqueued while earlier turns are still being
    written, so the summary is made from half a call (M11)."""
    store = _SlowTurns()
    async with _running(store) as queue:
        for item in (OPENED, _turn(1), _turn(2)):
            queue.put(item)
        queue.hold_final(EnqueuePostCall())
        queue.release_final()
        await queue.drain()
    assert store.committed == ["create:c1", "append_turn:1", "append_turn:2", "enqueue:post_call"]


async def test_late_llm_row_before_post_call() -> None:
    """Fails if an LLM row that arrives after the call ended (a stream cancelled at hang-up)
    is written after the post-call job, so the summary's cost leaves it out (D1)."""
    store = FakeCallStore()
    record = llm_call_record(llm_call_id="llm-late")
    async with _running(store) as queue:
        queue.put(OPENED)
        queue.hold_final(EnqueuePostCall())
        await queue.drain()
        assert store.committed == ["create:c1"]  # held, not written
        queue.put(LlmCallRecorded(record))
        queue.release_final()
        await queue.drain()
    assert store.committed == ["create:c1", "append_llm_call:llm-late", "enqueue:post_call"]


async def test_release_without_held_item_writes_nothing() -> None:
    """Fails if releasing with nothing held (a blocked number, never answered) enqueues a
    post-call job for a call that must not get one (spec A6)."""
    store = FakeCallStore()
    async with _running(store) as queue:
        queue.put(OPENED)
        queue.release_final()
        await queue.drain()
    assert store.committed == ["create:c1"]


@pytest.mark.parametrize(
    ("error", "attempts"), [("transient", 3), ("permanent", 1)], ids=["transient", "permanent"]
)
async def test_transient_retried_permanent_dropped(error, attempts) -> None:  # type: ignore[no-untyped-def]  # parametrised
    """Fails if a transient error isn't retried up to write_attempts, if a permanent one is
    retried, or if the dropped item isn't named in the log."""
    store = FakeCallStore(method_modes={"append_event": "fail"}, error=error)
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            queue.put(OPENED)
            queue.put(_event(1))
            queue.put(_turn(1))
            await queue.drain()
    assert store.calls.count("append_event:e1") == attempts
    assert store.committed == ["create:c1", "append_turn:1"]
    [dropped] = _events(logs, "write_dropped")
    assert (dropped["item"], dropped["key"], dropped["attempts"]) == ("EventLogged", "e1", attempts)
    assert dropped["log_level"] == "error"


async def test_outage_breaker_probes_then_recovers() -> None:
    """Fails if, during an outage, every item waits out all its attempts (the queue falls
    minutes behind), or if the queue never recovers once the store is back (D14, N8)."""
    store = FakeCallStore()
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            queue.put(OPENED)
            await queue.drain()
            store.fail_next(3 + 9)  # item 1's three attempts, then one probe for items 2-10
            for n in range(1, 13):
                queue.put(_event(n))
            await queue.drain()
    assert store.calls.count("append_event:e1") == 3
    assert [store.calls.count(f"append_event:e{n}") for n in range(2, 11)] == [1] * 9
    assert store.committed == ["create:c1", "append_event:e11", "append_event:e12"]
    assert len(_events(logs, "write_dropped")) == 10
    assert len(_events(logs, "write_breaker_opened")) == 1
    assert len(_events(logs, "write_breaker_closed")) == 1


async def test_probe_is_bounded_by_probe_ms() -> None:
    """Fails if an item during an outage waits the full attempt bound instead of the short
    probe, so a hung database still stalls the queue (N8)."""
    store = FakeCallStore()
    async with _running(store) as queue:
        queue.put(OPENED)
        await queue.drain()
        store.set_mode("append_event", "hang")
        queue.put(_event(1))
        await queue.drain()  # three bounded attempts, then the breaker opens
        started = time.monotonic()
        queue.put(_event(2))
        await queue.drain()
        elapsed_ms = (time.monotonic() - started) * 1000
    assert store.calls.count("append_event:e2") == 1
    assert FAST.write_probe_ms <= elapsed_ms < FAST.db_background_write_ms


async def test_post_call_not_enqueued_logged() -> None:
    """Fails if a call whose writes all fail ends without saying it has no summary, or if
    drain() waits forever on a dead store (review focus 3)."""
    store = FakeCallStore("fail")
    jobs = _Jobs(store.committed, is_failing=True)
    with structlog.testing.capture_logs() as logs:
        async with _running(store, jobs) as queue:
            queue.put(OPENED)
            queue.put(_event(1))
            queue.hold_final(EnqueuePostCall())
            queue.release_final()
            await asyncio.wait_for(queue.drain(), FAST.write_drain_seconds)
    [missing] = _events(logs, "post_call_not_enqueued")
    assert missing["log_level"] == "error"
    assert jobs.payloads == []


async def test_post_call_enqueue_failure_logged() -> None:
    """Fails if a failed post-call enqueue is silent, so the call never gets a summary and
    no one knows why."""
    store = FakeCallStore()
    jobs = _Jobs(store.committed, is_failing=True)
    with structlog.testing.capture_logs() as logs:
        async with _running(store, jobs) as queue:
            queue.put(OPENED)
            queue.put(EnqueuePostCall())
            await queue.drain()
    [missing] = _events(logs, "post_call_not_enqueued")
    assert missing["error_type"] == "TransientStorageError"


async def test_call_not_recorded_skips_rest() -> None:
    """Fails if, after the call row was dropped, every later write is tried and fails on the
    foreign key (one error log per item), instead of one `call_not_recorded`."""
    store = FakeCallStore(method_modes={"create": "fail"}, error="permanent")
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            for item in (OPENED, _event(1), _turn(1), _event(2)):
                queue.put(item)
            await queue.drain()
    assert store.calls == ["create:c1"]
    assert len(_events(logs, "call_not_recorded")) == 1


async def test_put_after_stop_falls_back() -> None:
    """Fails if an LLM row that arrives after the queue stopped (a stream cancelled at the
    very end) is lost instead of written directly, with a warning."""
    store = FakeCallStore()
    record = llm_call_record(llm_call_id="llm-after")
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            queue.put(OPENED)
            await queue.drain()
        queue.put(LlmCallRecorded(record))
        for _ in range(100):
            if "append_llm_call:llm-after" in store.committed:
                break
            await asyncio.sleep(0.01)
    assert store.committed == ["create:c1", "append_llm_call:llm-after"]
    [warning] = _events(logs, "write_after_stop")
    assert (warning["log_level"], warning["item"]) == ("warning", "LlmCallRecorded")


async def test_drain_is_bounded() -> None:
    """Fails if a hung store makes the end of a call wait forever (close() must be bounded
    by write_drain_seconds)."""
    store = FakeCallStore(method_modes={"append_event": "hang"})
    timeouts = TimeoutConfig(db_background_write_ms=10_000, write_drain_seconds=0.1)
    with structlog.testing.capture_logs() as logs:
        async with _running(store, timeouts=timeouts) as queue:
            queue.put(OPENED)
            queue.put(_event(1))
            started = time.monotonic()
            await queue.drain()
            elapsed_seconds = time.monotonic() - started
    assert elapsed_seconds < 0.5
    assert len(_events(logs, "write_drain_timed_out")) == 1


async def test_decision_and_ending_are_written_with_their_snapshot() -> None:
    """Fails if a decision is stored without the identity, risk and purpose it was made on,
    or the call's ending doesn't reach finish_call (owner, 2026-11-15)."""
    store = FakeCallStore()
    identity = IdentityRecord(IdentityStatus.SINGLE_STRONG, Verification.NUMBER_MATCH, (), 0)
    risk = RiskAssessment(0.3, ("urgency",))
    said = claims(purpose=PurposeCategory.PERSONAL, purpose_confidence=0.9)
    decided = DecisionRecorded(
        1, 2, directives.hold_for_owner(), ("r1",), ("org1",), identity, risk, said
    )
    ended = CallEnded(Resolution.CONNECTED, EndedBy.AGENT, T0)
    async with _running(store) as queue:
        for item in (OPENED, decided, ended):
            queue.put(item)
        await queue.drain()
    bundle = await store.store.load_for_post_call(CALL)
    [decision] = bundle.decisions
    assert (decision.decision_seq, decision.turn_index, decision.goal) == (1, 2, "hold_for_owner")
    assert (decision.rules_fired, decision.conflicting_rules) == (("r1",), ("org1",))
    assert (decision.identity_status, decision.verification) == ("single_strong", "number_match")
    assert (decision.risk_score, decision.risk_flags) == (0.3, ("urgency",))
    assert (decision.purpose, decision.purpose_confidence) == ("personal", 0.9)
    assert (bundle.call.resolution, bundle.call.ended_by) == (Resolution.CONNECTED, EndedBy.AGENT)


async def test_decision_without_claims_stores_no_purpose() -> None:
    """Fails if a decision made before any screening (no claims yet) crashes the write or
    invents a purpose."""
    store = FakeCallStore()
    identity = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
    decided = DecisionRecorded(
        1, 0, directives.learn_purpose(), (), (), identity, RiskAssessment(0.0, ()), None
    )
    async with _running(store) as queue:
        queue.put(OPENED)
        queue.put(decided)
        await queue.drain()
    [decision] = (await store.store.load_for_post_call(CALL)).decisions
    assert (decision.purpose, decision.purpose_confidence) == (None, None)


async def test_unexpected_store_error_drops_item_and_keeps_writing() -> None:
    """Fails if a bug-shaped error from a store (not a storage error) kills the consumer,
    so every later write of the call is silently lost."""

    class _Buggy(FakeCallStore):
        async def append_turn(self, call_id: CallId, turn: TurnRecord) -> None:
            raise KeyError("bug")

    store = _Buggy()
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            for item in (OPENED, _turn(1), _event(1)):
                queue.put(item)
            await queue.drain()
    assert store.committed == ["create:c1", "append_event:e1"]
    [dropped] = _events(logs, "write_dropped")
    assert (dropped["error_type"], dropped["attempts"]) == ("KeyError", 1)


def test_backoff_shorter_than_attempts_fails_loudly() -> None:
    """Fails if a config with too few backoff steps is accepted and crashes mid-outage."""
    timeouts = TimeoutConfig(write_attempts=4, write_retry_backoff_ms=(100, 400))
    with pytest.raises(ValueError, match="write_retry_backoff_ms"):
        WriteQueue(FakeCallStore(), _Jobs([]), timeouts)  # type: ignore[arg-type]  # _Jobs implements only enqueue


async def test_permanent_error_during_outage_drops_item_and_keeps_writing() -> None:
    """Fails if a permanent error on a probe (breaker open) escapes the consumer, which
    ends the call's task group and loses every later write (rt-8 review, Critical 2)."""

    class _RejectsTurns(FakeCallStore):
        async def append_turn(self, call_id: CallId, turn: TurnRecord) -> None:
            raise PermanentStorageError("constraint")

    store = _RejectsTurns()
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            queue.put(OPENED)
            await queue.drain()
            store.fail_next(3)  # item e1's three attempts: the breaker opens
            queue.put(_event(1))
            queue.put(_turn(1))  # probed while open: permanent
            queue.put(_event(2))  # probe succeeds: the breaker closes
            await queue.drain()
    assert store.committed == ["create:c1", "append_event:e2"]
    dropped = [(r["item"], r["error_type"]) for r in _events(logs, "write_dropped")]
    assert dropped == [
        ("EventLogged", "TransientStorageError"),
        ("TurnRecorded", "PermanentStorageError"),
    ]


async def test_transient_retries_wait_the_backoff() -> None:
    """Fails if retries after a transient error go out back to back, hammering a database
    that is already failing (rt-8 review, Important 3)."""
    timeouts = TimeoutConfig(write_attempts=3, write_retry_backoff_ms=(40, 80))
    store = FakeCallStore(method_modes={"append_event": "fail"})
    async with _running(store, timeouts=timeouts) as queue:
        queue.put(OPENED)
        await queue.drain()
        started = time.monotonic()
        queue.put(_event(1))
        await queue.drain()
        elapsed_ms = (time.monotonic() - started) * 1000
    assert store.calls.count("append_event:e1") == 3
    assert 120 <= elapsed_ms < 400


async def test_failed_fallback_write_is_logged_not_raised() -> None:
    """Fails if a write after stop() that fails permanently becomes an unobserved task
    exception instead of a `write_dropped` log."""
    store = FakeCallStore()
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            queue.put(OPENED)
            await queue.drain()
        store.set_mode("append_llm_call", "fail")
        store._faults._error = PermanentStorageError  # type: ignore[attr-defined]  # force a permanent failure
        queue.put(LlmCallRecorded(llm_call_record(llm_call_id="llm-x")))
        for _ in range(100):
            if _events(logs, "write_dropped"):
                break
            await asyncio.sleep(0.01)
    [dropped] = _events(logs, "write_dropped")
    assert (dropped["item"], dropped["error_type"]) == ("LlmCallRecorded", "PermanentStorageError")


async def test_crash_in_a_write_never_stops_the_consumer_or_escapes() -> None:
    """Fails if a bug while writing one item (in the queue itself, not the store) kills the
    consumer, so later writes are lost, or escapes a write made after stop() as an
    unobserved task exception."""
    store = FakeCallStore()
    with structlog.testing.capture_logs() as logs:
        async with _running(store) as queue:
            real_write = queue._write  # type: ignore[attr-defined]  # inject a bug into one write

            async def buggy(item: object) -> None:
                if isinstance(item, TurnRecorded):
                    raise RuntimeError("bug")
                await real_write(item)

            queue._write = buggy  # type: ignore[attr-defined,method-assign]  # inject a bug
            for item in (OPENED, _turn(1), _event(1)):
                queue.put(item)
            await queue.drain()
        queue.put(_turn(2))
        for _ in range(100):
            if len(_events(logs, "write_crashed")) == 2:
                break
            await asyncio.sleep(0.01)
    assert store.committed == ["create:c1", "append_event:e1"]
    assert [r["item"] for r in _events(logs, "write_crashed")] == ["TurnRecorded"] * 2


async def test_saved_message_reaches_save_message() -> None:
    """Fails if a `MessageSaved` write isn't routed to `CallStore.save_message` (tr-7 review
    I1), so the message saved at the decision is never durable."""
    from receptionist.core.call.commands import MessageSaved
    from receptionist.core.triage.types import MessageBrief, SavedMessage

    store = FakeCallStore()
    saved = SavedMessage(MessageBrief("Ravi", "the invoice", "+919876543210"), T0)
    async with _running(store) as queue:
        queue.put(OPENED)
        queue.put(MessageSaved(saved))
        await queue.drain()
    assert (await store.store.load_for_post_call(CALL)).saved_message == saved


async def test_mode_notice_pushed_only_when_inserted() -> None:
    """Fails if the finish's mode notices don't reach `on_finished` (so the actor can't push
    them), or a retried finish reports them again (a second push)."""
    from datetime import timedelta

    from receptionist.adapters.fakes.notices import TriageTables
    from receptionist.adapters.fakes.storage import InMemoryCallStore, InMemoryOwnerStore
    from receptionist.brain.ports.storage import FinishResult
    from tests.core.factories import OWNER

    owner = InMemoryOwnerStore()
    await owner.save_profile(OWNER)
    store = FakeCallStore(store=InMemoryCallStore(tables=TriageTables(), owner=owner))
    finished: list[FinishResult] = []
    earlier = CallId("c0")
    await store.store.create(
        NewCall(earlier, None, "x", None, "v1", T0, entry_point=EntryPoint.TEXT)
    )
    first_decline = CallEnded(
        Resolution.MESSAGE_SAVED,
        EndedBy.CALLER_HUNG_UP,
        T0,
        owner_declined_at=T0 - timedelta(minutes=1),
    )
    await store.store.finish_call(earlier, first_decline)
    declined = CallEnded(Resolution.MESSAGE_SAVED, EndedBy.CALLER_HUNG_UP, T0, owner_declined_at=T0)
    queue = WriteQueue(store, _Jobs(store.committed), FAST, finished.append)  # type: ignore[arg-type]  # _Jobs implements only enqueue
    async with asyncio.TaskGroup() as group:
        queue.attach(group)
        queue.put(OPENED)
        queue.put(declined)
        queue.put(declined)
        await queue.drain()
        queue.stop()
    assert [len(f.mode_notices) for f in finished] == [1, 0]


async def test_each_scored_decision_has_explainable_trace() -> None:
    """Fails if per-turn traces omit either score or the contributions behind an action."""
    from receptionist.core.triage.types import Importance, Need, Relationship

    store = FakeCallStore()
    tracer = RecordingTracer()
    identity = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
    decision = DecisionRecorded(
        1,
        2,
        directives.hold_for_owner(),
        (),
        (),
        identity,
        RiskAssessment(0, ()),
        claims(),
        importance=Importance(
            0.75, Relationship.UNKNOWN, Need.ACT_NOW, ("identity:30", "act_now:+45")
        ),
        resolution_score=0.5,
    )
    async with _running(store, tracer=tracer) as queue:
        queue.put(OPENED)
        queue.put(decision)
        await queue.drain()
    [span] = tracer.spans
    assert span.name == "policy.score"
    assert span.attributes["attention_points"] == 75
    assert span.attributes["resolution_points"] == 50
    assert span.attributes["components"] == "identity:30; act_now:+45"
    assert span.attributes["turn_index"] == 2


async def test_score_trace_error_cannot_drop_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if an observability failure loses the durable scored decision."""
    from unittest.mock import Mock

    from receptionist.core.triage.types import Importance, Need, Relationship

    store = FakeCallStore()
    tracer = RecordingTracer()
    monkeypatch.setattr(tracer, "span", Mock(side_effect=RuntimeError("tracer down")))
    decision = DecisionRecorded(
        1,
        2,
        directives.hold_for_owner(),
        (),
        (),
        IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0),
        RiskAssessment(0, ()),
        claims(),
        importance=Importance(0.75, Relationship.UNKNOWN, Need.ACT_NOW, ()),
    )
    async with _running(store, tracer=tracer) as queue:
        queue.put(OPENED)
        queue.put(decision)
        await queue.drain()
    assert len((await store.store.load_for_post_call(CALL)).decisions) == 1
