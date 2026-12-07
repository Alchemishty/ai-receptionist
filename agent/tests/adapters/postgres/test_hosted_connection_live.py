"""A real TLS endpoint supports what this application needs (Plan 3d Task 1): verified TLS
on the pool and listeners, prepared statements, session advisory locks, and LISTEN/NOTIFY
that reconnects. A successful SELECT alone proves none of these.

Outside `make check` (marked live). Run against the hosted session endpoint before sharing
a deployment, and against any TLS Postgres when changing connection code:

    HOSTED_DATABASE_URL=postgresql://... DATABASE_SSL_ROOT_CERT=/path/ca.pem \\
      uv run pytest -m live tests/adapters/postgres/test_hosted_connection_live.py -v
"""

from __future__ import annotations

import asyncio
import os
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import certifi
import pytest

from receptionist.adapters.postgres.change_feed import PostgresChangeFeed
from receptionist.adapters.postgres.pool import PostgresTarget, connect_listener, create_pool
from receptionist.brain.ports.live import ChangeEvent, Resync

pytestmark = pytest.mark.live


@pytest.fixture
def target() -> PostgresTarget:
    url = os.environ.get("HOSTED_DATABASE_URL", "").strip()
    root_cert = os.environ.get("DATABASE_SSL_ROOT_CERT", "").strip()
    if not url or not root_cert:
        raise RuntimeError("HOSTED_DATABASE_URL and DATABASE_SSL_ROOT_CERT: both required")
    return PostgresTarget(url, ssl_root_cert=Path(root_cert), pool_max_size=2)


@pytest.fixture
async def pool(target: PostgresTarget) -> AsyncIterator[asyncpg.Pool]:
    created = await create_pool(target)
    try:
        yield created
    finally:
        await created.close()


async def test_pool_connection_is_encrypted(pool: asyncpg.Pool) -> None:
    """Fails if the pool's backend connection isn't using TLS."""
    is_ssl = await pool.fetchval("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
    assert is_ssl is True


async def test_untrusted_root_certificate_is_refused(target: PostgresTarget) -> None:
    """Fails if a connection succeeds against a CA that didn't sign the server certificate
    (verification would then be decorative). The public web roots never sign it here."""
    wrong = PostgresTarget(target.database_url, ssl_root_cert=Path(certifi.where()))
    with pytest.raises(ssl.SSLCertVerificationError):
        await connect_listener(wrong, "receptionist-tls-check")


async def test_prepared_statements_survive_reuse(pool: asyncpg.Pool) -> None:
    """Fails if the endpoint is a transaction pooler that loses prepared statements."""
    async with pool.acquire() as connection:
        statement = await connection.prepare("SELECT $1::int + 1")
        assert [await statement.fetchval(n) for n in (1, 2, 3)] == [2, 3, 4]


async def test_session_advisory_lock_is_held_across_statements(pool: asyncpg.Pool) -> None:
    """Fails if a session advisory lock (the migration lock) isn't held by one session
    between statements, as under transaction pooling."""
    key = "receptionist_tls_check"
    async with pool.acquire() as holder, pool.acquire() as other:
        await holder.execute("SELECT pg_advisory_lock(hashtext($1))", key)
        try:
            await holder.execute("SELECT 1")
            assert await other.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", key) is False
        finally:
            await holder.execute("SELECT pg_advisory_unlock(hashtext($1))", key)


async def _next(subscription: AsyncIterator[ChangeEvent | Resync]) -> ChangeEvent | Resync:
    return await asyncio.wait_for(anext(subscription), timeout=10)


async def test_listen_notify_reconnects_over_tls(
    target: PostgresTarget, pool: asyncpg.Pool
) -> None:
    """Fails if notifications don't arrive on the TLS listener, or the listener doesn't
    reconnect (with a resync) after its backend is terminated."""
    feed = PostgresChangeFeed(target, reconnect_seconds=(0.2,))
    await feed.start()
    subscription = feed.subscribe()
    payload = '{"table": "calls", "op": "INSERT", "id": "tls-check", "call_id": null}'
    try:
        first = asyncio.ensure_future(_next(subscription))  # subscribes on first read
        await asyncio.sleep(0.1)
        await pool.execute("SELECT pg_notify('ui_changed', $1)", payload)
        assert await first == ChangeEvent("calls", "INSERT", "tls-check", None)
        listener = feed._connection  # the dedicated listener; its real backend pid
        assert listener is not None
        pid = await listener.fetchval("SELECT pg_backend_pid()")
        assert await pool.fetchval("SELECT pg_terminate_backend($1)", pid) is True
        assert await _next(subscription) == Resync("listener_disconnected")
        assert await _next(subscription) == Resync("listener_reconnected")
        await pool.execute("SELECT pg_notify('ui_changed', $1)", payload)
        assert await _next(subscription) == ChangeEvent("calls", "INSERT", "tls-check", None)
    finally:
        await subscription.aclose()
        await feed.stop()
