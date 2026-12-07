"""`check_schema`: the exact migration manifest, compared without DDL (Plan 3d Task 1).

Workers and the public API verify the schema instead of migrating it; only the explicit
`receptionist-migrate` release step writes DDL."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest

from receptionist.adapters.postgres.migrate import (
    SchemaMismatch,
    apply_migrations,
    check_schema,
    migration_manifest,
)
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from tests.adapters.postgres.conftest import MIGRATIONS


def test_manifest_is_the_sorted_file_names_including_lettered_steps() -> None:
    """Fails if the manifest drops lettered files such as 013a or sorts them after 014, so
    a schema missing one still passes as current (an integer max version would)."""
    names = migration_manifest(MIGRATIONS)
    assert names == tuple(sorted(path.name for path in MIGRATIONS.glob("*.sql")))
    assert names.index("013_drop_outcome.sql") + 1 == names.index("013a_notice_response_reply.sql")
    assert names.index("013a_notice_response_reply.sql") < names.index("014_review_application.sql")


def test_manifest_of_an_empty_directory_is_refused(tmp_path: Path) -> None:
    """Fails if a wrong migrations path reads as an empty, trivially matching manifest."""
    with pytest.raises(FileNotFoundError, match="no migrations"):
        migration_manifest(tmp_path)


@pytest.fixture
async def empty_schema(database_url: str, pg_schema: object) -> AsyncIterator[asyncpg.Pool]:
    """A pool on a brand-new, unmigrated schema (`pg_schema` creates the extensions)."""
    schema = f"test_check_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await admin.close()
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        yield pool
    finally:
        await pool.close()
        admin = await asyncpg.connect(database_url)
        try:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            await admin.close()


async def _tables(pool: asyncpg.Pool) -> list[str]:
    rows = await pool.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    )
    return sorted(r["table_name"] for r in rows)


pytestmark = pytest.mark.db


async def test_current_schema_passes(pg_pool: asyncpg.Pool) -> None:
    """Fails if a database migrated by exactly this release is refused."""
    await check_schema(pg_pool, MIGRATIONS)


async def test_never_migrated_database_is_named_and_left_untouched(
    empty_schema: asyncpg.Pool,
) -> None:
    """Fails if checking an empty database creates `schema_migrations` (DDL from a worker)
    or reports something other than the missing metadata table."""
    with pytest.raises(SchemaMismatch, match="schema_migrations table is missing"):
        await check_schema(empty_schema, MIGRATIONS)
    assert await _tables(empty_schema) == []


async def test_older_schema_names_missing_migrations_without_applying_them(
    empty_schema: asyncpg.Pool, tmp_path: Path
) -> None:
    """Fails if a worker starting against an older database migrates it, or the error
    doesn't name what is missing (the operator must run the release migration)."""
    older = tmp_path / "older"
    older.mkdir()
    files = sorted(MIGRATIONS.glob("*.sql"))
    for path in files[:-2]:
        shutil.copy(path, older / path.name)
    await apply_migrations(empty_schema, older)
    tables_before = await _tables(empty_schema)
    with pytest.raises(SchemaMismatch) as raised:
        await check_schema(empty_schema, MIGRATIONS)
    assert raised.value.missing == (files[-2].name, files[-1].name)
    assert raised.value.unexpected == ()
    assert files[-1].name in str(raised.value)
    assert "receptionist-migrate" in str(raised.value)
    assert await _tables(empty_schema) == tables_before
    applied = await empty_schema.fetchval("SELECT count(*) FROM schema_migrations")
    assert applied == len(files) - 2


async def test_newer_schema_names_unknown_migrations(pg_pool: asyncpg.Pool) -> None:
    """Fails if an older image starts against a database a newer release has migrated
    (an unsafe rollback), instead of refusing and naming the unknown migration."""
    await pg_pool.execute("INSERT INTO schema_migrations (name) VALUES ('999_from_newer.sql')")
    try:
        with pytest.raises(SchemaMismatch) as raised:
            await check_schema(pg_pool, MIGRATIONS)
        assert raised.value.missing == ()
        assert raised.value.unexpected == ("999_from_newer.sql",)
        assert "999_from_newer.sql" in str(raised.value)
    finally:
        await pg_pool.execute("DELETE FROM schema_migrations WHERE name = '999_from_newer.sql'")


async def test_malformed_migration_name_is_named(pg_pool: asyncpg.Pool) -> None:
    """Fails if a hand-edited metadata row that isn't a migration file name passes or is
    reported as an ordinary newer migration."""
    await pg_pool.execute("INSERT INTO schema_migrations (name) VALUES ('oops')")
    try:
        with pytest.raises(SchemaMismatch, match=r"malformed.*'oops'"):
            await check_schema(pg_pool, MIGRATIONS)
    finally:
        await pg_pool.execute("DELETE FROM schema_migrations WHERE name = 'oops'")


async def test_malformed_metadata_table_is_named(empty_schema: asyncpg.Pool) -> None:
    """Fails if a `schema_migrations` table without a `name` column escapes as a raw driver
    error rather than a named schema mismatch."""
    await empty_schema.execute("CREATE TABLE schema_migrations (version integer)")
    with pytest.raises(SchemaMismatch, match="malformed"):
        await check_schema(empty_schema, MIGRATIONS)


async def test_check_runs_read_only(pg_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the check's connection can write (so a future edit could slip DDL into a
    worker's startup): it must run inside a read-only transaction."""
    seen: list[bool] = []
    original = asyncpg.connection.Connection.transaction

    def spy(self: asyncpg.Connection, **kwargs: object) -> object:
        seen.append(kwargs.get("readonly") is True)
        return original(self, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "transaction", spy)
    await check_schema(pg_pool, MIGRATIONS)
    assert seen == [True]


async def test_missing_lettered_migration_is_named_even_with_the_newest_applied(
    pg_pool: asyncpg.Pool,
) -> None:
    """Fails if the check compares only the highest version: a database with the newest file
    but without 013a (a hand-repaired or partially restored schema) would pass."""
    lettered = "013a_notice_response_reply.sql"
    await pg_pool.execute("DELETE FROM schema_migrations WHERE name = $1", lettered)
    try:
        with pytest.raises(SchemaMismatch) as raised:
            await check_schema(pg_pool, MIGRATIONS)
        assert (raised.value.missing, raised.value.unexpected) == ((lettered,), ())
    finally:
        await pg_pool.execute("INSERT INTO schema_migrations (name) VALUES ($1)", lettered)
