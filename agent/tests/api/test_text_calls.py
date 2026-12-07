"""Typed browser calls run in the API process: real timers, the durable owner phone and
Postgres turns. Each test drives the real registry and composition over the test database."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace

import asyncpg
import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.postgres.owner_rings import PostgresOwnerAnswers, PostgresRingAnswerStore
from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.api.app import create_app
from receptionist.api.composition import TextCallFactory
from receptionist.api.text_calls import TextCallRegistry, TextCallSession
from receptionist.brain.ports.models import ModelRole
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import PurposeCategory
from receptionist.database.composition import DatabaseSettings
from receptionist.textmode.composition import Settings, build_stores, seed_demo_data
from tests.api.conftest import client_for, deps_with
from tests.brain.test_screener import screened

pytestmark = pytest.mark.db
UNKNOWN = "+919990000999"
RAHUL = "+919901627703"
WAIT_SECONDS = 10.0


async def wait_for[T](probe: Callable[[], Awaitable[T | None]], label: str) -> T:
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        value = await probe()
        if value is not None and value is not False:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {label}")


@pytest.fixture
async def answers(pg_pool: asyncpg.Pool, database_url: str) -> AsyncIterator[PostgresOwnerAnswers]:
    owner_answers = PostgresOwnerAnswers(pg_pool, PostgresTarget(database_url))
    await owner_answers.start()
    try:
        yield owner_answers
    finally:
        await owner_answers.stop()


def text_settings(database_url: str, timeouts: TimeoutConfig | None = None) -> Settings:
    return Settings(
        database=DatabaseSettings.local(database_url), timeouts=timeouts or TimeoutConfig()
    )


async def seeded(pg_pool: asyncpg.Pool, database_url: str) -> None:
    await seed_demo_data(await build_stores(text_settings(database_url), pg_pool))


async def registry_for(
    pg_pool: asyncpg.Pool,
    database_url: str,
    answers: PostgresOwnerAnswers,
    model: FakeChatModel,
    timeouts: TimeoutConfig | None = None,
) -> tuple[TextCallRegistry, TextCallFactory]:
    factory = TextCallFactory(text_settings(database_url, timeouts), pg_pool, answers, model)
    return TextCallRegistry(factory.build_session), factory


async def call_row(pg_pool: asyncpg.Pool, call_id: CallId) -> asyncpg.Record | None:
    return await pg_pool.fetchrow("SELECT * FROM calls WHERE call_id = $1", call_id)


async def ended(pg_pool: asyncpg.Pool, call_id: CallId) -> asyncpg.Record | None:
    row = await call_row(pg_pool, call_id)
    return row if row is not None and row["ended_at"] is not None else None


async def test_typed_call_reply_persisted_as_agent_turn(pg_pool, database_url, answers) -> None:
    """Fails if a typed line never reaches the brain, or the receptionist's reply isn't stored
    as an agent turn (the browser reads replies only from stored turns)."""
    await seeded(pg_pool, database_url)
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [screened(purpose=PurposeCategory.DELIVERY, org_name="Swiggy")]
        },
        text=[["Please leave it with security at Gate 2. Does that work?"]],
    )
    registry, factory = await registry_for(pg_pool, database_url, answers, model)
    try:
        started = await registry.start(UNKNOWN)
        assert started.answered

        async def greeting() -> str | None:
            return await pg_pool.fetchval(
                "SELECT text FROM call_turns WHERE call_id = $1 AND speaker = 'agent'",
                started.call_id,
            )

        await wait_for(greeting, "greeting turn")  # a tester types after seeing it
        registry.submit_line(started.call_id, "Hi, Swiggy delivery, where should I leave it?")

        async def agent_reply() -> str | None:
            return await pg_pool.fetchval(
                "SELECT text FROM call_turns WHERE call_id = $1 AND speaker = 'agent'"
                " AND text LIKE '%Gate 2%'",
                started.call_id,
            )

        assert "Gate 2" in await wait_for(agent_reply, "agent reply turn")
        caller = await pg_pool.fetchrow(
            "SELECT turn_index, text FROM call_turns WHERE call_id = $1 AND speaker = 'caller'",
            started.call_id,
        )
        assert (caller["turn_index"], caller["text"]) == (
            1,
            "Hi, Swiggy delivery, where should I leave it?",
        )
        registry.hang_up(started.call_id)
        row = await wait_for(lambda: ended(pg_pool, started.call_id), "call end")
        assert (row["resolution"], row["entry_point"]) == ("unresolved", "text_web")
    finally:
        await registry.aclose()
        await factory.aclose()


async def test_typed_call_silence_ends_on_real_timers(pg_pool, database_url, answers) -> None:
    """Fails if a typed call waits forever for a tester who stopped typing: the silence prompt
    and goodbye must fire from real timers with no request from the browser."""
    await seeded(pg_pool, database_url)
    timeouts = replace(TimeoutConfig(), silence_prompt_seconds=0.2, silence_end_seconds=0.4)
    registry, factory = await registry_for(
        pg_pool, database_url, answers, FakeChatModel(), timeouts
    )
    try:
        started = await registry.start(UNKNOWN)
        row = await wait_for(lambda: ended(pg_pool, started.call_id), "silent call end")
        assert row["ended_by"] == "caller_silent"

        async def removed() -> bool:
            return registry.live_call_count == 0

        await wait_for(removed, "finished call removed from the registry")
        with pytest.raises(KeyError):
            registry.submit_line(started.call_id, "hello?")
    finally:
        await registry.aclose()
        await factory.aclose()


async def test_typed_call_ends_at_the_duration_limit_on_real_timers(
    pg_pool, database_url, answers
) -> None:
    """Fails if a typed call outlives its configured limit (a tab left open would hold a
    capacity slot forever), the goodbye isn't the stored final agent turn, or the end is
    recorded as anything but the agent's (Plan 3d Task 3, shortened limit)."""
    from receptionist.core.fixed_lines import fixed_lines
    from receptionist.textmode.composition import demo_owner

    await seeded(pg_pool, database_url)
    timeouts = replace(TimeoutConfig(), max_call_seconds=1.0, call_limit_goodbye_seconds=0.6)
    registry, factory = await registry_for(
        pg_pool, database_url, answers, FakeChatModel(), timeouts
    )
    try:
        started = await registry.start(UNKNOWN)
        row = await wait_for(lambda: ended(pg_pool, started.call_id), "limited call end")
        assert (row["ended_by"], row["resolution"]) == ("agent", "unresolved")
        last_agent_turn = await pg_pool.fetchval(
            "SELECT text FROM call_turns WHERE call_id = $1 AND speaker = 'agent'"
            " ORDER BY turn_seq DESC LIMIT 1",
            started.call_id,
        )
        assert fixed_lines("en", demo_owner()).call_limit_goodbye in last_agent_turn
    finally:
        await registry.aclose()
        await factory.aclose()


async def test_typed_call_rings_owner_row_and_accept_connects(
    pg_pool, database_url, answers
) -> None:
    """Fails if a typed call's handoff never reaches the durable owner phone, or an Accept
    through the ring route doesn't connect the call (the cross-process answer path)."""
    await seeded(pg_pool, database_url)
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened()]},
        text=[["Hi!"], ["Let me check if he's free."]],
    )
    registry, factory = await registry_for(pg_pool, database_url, answers, model)
    app = create_app(deps_with(rings=PostgresRingAnswerStore(pg_pool), text_calls=registry))
    try:
        started = await registry.start(RAHUL)
        registry.submit_line(started.call_id, "Hey, it's Rahul. Is Aditya around?")

        async def ringing() -> str | None:
            return await pg_pool.fetchval(
                "SELECT ring_id FROM owner_rings WHERE call_id = $1 AND status = 'ringing'",
                started.call_id,
            )

        ring_id = await wait_for(ringing, "ringing owner row")
        async with client_for(app) as http:
            response = await http.post(f"/api/rings/{ring_id}/answer", json={"answer": "accept"})
        assert response.status_code == 200
        row = await wait_for(lambda: ended(pg_pool, started.call_id), "connected call end")
        assert row["resolution"] == "connected"
    finally:
        await registry.aclose()
        await factory.aclose()


async def test_hang_up_while_ringing_cancels_the_owner_ring(pg_pool, database_url, answers) -> None:
    """Fails if a tester hanging up mid-ring leaves the owner's phone ringing for a call that
    is gone, so a late Accept looks like it could still connect."""
    await seeded(pg_pool, database_url)
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened()]},
        text=[["Hi!"], ["Let me check if he's free."]],
    )
    registry, factory = await registry_for(pg_pool, database_url, answers, model)
    try:
        started = await registry.start(RAHUL)
        registry.submit_line(started.call_id, "Hey, it's Rahul. Is Aditya around?")

        async def ringing() -> str | None:
            return await pg_pool.fetchval(
                "SELECT ring_id FROM owner_rings WHERE call_id = $1 AND status = 'ringing'",
                started.call_id,
            )

        ring_id = await wait_for(ringing, "ringing owner row")
        registry.hang_up(started.call_id)
        row = await wait_for(lambda: ended(pg_pool, started.call_id), "hung-up call end")
        assert row["ended_by"] == "caller_hung_up"

        async def ring_status() -> str | None:
            status = await pg_pool.fetchval(
                "SELECT status FROM owner_rings WHERE ring_id = $1", ring_id
            )
            return status if status != "ringing" else None

        assert await wait_for(ring_status, "ring closed") == "cancelled"
    finally:
        await registry.aclose()
        await factory.aclose()


async def test_blocked_number_returns_answered_false(pg_pool, database_url, answers) -> None:
    """Fails if a blocked number is answered (spoken to) from the browser, or its call isn't
    already finished as blocked when start returns (spec A6)."""
    await seeded(pg_pool, database_url)
    stores = await build_stores(text_settings(database_url), pg_pool)
    await stores.blocks.block(NumberE164(UNKNOWN), None)
    registry, factory = await registry_for(pg_pool, database_url, answers, FakeChatModel())
    try:
        started = await registry.start(UNKNOWN)
        assert not started.answered
        row = await call_row(pg_pool, started.call_id)
        assert row is not None and row["resolution"] == "blocked"
        assert (
            await pg_pool.fetchval(
                "SELECT count(*) FROM call_turns WHERE call_id = $1 AND speaker = 'agent'",
                started.call_id,
            )
            == 0
        )
        with pytest.raises(KeyError):
            registry.submit_line(started.call_id, "hello?")
    finally:
        await registry.aclose()
        await factory.aclose()


async def test_no_owner_profile_raises_lookup_error(pg_pool, database_url, answers) -> None:
    """Fails if a typed call before onboarding crashes as a generic error instead of naming the
    missing owner profile (the route maps it to 409)."""
    registry, factory = await registry_for(pg_pool, database_url, answers, FakeChatModel())
    try:
        with pytest.raises(LookupError, match="owner profile"):
            await registry.start(UNKNOWN)
        await seeded(pg_pool, database_url)
        started = await registry.start(UNKNOWN)  # the next call retries the lazy start
        assert started.answered
        registry.hang_up(started.call_id)
    finally:
        await registry.aclose()
        await factory.aclose()


async def test_registry_rejects_blank_lines_and_unknown_calls() -> None:
    """Fails if a blank line becomes an empty caller turn, or a line for a call that isn't
    live is silently dropped instead of raising KeyError."""

    async def never_built() -> TextCallSession:
        raise AssertionError("no call should be built")

    registry = TextCallRegistry(never_built)
    with pytest.raises(KeyError, match="not-a-call"):
        registry.submit_line(CallId("not-a-call"), "hello")
    with pytest.raises(KeyError, match="not-a-call"):
        registry.hang_up(CallId("not-a-call"))
    with pytest.raises(ValueError, match="text"):
        registry.submit_line(CallId("not-a-call"), "   ")


async def test_capacity_spans_transports_and_survives_an_api_restart(
    pg_pool, database_url, answers
) -> None:
    """Fails if one typed call plus one pending voice ticket don't refuse a third start
    (before any session or model work), or a restarted API (a new store over the same
    database) forgets the occupied capacity (Plan 3d Task 4, Review Focus 1, 3)."""
    from receptionist.adapters.postgres.call_admission import PostgresCallAdmission
    from receptionist.brain.call_admission import AdmissionGate
    from receptionist.brain.ports.call_admission import CallCapacityExceeded
    from receptionist.core.call_admission import AdmissionConfig, CallTransport, SlotPhase

    await seeded(pg_pool, database_url)
    config = AdmissionConfig(2, 60, 30)
    store = PostgresCallAdmission(pg_pool, config)
    await store.provision()
    gate = AdmissionGate(store, TimeoutConfig())
    model = FakeChatModel()
    factory = TextCallFactory(text_settings(database_url), pg_pool, answers, model)
    registry = TextCallRegistry(factory.build_session, gate)
    try:
        started = await registry.start(UNKNOWN)
        await wait_for(lambda: call_row(pg_pool, started.call_id), "the first call's row")
        await store.reserve(CallTransport.VOICE_ROOM)  # a pending voice ticket
        calls_before = await pg_pool.fetchval("SELECT count(*) FROM calls")
        with pytest.raises(CallCapacityExceeded):
            await registry.start(RAHUL)
        assert await pg_pool.fetchval("SELECT count(*) FROM calls") == calls_before
        restarted = PostgresCallAdmission(pg_pool, config)  # a new API process's store
        with pytest.raises(CallCapacityExceeded):
            await restarted.reserve(CallTransport.TEXT_WEB)
        registry.hang_up(started.call_id)

        async def freed() -> bool:
            phases = [s.phase for s in await store.slots()]
            return phases.count(SlotPhase.FREE) == 1

        await wait_for(freed, "the typed call's slot released after it closed")
    finally:
        await registry.aclose()
        await factory.aclose()
