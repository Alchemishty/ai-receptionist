"""Apply db/migrations/*.sql in order, once each, or check that a database has exactly
this release's migrations. A migration can have a Python data step (`DATA_STEPS`, keyed by
file name) that runs right after its file, in the same transaction."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg

from receptionist.adapters.postgres.org_keys import backfill_org_keys

type DataStep = Callable[[asyncpg.pool.PoolConnectionProxy[asyncpg.Record]], Awaitable[None]]

DATA_STEPS: dict[str, DataStep] = {
    "010_org_entities.sql": backfill_org_keys,
}


MIGRATION_NAME = re.compile(r"\d{3}[a-z]?_[a-z0-9_]+\.sql")
MIGRATE_COMMAND = "receptionist-migrate"


def _migration_files(migrations_directory: Path) -> list[Path]:
    files = sorted(migrations_directory.glob("*.sql"))
    if not files:
        raise FileNotFoundError(f"no migrations found in {migrations_directory}")
    return files


def migration_manifest(migrations_directory: Path) -> tuple[str, ...]:
    """This release's migration file names, in the order they apply (013 before 013a)."""
    return tuple(path.name for path in _migration_files(migrations_directory))


class SchemaMismatch(RuntimeError):
    """The database's applied migrations differ from this release's manifest."""

    def __init__(
        self, reason: str, missing: tuple[str, ...] = (), unexpected: tuple[str, ...] = ()
    ) -> None:
        super().__init__(reason)
        self.missing = missing
        self.unexpected = unexpected


async def check_schema(pool: asyncpg.Pool, migrations_directory: Path) -> None:
    """Raise `SchemaMismatch` unless the database has applied exactly this release's
    migrations. Read-only: it never creates `schema_migrations` or applies anything."""
    manifest = migration_manifest(migrations_directory)
    async with pool.acquire() as connection, connection.transaction(readonly=True):
        if await connection.fetchval("SELECT to_regclass('schema_migrations')") is None:
            raise SchemaMismatch(
                "schema_migrations table is missing: the database has never been migrated;"
                f" run {MIGRATE_COMMAND}"
            )
        try:
            rows = await connection.fetch("SELECT name FROM schema_migrations")
        except asyncpg.UndefinedColumnError:
            raise SchemaMismatch("schema_migrations is malformed: it has no name column") from None
    applied = [row["name"] for row in rows]
    malformed = sorted(
        repr(name)
        for name in applied
        if not isinstance(name, str) or not MIGRATION_NAME.fullmatch(name)
    )
    if malformed:
        raise SchemaMismatch(
            f"schema_migrations is malformed: unexpected names {', '.join(malformed)}"
        )
    missing = tuple(name for name in manifest if name not in applied)
    unexpected = tuple(sorted(set(applied) - set(manifest)))
    if not missing and not unexpected:
        return
    parts = []
    if missing:
        parts.append(f"missing {', '.join(missing)} (run {MIGRATE_COMMAND})")
    if unexpected:
        parts.append(
            f"applied by a newer or different release: {', '.join(unexpected)}"
            " (this image doesn't match the database; don't roll back onto it)"
        )
    raise SchemaMismatch(
        f"schema doesn't match this release: {'; '.join(parts)}", missing, unexpected
    )


async def apply_migrations(pool: asyncpg.Pool, migrations_directory: Path) -> list[str]:
    files = _migration_files(migrations_directory)
    applied: list[str] = []
    async with pool.acquire() as connection:
        await connection.execute("SELECT pg_advisory_lock(hashtext('receptionist_migrations'))")
        try:
            async with connection.transaction():
                await connection.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, "
                    "applied_at timestamptz NOT NULL DEFAULT now())"
                )
                done = {
                    r["name"] for r in await connection.fetch("SELECT name FROM schema_migrations")
                }
                for path in files:
                    if path.name in done:
                        continue
                    try:
                        await connection.execute(path.read_text())
                        data_step = DATA_STEPS.get(path.name)
                        if data_step is not None:
                            await data_step(connection)
                    except Exception as error:
                        error.add_note(f"while applying migration {path.name}")
                        raise
                    await connection.execute(
                        "INSERT INTO schema_migrations (name) VALUES ($1)", path.name
                    )
                    applied.append(path.name)
        finally:
            await connection.execute(
                "SELECT pg_advisory_unlock(hashtext('receptionist_migrations'))"
            )
    return applied
