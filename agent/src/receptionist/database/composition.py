"""Database composition, shared by every entry point: read the database settings, build the
one `PostgresTarget` each process connects with, and prepare a new pool's schema (migrate
under the existing lock, or check the exact manifest without DDL).

Only this module (and the pool module that defines it) constructs a `PostgresTarget`, so a
composition root can't open a connection that skips the configured TLS root certificate."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import asyncpg

from receptionist.adapters.postgres.migrate import (
    apply_migrations,
    check_schema,
    migration_manifest,
)
from receptionist.adapters.postgres.pool import (
    DEFAULT_POOL_MAX_SIZE,
    INVALID_DSN,
    InvalidDsnError,
    PostgresTarget,
    create_pool,
    redacted_dsn,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
MIGRATIONS_DIRECTORY = REPOSITORY_ROOT / "db" / "migrations"


class AppEnvironment(StrEnum):
    LOCAL = "local"
    PUBLIC_DEMO = "public_demo"


class SchemaPolicy(StrEnum):
    """What a process does to the schema when it opens its pool."""

    MIGRATE = "migrate"  # apply pending migrations under the advisory lock (local only)
    CHECK = "check"  # refuse unless the exact manifest is applied; no DDL


@dataclass(frozen=True)
class DatabaseSettings:
    app_environment: AppEnvironment
    target: PostgresTarget  # every application connection: pool and listeners
    migration_target: PostgresTarget  # the explicit release migration only
    schema_policy: SchemaPolicy

    @classmethod
    def local(cls, database_url: str) -> DatabaseSettings:
        target = PostgresTarget(database_url)
        return cls(AppEnvironment.LOCAL, target, target, SchemaPolicy.MIGRATE)

    def checked(self) -> DatabaseSettings:
        """The same database for a process that must never write DDL (the workers)."""
        return DatabaseSettings(
            self.app_environment, self.target, self.migration_target, SchemaPolicy.CHECK
        )

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] = os.environ) -> DatabaseSettings | None:
        """None when DATABASE_URL is unset in local mode (text mode's in-memory stores).
        Raises ValueError naming the variable for any missing or unsafe input; public mode
        requires verified TLS and never migrates on startup."""
        environment = app_environment(environ)
        is_public = environment is AppEnvironment.PUBLIC_DEMO
        database_url = environ.get("DATABASE_URL", "").strip()
        if not database_url:
            if is_public:
                raise ValueError("DATABASE_URL: required when APP_ENV=public_demo")
            return None
        migration_url = environ.get("MIGRATION_DATABASE_URL", "").strip() or database_url
        _validate_url("DATABASE_URL", database_url, is_public)
        _validate_url("MIGRATION_DATABASE_URL", migration_url, is_public)
        root_cert = _root_cert(environ, is_public)
        pool_max_size = _pool_max_size(environ)
        return cls(
            environment,
            PostgresTarget(database_url, root_cert, pool_max_size),
            PostgresTarget(migration_url, root_cert, pool_max_size),
            SchemaPolicy.CHECK if is_public else SchemaPolicy.MIGRATE,
        )


def app_environment(environ: Mapping[str, str] = os.environ) -> AppEnvironment:
    """APP_ENV: `local` (default) or `public_demo`; anything else is refused by name."""
    raw = environ.get("APP_ENV", AppEnvironment.LOCAL.value).strip()
    try:
        return AppEnvironment(raw)
    except ValueError:
        raise ValueError(f"APP_ENV: expected local or public_demo, got {raw!r}") from None


def _validate_url(variable: str, url: str, is_public: bool) -> None:
    try:
        redacted_dsn(url)
    except InvalidDsnError:
        # INVALID_DSN names DATABASE_URL; the message never echoes the URL itself.
        raise ValueError(INVALID_DSN.replace("DATABASE_URL", variable, 1)) from None
    if is_public:
        modes = parse_qs(urlsplit(url).query).get("sslmode", [])
        if "disable" in modes:
            raise ValueError(f"{variable}: sslmode=disable is refused when APP_ENV=public_demo")


def _root_cert(environ: Mapping[str, str], is_public: bool) -> Path | None:
    raw = environ.get("DATABASE_SSL_ROOT_CERT", "").strip()
    if not raw:
        if is_public:
            raise ValueError(
                "DATABASE_SSL_ROOT_CERT: required when APP_ENV=public_demo"
                " (the database's CA certificate, for verified TLS)"
            )
        return None
    path = Path(raw)
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ValueError(f"DATABASE_SSL_ROOT_CERT: no readable file at {raw}")
    return path


def _pool_max_size(environ: Mapping[str, str]) -> int:
    raw = environ.get("DB_POOL_MAX_SIZE", "").strip()
    if not raw:
        return DEFAULT_POOL_MAX_SIZE
    if not (raw.isascii() and raw.isdigit()) or int(raw) < 1:
        raise ValueError(f"DB_POOL_MAX_SIZE: expected a positive integer, got {raw!r}")
    return int(raw)


async def open_pool(settings: DatabaseSettings) -> asyncpg.Pool:
    """The application pool, its schema prepared by `settings.schema_policy`. Closes the pool
    and re-raises (`SchemaMismatch`, a migration error) if preparation fails."""
    pool = await create_pool(settings.target)
    try:
        if settings.schema_policy is SchemaPolicy.MIGRATE:
            await apply_migrations(pool, MIGRATIONS_DIRECTORY)
        else:
            await check_schema(pool, MIGRATIONS_DIRECTORY)
    except BaseException:
        await pool.close()
        raise
    return pool


class DatabaseCommandFailed(RuntimeError):
    """A release migration or check failed in the database (a broken file, a permission or
    connection loss). The message names the driver error and the failing file."""


def _command_failed(error: asyncpg.PostgresError | OSError) -> DatabaseCommandFailed:
    notes = "; ".join(getattr(error, "__notes__", ()))
    detail = f"{type(error).__name__}: {error}"
    return DatabaseCommandFailed(f"{detail} ({notes})" if notes else detail)


async def migrate_database(settings: DatabaseSettings) -> list[str]:
    """The explicit release migration, through the migration target. Returns the files
    applied (empty when the schema was already current)."""
    pool = await create_pool(settings.migration_target)
    try:
        return await apply_migrations(pool, MIGRATIONS_DIRECTORY)
    except (asyncpg.PostgresError, OSError) as error:
        raise _command_failed(error) from error
    finally:
        await pool.close()


async def check_database(settings: DatabaseSettings) -> int:
    """Verify the application connection sees exactly this release's schema; returns the
    number of migrations. Raises `SchemaMismatch` naming the difference."""
    try:
        pool = await open_pool(settings.checked())
    except (asyncpg.PostgresError, OSError) as error:
        raise _command_failed(error) from error
    await pool.close()
    return len(migration_manifest(MIGRATIONS_DIRECTORY))
