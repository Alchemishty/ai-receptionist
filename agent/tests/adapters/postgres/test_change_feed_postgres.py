"""Real LISTEN/NOTIFY, parsing, and reconnect recovery for browser updates."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import asdict

import asyncpg
import pytest
import structlog.testing

from receptionist.adapters.postgres.change_feed import LISTENER_APPLICATION_NAME, PostgresChangeFeed
from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.brain.ports.live import ChangeEvent, Resync
from tests.contracts.change_feed_contract import (
    CHANGE,
    contract_broadcast_and_unsubscribe,
    contract_overflow_requires_resync,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def feed(database_url: str) -> AsyncIterator[PostgresChangeFeed]:
    changes = PostgresChangeFeed(PostgresTarget(database_url), reconnect_seconds=(0.01,))
    await changes.start()
    try:
        yield changes
    finally:
        await changes.stop()


async def _publish(pool: asyncpg.Pool, change: ChangeEvent) -> None:
    await pool.execute("SELECT pg_notify('ui_changed', $1)", json.dumps(asdict(change)))
    await asyncio.sleep(0.001)  # let the separate listener consume each committed notification


async def test_feed_delivers_committed_change_to_every_subscriber(
    feed: PostgresChangeFeed, pg_pool: asyncpg.Pool
) -> None:
    """Fails if a tab steals another tab's committed update or unsubscribe closes the feed."""

    async def publish(change: ChangeEvent) -> None:
        await _publish(pg_pool, change)

    await contract_broadcast_and_unsubscribe(feed, publish)


async def test_slow_subscriber_gets_resync_not_unbounded_memory(
    feed: PostgresChangeFeed, pg_pool: asyncpg.Pool
) -> None:
    """Fails if overflow drops updates silently or accumulates a tab's backlog without bound."""

    async def publish(change: ChangeEvent) -> None:
        await _publish(pg_pool, change)

    await contract_overflow_requires_resync(feed, publish)


async def test_malformed_payload_skipped(feed: PostgresChangeFeed, pg_pool: asyncpg.Pool) -> None:
    """Fails if invalid notification fields reach tabs or stop delivery of the next valid change."""
    subscription = feed.subscribe()
    read = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)
    with structlog.testing.capture_logs() as logs:
        for payload in (
            "not json",
            "{}",
            '{"table": 3}',
            json.dumps({**asdict(CHANGE), "op": "UPSERT"}),
        ):
            await pg_pool.execute("SELECT pg_notify('ui_changed', $1)", payload)
        await _publish(pg_pool, CHANGE)
        assert await asyncio.wait_for(read, 2) == CHANGE
    assert len([record for record in logs if record["event"] == "ui_change_payload_invalid"]) == 4
    await subscription.aclose()


async def test_listener_reconnects_and_emits_resync(
    feed: PostgresChangeFeed, pg_pool: asyncpg.Pool
) -> None:
    """Fails if losing LISTEN leaves tabs looking live with missed updates or no recovery."""
    subscription = feed.subscribe()
    read = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)
    listener_pid = await pg_pool.fetchval(
        "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
        " AND application_name = $1",
        LISTENER_APPLICATION_NAME,
    )
    assert listener_pid is not None
    await pg_pool.execute("SELECT pg_terminate_backend($1)", listener_pid)
    assert await asyncio.wait_for(read, 3) == Resync("listener_disconnected")
    assert await asyncio.wait_for(anext(subscription), 3) == Resync("listener_reconnected")
    await _publish(pg_pool, CHANGE)
    assert await asyncio.wait_for(anext(subscription), 2) == CHANGE
    await subscription.aclose()


async def test_subscriber_during_outage_sees_disconnected_then_recovery(
    database_url: str, pg_pool: asyncpg.Pool
) -> None:
    """Fails if a new tab says live while Postgres notifications are unavailable."""
    changes = PostgresChangeFeed(PostgresTarget(database_url), reconnect_seconds=(0.1,))
    await changes.start()
    existing = changes.subscribe()
    read = asyncio.create_task(anext(existing))
    await asyncio.sleep(0)
    try:
        pid = await pg_pool.fetchval(
            "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
            " AND application_name = $1",
            LISTENER_APPLICATION_NAME,
        )
        await pg_pool.execute("SELECT pg_terminate_backend($1)", pid)
        assert await asyncio.wait_for(read, 2) == Resync("listener_disconnected")
        new = changes.subscribe()
        assert await asyncio.wait_for(anext(new), 2) == Resync("listener_disconnected")
        assert await asyncio.wait_for(anext(new), 2) == Resync("listener_reconnected")
        await new.aclose()
    finally:
        await existing.aclose()
        await changes.stop()


@pytest.mark.parametrize("backoff", [(), (0,), (-1,), (float("nan"),), (float("inf"),)])
def test_invalid_reconnect_backoff_names_the_input(backoff: tuple[float, ...]) -> None:
    """Fails if malformed backoff creates a busy reconnect loop or a silently hung listener."""
    with pytest.raises(ValueError, match="reconnect_seconds"):
        PostgresChangeFeed(PostgresTarget("postgresql://unused"), reconnect_seconds=backoff)


@pytest.mark.parametrize("failure_type", [OSError, RuntimeError])
async def test_reconnect_retries_connection_errors_then_delivers_resync(
    feed: PostgresChangeFeed,
    pg_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[Exception],
) -> None:
    """Fails if a Postgres outage stops the reconnect loop after its first failed attempt."""
    real_connect = asyncpg.connect
    attempts = 0

    async def flaky_connect(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise failure_type("test database offline")
        return await real_connect(*args, **kwargs)

    monkeypatch.setattr("receptionist.adapters.postgres.change_feed.asyncpg.connect", flaky_connect)
    subscription = feed.subscribe()
    read = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)
    pid = await pg_pool.fetchval(
        "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
        " AND application_name = $1",
        LISTENER_APPLICATION_NAME,
    )
    with structlog.testing.capture_logs() as logs:
        await pg_pool.execute("SELECT pg_terminate_backend($1)", pid)
        assert await asyncio.wait_for(read, 2) == Resync("listener_disconnected")
        assert await asyncio.wait_for(anext(subscription), 2) == Resync("listener_reconnected")
    assert [
        record["error_type"]
        for record in logs
        if record["event"] == "ui_change_listener_reconnect_failed"
    ] == [failure_type.__name__, failure_type.__name__]
    assert attempts == 3
    await _publish(pg_pool, CHANGE)
    assert await asyncio.wait_for(anext(subscription), 2) == CHANGE
    await subscription.aclose()


async def test_stop_cancels_an_inflight_reconnect_without_retry(
    feed: PostgresChangeFeed, pg_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if retry error handling swallows cancellation and prevents listener shutdown."""
    attempting = asyncio.Event()
    cancelled = asyncio.Event()
    attempts = 0

    async def blocking_connect(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        attempting.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(
        "receptionist.adapters.postgres.change_feed.asyncpg.connect", blocking_connect
    )
    pid = await pg_pool.fetchval(
        "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
        " AND application_name = $1",
        LISTENER_APPLICATION_NAME,
    )
    await pg_pool.execute("SELECT pg_terminate_backend($1)", pid)
    await asyncio.wait_for(attempting.wait(), 2)
    await asyncio.wait_for(feed.stop(), 1)
    assert cancelled.is_set()
    assert attempts == 1
