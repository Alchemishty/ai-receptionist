"""The pool's error message names the database without its credentials."""

import asyncpg
import pytest

from receptionist.adapters.postgres.pool import PostgresTarget, create_pool, redacted_dsn


async def test_pool_error_has_no_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a pool that can't be created reports the DSN with its user and password, so
    the secret lands in logs and terminals."""

    async def unreachable(*args: object, **kwargs: object) -> asyncpg.Pool:
        raise OSError("connection refused")

    monkeypatch.setattr(asyncpg, "create_pool", unreachable)
    with pytest.raises(RuntimeError) as raised:
        await create_pool(PostgresTarget("postgresql://u:secret@h/db"))
    message = str(raised.value)
    assert message == "could not create a connection pool for postgresql://h/db (OSError)"
    assert "secret" not in message and "u:" not in message


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "postgresql://user:pw@db.example:5432/receptionist",
            "postgresql://db.example:5432/receptionist",
        ),
        ("postgresql://db.example/receptionist", "postgresql://db.example/receptionist"),
        ("postgresql://u:pw@h:5432/db?password=pw&sslmode=require", "postgresql://h:5432/db"),
    ],
)
def test_redacted_dsn_keeps_only_location(url: str, expected: str) -> None:
    """Fails if the redacted DSN keeps the user, password or query string (which can carry
    a password), or drops the host, port or database the operator needs."""
    assert redacted_dsn(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:pa/ss@h/db",  # unescaped "/" in the password
        "postgresql://u:pa#ss@h/db",  # unescaped "#"
        "postgresql://u:1234/x9@h/db",  # parses, but as host "u" port 1234
        "u:secret@h/db",  # no scheme
        "mysql://u:secret@h/db",  # not Postgres
    ],
)
async def test_malformed_dsn_error_echoes_nothing(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if a malformed DATABASE_URL (most often an unescaped character in the password)
    puts any part of the user or password into the error, or escapes as a raw parse error."""

    async def never_called(*args: object, **kwargs: object) -> asyncpg.Pool:
        raise AssertionError("a malformed DSN must not reach the driver")

    monkeypatch.setattr(asyncpg, "create_pool", never_called)
    with pytest.raises(RuntimeError) as raised:
        await create_pool(PostgresTarget(url))
    message = str(raised.value)
    assert message == (
        "could not create a connection pool: DATABASE_URL isn't a valid postgresql:// URL"
        " (check for special characters in the password; percent-encode them)"
    )
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


async def test_pool_error_names_the_cause_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if an untrusted database certificate reads like an unreachable host: the
    operator sees only "could not create a connection pool" and can't tell TLS from DNS
    (found running receptionist-migrate with the wrong CA, Plan 3d Task 1)."""
    import ssl

    async def untrusted(*args: object, **kwargs: object) -> asyncpg.Pool:
        raise ssl.SSLCertVerificationError("certificate verify failed: self-signed certificate")

    monkeypatch.setattr(asyncpg, "create_pool", untrusted)
    with pytest.raises(RuntimeError) as raised:
        await create_pool(PostgresTarget("postgresql://u:secret@h/db"))
    assert str(raised.value) == (
        "could not create a connection pool for postgresql://h/db (SSLCertVerificationError)"
    )
