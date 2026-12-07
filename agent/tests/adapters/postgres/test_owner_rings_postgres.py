"""Durable owner answers must survive missed notifications and ambiguous DB responses."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import asdict

import asyncpg
import pytest

from receptionist.adapters.postgres.owner_rings import (
    LISTENER_APPLICATION_NAME,
    PostgresOwnerAnswers,
    PostgresOwnerChannel,
    PostgresRingAnswerStore,
)
from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.brain.ports.live import RingAnswer, RingNotRinging, RingStatus
from receptionist.core.call.commands import HandoffCard
from receptionist.core.call.events import Event, OwnerAnswered
from receptionist.core.ids import CallId
from tests.adapters.postgres.owner_ring_faults import DeliveryFault, FaultPool
from tests.contracts.owner_channel_contract import CONTRACTS as CHANNEL_CONTRACTS
from tests.contracts.owner_channel_contract import ChannelHarness
from tests.contracts.ring_answers_contract import CONTRACTS as ANSWER_CONTRACTS

pytestmark = pytest.mark.db
CARD = HandoffCard("Rahul", "+919990000101", "number_match", "catch up", ())


async def open_call(pool: asyncpg.Pool) -> None:
    await pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('c1', 'x', 'v1', now())"
    )


async def wait_events(events: list[Event], count: int = 1) -> None:
    async with asyncio.timeout(2):
        while len(events) < count:
            await asyncio.sleep(0.005)


async def test_concurrent_answers_one_wins(pg_pool: asyncpg.Pool, database_url: str) -> None:
    """Fails if two tabs both win or one durable answer is submitted more than once."""
    await open_call(pg_pool)
    answers = PostgresOwnerAnswers(pg_pool, PostgresTarget(database_url), retry_seconds=0.01)
    await answers.start()
    channel = PostgresOwnerChannel(pg_pool, answers)
    events: list[Event] = []
    channel.bind(events.append)
    try:
        await channel.ring(CallId("c1"), "r1", 1, CARD)
        store = PostgresRingAnswerStore(pg_pool)
        outcomes = await asyncio.gather(
            store.answer("r1", RingAnswer.ACCEPT),
            store.answer("r1", RingAnswer.DECLINE),
            return_exceptions=True,
        )
        assert sum(isinstance(result, RingStatus) for result in outcomes) == 1
        assert sum(isinstance(result, RingNotRinging) for result in outcomes) == 1
        await wait_events(events)
        await channel.ring(CallId("c1"), "r1", 2, CARD)
        await pg_pool.execute("SELECT pg_notify('owner_answer', 'r1')")
        await asyncio.sleep(0.05)
        assert len(events) == 1
        assert (
            await pg_pool.fetchval(
                "SELECT delivered_at IS NOT NULL FROM owner_rings WHERE ring_id='r1'"
            )
            is True
        )
    finally:
        await channel.aclose()
        await answers.stop()


async def test_answer_during_listener_outage_delivered_once_after_reconnect(
    pg_pool: asyncpg.Pool, database_url: str
) -> None:
    """Fails if an answer written without LISTEN is lost or replayed after reconnect."""
    await open_call(pg_pool)
    answers = PostgresOwnerAnswers(pg_pool, PostgresTarget(database_url), retry_seconds=0.1)
    events: list[Event] = []
    await answers.start()
    channel = PostgresOwnerChannel(pg_pool, answers)
    channel.bind(events.append)
    try:
        await channel.ring(CallId("c1"), "r1", 1, CARD)
        pid = await pg_pool.fetchval(
            "SELECT pid FROM pg_stat_activity"
            " WHERE datname=current_database() AND application_name=$1",
            LISTENER_APPLICATION_NAME,
        )
        await pg_pool.execute("SELECT pg_terminate_backend($1)", pid)
        assert (
            await PostgresRingAnswerStore(pg_pool).answer("r1", RingAnswer.ACCEPT)
            is RingStatus.ACCEPTED
        )
        await wait_events(events)
        await asyncio.sleep(0.2)
        assert events == [OwnerAnswered("r1")]
    finally:
        await channel.aclose()
        await answers.stop()


async def test_register_scans_answer_written_before_registration(
    pg_pool: asyncpg.Pool, database_url: str
) -> None:
    """Fails if the owner answers between durable ring insertion and sink registration."""
    await open_call(pg_pool)
    await pg_pool.execute(
        "INSERT INTO owner_rings (ring_id, call_id, attempt, card, status)"
        " VALUES ('r1', 'c1', 1, $1, 'ringing')",
        asdict(CARD),
    )
    await PostgresRingAnswerStore(pg_pool).answer("r1", RingAnswer.ACCEPT)
    answers = PostgresOwnerAnswers(pg_pool, PostgresTarget(database_url), retry_seconds=0.01)
    await answers.start()
    events: list[Event] = []
    try:
        answers.register("r1", events.append)
        await wait_events(events)
        assert events == [OwnerAnswered("r1")]
    finally:
        await answers.stop()


@pytest.mark.parametrize("contract", CHANNEL_CONTRACTS, ids=lambda item: item.__name__)
async def test_postgres_owner_channel_meets_contract(pg_pool, database_url, contract):
    """Fails if durable rings differ from the fake on retry/cancel or answer routing."""
    await open_call(pg_pool)
    answers = PostgresOwnerAnswers(pg_pool, PostgresTarget(database_url), retry_seconds=0.01)
    await answers.start()
    channel = PostgresOwnerChannel(pg_pool, answers)
    store = PostgresRingAnswerStore(pg_pool)

    async def answer(ring_id):
        with contextlib.suppress(RingNotRinging):
            await store.answer(ring_id, RingAnswer.ACCEPT)

    async def card(ring_id):
        row = await pg_pool.fetchrow(
            "SELECT card FROM owner_rings WHERE ring_id=$1 AND status='ringing'", ring_id
        )
        if row is None:
            return None
        payload = row["card"]
        return HandoffCard(
            payload["caller_label"],
            payload["number_e164"],
            payload["verification"],
            payload["purpose_line"],
            tuple(payload["risk_flags"]),
        )

    try:
        await contract(ChannelHarness(channel, answer, card, answers.unregister))
    finally:
        await channel.aclose()
        await answers.stop()


@pytest.mark.parametrize("contract", ANSWER_CONTRACTS, ids=lambda item: item.__name__)
async def test_postgres_answer_store_meets_contract(pg_pool, contract):
    """Fails if durable answer writes diverge from the fake's atomic first-wins contract."""
    await open_call(pg_pool)
    await pg_pool.execute(
        "INSERT INTO owner_rings (ring_id, call_id, attempt, card, status)"
        " VALUES ('r1', 'c1', 1, '{}', 'ringing'), ('cancelled', 'c1', 1, '{}', 'cancelled')"
    )
    await contract(PostgresRingAnswerStore(pg_pool))


@pytest.mark.parametrize("mode", ["query_reply_lost", "commit_reply_lost", "commit_rolled_back"])
async def test_lost_delivery_responses_neither_drop_nor_duplicate_answers(
    pg_pool, database_url, mode
):
    """Fails if a lost UPDATE reply drops an answer, or uncertain COMMIT replays it to an actor."""
    await open_call(pg_pool)
    fault = DeliveryFault(mode)
    answers = PostgresOwnerAnswers(
        FaultPool(pg_pool, fault), PostgresTarget(database_url), retry_seconds=0.01
    )
    await answers.start()
    events: list[Event] = []
    replacement: list[Event] = []
    channel = PostgresOwnerChannel(pg_pool, answers)
    channel.bind(events.append)
    try:
        await channel.ring(CallId("c1"), "r1", 1, CARD)
        await PostgresRingAnswerStore(pg_pool).answer("r1", RingAnswer.ACCEPT)
        await asyncio.wait_for(fault.failed.wait(), 2)
        marker = await pg_pool.fetchval(
            "SELECT delivered_at IS NOT NULL FROM owner_rings WHERE ring_id='r1'"
        )
        if mode == "query_reply_lost":
            assert events == []
            assert marker is False
        else:
            assert events == [OwnerAnswered("r1")]
            assert marker is (mode == "commit_reply_lost")
            answers.unregister("r1")
            answers.register("r1", replacement.append)
        fault.allow_retry.set()
        async with asyncio.timeout(2):
            while not await pg_pool.fetchval(
                "SELECT delivered_at IS NOT NULL FROM owner_rings WHERE ring_id='r1'"
            ):
                await asyncio.sleep(0.005)
        await wait_events(events)
        await asyncio.sleep(0.05)
        assert events == [OwnerAnswered("r1")]
        assert replacement == []
    finally:
        fault.allow_retry.set()
        await channel.aclose()
        await answers.stop()


async def test_unregister_reregister_during_claim_rolls_back_stale_sink(pg_pool, database_url):
    """Fails if an in-flight claim submits to an actor that unregistered before the query ends."""
    await open_call(pg_pool)
    fault = DeliveryFault("registration_changed")
    fault.allow_retry.set()
    answers = PostgresOwnerAnswers(
        FaultPool(pg_pool, fault), PostgresTarget(database_url), retry_seconds=0.01
    )
    await answers.start()
    original: list[Event] = []
    replacement: list[Event] = []
    channel = PostgresOwnerChannel(pg_pool, answers)
    channel.bind(original.append)

    def replace_registration():
        answers.unregister("r1")
        answers.register("r1", replacement.append)

    fault.on_claim = replace_registration
    try:
        await channel.ring(CallId("c1"), "r1", 1, CARD)
        await PostgresRingAnswerStore(pg_pool).answer("r1", RingAnswer.ACCEPT)
        await wait_events(replacement)
        assert original == []
        assert replacement == [OwnerAnswered("r1")]
    finally:
        await channel.aclose()
        await answers.stop()
