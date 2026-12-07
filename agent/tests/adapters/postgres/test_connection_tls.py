"""Every Postgres connection kind (the query pool and each dedicated listener) uses the same
target: one certificate-verifying TLS context and pool size (Plan 3d Task 1)."""

from __future__ import annotations

import asyncio
import ssl
from pathlib import Path
from typing import cast

import asyncpg
import certifi
import pytest

from receptionist.adapters.postgres.change_feed import PostgresChangeFeed
from receptionist.adapters.postgres.directory import PostgresDirectorySource
from receptionist.adapters.postgres.owner_rings import PostgresOwnerAnswers
from receptionist.adapters.postgres.pool import (
    DatabaseTlsError,
    PostgresTarget,
    connect_listener,
    create_pool,
)

CA_BUNDLE = Path(certifi.where())  # any readable PEM bundle serves as a trusted root here


class _Captured:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []


@pytest.fixture
def captured_connects(monkeypatch: pytest.MonkeyPatch) -> _Captured:
    """Records the keyword arguments of every asyncpg.connect, then refuses the connection
    (so no test here touches a network)."""
    captured = _Captured()

    async def refuse(*args: object, **kwargs: object) -> asyncpg.Connection:
        captured.calls.append(dict(kwargs))
        raise OSError("connection refused (test)")

    monkeypatch.setattr(asyncpg, "connect", refuse)
    return captured


def _assert_verifying(context: object) -> None:
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_target_with_root_cert_builds_a_verifying_context() -> None:
    """Fails if a configured root certificate yields a context that skips certificate or
    hostname verification, so a hosted database could be impersonated."""
    _assert_verifying(PostgresTarget("postgresql://h/db", ssl_root_cert=CA_BUNDLE).ssl_context())


def test_target_without_root_cert_leaves_tls_to_the_driver() -> None:
    """Fails if local plaintext test databases suddenly need a certificate."""
    assert PostgresTarget("postgresql://localhost/db").ssl_context() is None


def test_unreadable_root_cert_is_named(tmp_path: Path) -> None:
    """Fails if a missing CA file fails later as an opaque handshake error instead of naming
    the file at startup."""
    missing = tmp_path / "absent.pem"
    with pytest.raises(DatabaseTlsError, match=r"absent\.pem"):
        PostgresTarget("postgresql://h/db", ssl_root_cert=missing).ssl_context()


@pytest.mark.parametrize("size", [0, -1])
def test_pool_size_must_be_positive(size: int) -> None:
    """Fails if a zero or negative pool size is accepted and every query then waits forever."""
    with pytest.raises(ValueError, match="pool_max_size"):
        PostgresTarget("postgresql://h/db", pool_max_size=size)


def test_blank_database_url_is_refused() -> None:
    """Fails if a blank DSN reaches the driver, which then tries a local socket."""
    with pytest.raises(ValueError, match="database_url"):
        PostgresTarget("  ")


async def test_pool_uses_the_targets_tls_and_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the query pool ignores the configured root certificate or pool size."""
    seen: dict[str, object] = {}

    async def fake_create_pool(*args: object, **kwargs: object) -> asyncpg.Pool:
        seen.update(kwargs)
        return cast(asyncpg.Pool, object())

    monkeypatch.setattr(asyncpg, "create_pool", fake_create_pool)
    await create_pool(PostgresTarget("postgresql://h/db", ssl_root_cert=CA_BUNDLE, pool_max_size=2))
    _assert_verifying(seen["ssl"])
    assert seen["max_size"] == 2


async def test_listener_uses_the_targets_tls(captured_connects: _Captured) -> None:
    """Fails if a dedicated LISTEN connection connects without the verifying context."""
    target = PostgresTarget("postgresql://h/db", ssl_root_cert=CA_BUNDLE)
    with pytest.raises(OSError):
        await connect_listener(target, "receptionist-test")
    (call,) = captured_connects.calls
    _assert_verifying(call["ssl"])
    assert call["server_settings"] == {"application_name": "receptionist-test"}


async def test_change_feed_listener_uses_tls(captured_connects: _Captured) -> None:
    """Fails if the browser change feed's listener bypasses the shared TLS settings."""
    feed = PostgresChangeFeed(PostgresTarget("postgresql://h/db", ssl_root_cert=CA_BUNDLE))
    with pytest.raises(OSError):
        await feed.start()
    _assert_verifying(captured_connects.calls[0]["ssl"])


async def test_owner_answers_listener_uses_tls(captured_connects: _Captured) -> None:
    """Fails if owner-ring delivery's listener bypasses the shared TLS settings."""
    not_a_pool = cast(asyncpg.Pool, object())  # start() connects the listener first
    answers = PostgresOwnerAnswers(
        not_a_pool, PostgresTarget("postgresql://h/db", ssl_root_cert=CA_BUNDLE)
    )
    with pytest.raises(OSError):
        await answers.start()
    _assert_verifying(captured_connects.calls[0]["ssl"])


async def test_directory_listener_uses_tls(captured_connects: _Captured) -> None:
    """Fails if the directory snapshot's change listener bypasses the shared TLS settings."""
    not_a_pool = cast(asyncpg.Pool, object())  # changes() connects before using the pool
    source = PostgresDirectorySource(
        not_a_pool, PostgresTarget("postgresql://h/db", ssl_root_cert=CA_BUNDLE)
    )
    changes = source.changes()
    with pytest.raises(OSError):
        await asyncio.wait_for(anext(changes), timeout=5)
    _assert_verifying(captured_connects.calls[0]["ssl"])
