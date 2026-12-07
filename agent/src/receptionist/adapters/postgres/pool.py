"""Postgres connections: one `PostgresTarget` (DSN, TLS root certificate, pool size and an
optional schema used to isolate test runs) shared by the query pool and every dedicated
LISTEN connection, so no connection kind can bypass certificate verification."""

from __future__ import annotations

import json
import ssl
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg

DEFAULT_POOL_MAX_SIZE = 5


async def _init_connection(connection: asyncpg.Connection) -> None:
    for type_name in ("json", "jsonb"):
        await connection.set_type_codec(
            type_name, encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
        )


_POSTGRES_SCHEMES = frozenset({"postgresql", "postgres"})
INVALID_DSN = (
    "DATABASE_URL isn't a valid postgresql:// URL"
    " (check for special characters in the password; percent-encode them)"
)


class InvalidDsnError(ValueError):
    """A DSN that can't be parsed safely. The message never echoes any part of it."""

    def __init__(self) -> None:
        super().__init__(INVALID_DSN)


def redacted_dsn(url: str) -> str:
    """The DSN with its scheme, host, port and database only: no user, password or query
    (a query can carry a password). Safe for error messages and logs. Raises
    `InvalidDsnError` (echoing nothing) when the URL isn't a well-formed Postgres URL, e.g.
    an unescaped "/", "#" or "@" in the password, which would misplace the credentials."""
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError for a password fragment parsed as a port
    except ValueError:
        raise InvalidDsnError() from None
    misplaced_credentials = "@" in parts.path or "@" in parts.query or "@" in parts.fragment
    if parts.scheme not in _POSTGRES_SCHEMES or not parts.hostname or misplaced_credentials:
        raise InvalidDsnError()
    location = parts.hostname if port is None else f"{parts.hostname}:{port}"
    return urlunsplit((parts.scheme, location, parts.path, "", ""))


class DatabaseTlsError(ValueError):
    """The configured root certificate can't be loaded."""


@dataclass(frozen=True)
class PostgresTarget:
    """Where and how every connection of one process connects.

    `ssl_root_cert` set: TLS with certificate and hostname verification against that CA
    (public mode requires it). None: the driver's default, for local plaintext databases.
    `schema` isolates test runs; deployed services leave it None (`public`)."""

    database_url: str
    ssl_root_cert: Path | None = None
    pool_max_size: int = DEFAULT_POOL_MAX_SIZE
    schema: str | None = None

    def __post_init__(self) -> None:
        if not self.database_url.strip():
            raise ValueError("database_url: required to connect to Postgres")
        if self.pool_max_size < 1:
            raise ValueError(f"pool_max_size: expected at least 1, got {self.pool_max_size}")

    def ssl_context(self) -> ssl.SSLContext | None:
        if self.ssl_root_cert is None:
            return None
        try:
            # CERT_REQUIRED and check_hostname are this factory's defaults.
            return ssl.create_default_context(cafile=str(self.ssl_root_cert))
        except (OSError, ssl.SSLError) as error:
            raise DatabaseTlsError(
                f"database root certificate {self.ssl_root_cert}: can't be loaded"
                f" ({type(error).__name__})"
            ) from None


async def connect_listener(target: PostgresTarget, application_name: str) -> asyncpg.Connection:
    """A dedicated connection for LISTEN, with the same TLS as the query pool."""
    return await asyncpg.connect(
        target.database_url,
        server_settings={"application_name": application_name},
        ssl=target.ssl_context(),  # None: the driver's default (local plaintext)
    )


async def create_pool(target: PostgresTarget) -> asyncpg.Pool:
    schema = target.schema
    search_path = f'"{schema}", public' if schema else "public"
    try:
        failure = f"could not create a connection pool for {redacted_dsn(target.database_url)}"
    except InvalidDsnError:
        raise RuntimeError(f"could not create a connection pool: {INVALID_DSN}") from None
    ssl_context = target.ssl_context()  # DatabaseTlsError names the file, never the DSN
    try:
        pool = await asyncpg.create_pool(
            target.database_url,
            init=_init_connection,
            server_settings={"search_path": search_path},
            min_size=1,
            max_size=target.pool_max_size,
            ssl=ssl_context,
        )
    except Exception as error:  # Any driver error: name the database, never the credentials.
        # The cause's type (e.g. SSLCertVerificationError vs OSError) carries no secret.
        raise RuntimeError(f"{failure} ({type(error).__name__})") from error
    if pool is None:
        raise RuntimeError(failure)
    return pool
