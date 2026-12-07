"""The voice worker's heartbeat row, read by the API's health check."""

from __future__ import annotations

import asyncio
import contextlib
from typing import cast

import asyncpg
import pytest

from receptionist.adapters.postgres.worker_status import PostgresWorkerHeartbeat

pytestmark = pytest.mark.db


async def test_heartbeat_upserts_one_row_per_worker(pg_pool: asyncpg.Pool) -> None:
    """Fails if each beat inserts a new row or a later beat doesn't move last_seen_at."""
    heartbeat = PostgresWorkerHeartbeat(pg_pool, "host-1", "receptionist")
    await heartbeat.beat()
    first = await pg_pool.fetchval("SELECT last_seen_at FROM worker_status")
    await asyncio.sleep(0.01)
    await heartbeat.beat()
    rows = await pg_pool.fetch("SELECT worker_id, agent_name, last_seen_at FROM worker_status")
    assert [(r["worker_id"], r["agent_name"]) for r in rows] == [("host-1", "receptionist")]
    assert rows[0]["last_seen_at"] > first


async def test_worker_heartbeat_loop_beats_until_cancelled(
    pg_pool: asyncpg.Pool, database_url: str, pg_schema
) -> None:
    """Fails if the worker's heartbeat task never writes, or doesn't stop when cancelled."""
    from receptionist.adapters.postgres.pool import PostgresTarget
    from receptionist.voice import composition

    schema, _ = pg_schema
    target = PostgresTarget(database_url, schema=schema)
    task = asyncio.create_task(
        composition.run_worker_heartbeat(target, "host-2", "receptionist", 0.05)
    )
    try:
        async with asyncio.timeout(5):
            while not await pg_pool.fetchval(
                "SELECT count(*) FROM worker_status WHERE worker_id = 'host-2'"
            ):
                await asyncio.sleep(0.02)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert task.cancelled()


def test_heartbeat_requires_worker_id() -> None:
    """Fails if a blank worker id writes an anonymous row that health can't attribute."""
    with pytest.raises(ValueError, match="worker_id"):
        not_a_pool = cast(asyncpg.Pool, object())  # rejected before the pool is used
        PostgresWorkerHeartbeat(not_a_pool, " ", "receptionist")
