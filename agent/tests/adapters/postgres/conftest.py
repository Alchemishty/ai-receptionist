"""One migrated schema per test session; each Postgres test starts from empty tables.

Migrations run once (they dominated the suite's time when run per test). Before each test
every table except `schema_migrations` is truncated, so tests still see a fresh database.
Migrations seed no rows, so an empty table is exactly what a fresh migration leaves.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import asyncpg
import pytest

from receptionist.adapters.postgres.migrate import apply_migrations
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.core.config import PolicyConfig

STORE_POLICY = PolicyConfig("test")  # the mode step's window and counts for the call store

MIGRATIONS = Path(__file__).resolve().parents[4] / "db" / "migrations"


async def _create_migrated_schema(database_url: str, schema: str) -> tuple[str, ...]:
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
        await admin.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        await admin.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await admin.close()
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, MIGRATIONS)
        rows = await pool.fetch(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = $1 AND table_type = 'BASE TABLE'"
            " AND table_name <> 'schema_migrations'",
            schema,
        )
    finally:
        await pool.close()
    return tuple(sorted(r["table_name"] for r in rows))


async def _drop_schema(database_url: str, schema: str) -> None:
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
    finally:
        await admin.close()


@pytest.fixture(scope="session")
def pg_schema(database_url: str) -> Iterator[tuple[str, tuple[str, ...]]]:
    """The session's migrated schema and the tables a test may write to."""
    schema = f"test_{uuid.uuid4().hex[:12]}"
    tables = asyncio.run(_create_migrated_schema(database_url, schema))
    try:
        yield schema, tables
    finally:
        asyncio.run(_drop_schema(database_url, schema))


@pytest.fixture
async def pg_pool(
    database_url: str, pg_schema: tuple[str, tuple[str, ...]]
) -> AsyncIterator[asyncpg.Pool]:
    schema, tables = pg_schema
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        quoted = ", ".join(f'"{table}"' for table in tables)
        await pool.execute(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE")
        yield pool
    finally:
        await pool.close()
