"""Startup schema handling per process (Plan 3d Task 1): workers and the public API verify
the exact manifest and write no DDL; the release migration is explicit. Every connection's
target comes from `DatabaseSettings`, so TLS can't be dropped by one composition root."""

from __future__ import annotations

import ast
import asyncio
import shutil
import sys
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import asyncpg
import pytest

from receptionist.adapters.postgres.migrate import SchemaMismatch, apply_migrations
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.database.composition import AppEnvironment, DatabaseSettings, SchemaPolicy
from tests.adapters.postgres.conftest import MIGRATIONS

SOURCE = Path(__file__).resolve().parents[2] / "src" / "receptionist"


def test_only_database_composition_builds_connection_targets() -> None:
    """Fails if any module other than `database/composition.py` constructs a PostgresTarget:
    a second construction site could connect without the configured TLS root certificate."""
    offenders = []
    for path in SOURCE.rglob("*.py"):
        if path.relative_to(SOURCE).as_posix() in (
            "database/composition.py",
            "adapters/postgres/pool.py",
        ):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "PostgresTarget":
                offenders.append(str(path.relative_to(SOURCE)))
    assert offenders == []


async def _admin(database_url: str, sql: str) -> None:
    connection = await asyncpg.connect(database_url)
    try:
        await connection.execute(sql)
    finally:
        await connection.close()


async def _tables(database_url: str, schema: str) -> list[str]:
    connection = await asyncpg.connect(database_url)
    try:
        rows = await connection.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = $1", schema
        )
    finally:
        await connection.close()
    return sorted(r["table_name"] for r in rows)


async def _migrate_all_but_last(database_url: str, schema: str, tmp_path: Path) -> None:
    older = tmp_path / "older"
    older.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql"))[:-1]:
        shutil.copy(path, older / path.name)
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, older)
    finally:
        await pool.close()


@pytest.fixture
def older_schema(database_url: str, pg_schema: object, tmp_path: Path) -> Iterator[str]:
    """A schema migrated by the previous release (every file except the newest)."""
    schema = f"test_older_{uuid.uuid4().hex[:8]}"
    asyncio.run(_admin(database_url, f'CREATE SCHEMA "{schema}"'))
    try:
        asyncio.run(_migrate_all_but_last(database_url, schema, tmp_path))
        yield schema
    finally:
        asyncio.run(_admin(database_url, f'DROP SCHEMA "{schema}" CASCADE'))


def _local(database_url: str, schema: str) -> DatabaseSettings:
    """Local settings, which migrate on startup unless the process is a worker."""
    target = PostgresTarget(database_url, schema=schema)
    return DatabaseSettings(AppEnvironment.LOCAL, target, target, SchemaPolicy.MIGRATE)


@pytest.mark.db
def test_job_worker_checks_before_building_a_model(
    database_url: str, older_schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if `receptionist-worker` migrates an older database (DDL from a worker), or
    builds the Anthropic client before discovering the schema is wrong."""
    from receptionist.textmode import cli, composition

    def no_model(*args: object) -> object:
        raise AssertionError("the model was built before the schema check")

    monkeypatch.setattr(composition, "build_model", no_model)
    settings = replace(
        composition.Settings.for_tests(), database=_local(database_url, older_schema)
    )
    tables_before = asyncio.run(_tables(database_url, older_schema))
    with pytest.raises(SchemaMismatch) as raised:
        asyncio.run(cli.run_job_worker(settings, once=True))
    assert raised.value.missing == (sorted(MIGRATIONS.glob("*.sql"))[-1].name,)
    assert asyncio.run(_tables(database_url, older_schema)) == tables_before


@pytest.mark.db
def test_voice_worker_checks_before_registering_with_livekit(
    database_url: str, older_schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if `receptionist-voice worker` registers (or prewarms models) against a wrong
    schema, or migrates it instead of refusing."""
    from receptionist.textmode.composition import Settings
    from receptionist.voice import cli, worker
    from receptionist.voice.composition import VoiceSettings

    settings = VoiceSettings(
        text=replace(Settings.for_tests(), database=_local(database_url, older_schema))
    )
    monkeypatch.setattr(cli.VoiceSettings, "from_environment", classmethod(lambda cls: settings))

    def no_server(settings: object) -> object:
        raise AssertionError("the worker registered before the schema check")

    monkeypatch.setattr(worker, "build_server", no_server)
    monkeypatch.setattr(sys, "argv", ["receptionist-voice", "worker"])
    tables_before = asyncio.run(_tables(database_url, older_schema))
    with pytest.raises(SchemaMismatch):
        cli.run_worker(dev=False)
    assert asyncio.run(_tables(database_url, older_schema)) == tables_before


@pytest.mark.db
def test_public_api_refuses_an_older_schema_without_migrating(
    database_url: str, older_schema: str
) -> None:
    """Fails if the deployed API migrates on startup (only the release step may) or serves
    against a schema that doesn't match its release."""
    from receptionist.api.composition import ApiSettings, build_api

    public = replace(_local(database_url, older_schema), schema_policy=SchemaPolicy.CHECK)
    tables_before = asyncio.run(_tables(database_url, older_schema))
    with pytest.raises(SchemaMismatch):
        asyncio.run(build_api(ApiSettings(public, "http://localhost:3000")))
    assert asyncio.run(_tables(database_url, older_schema)) == tables_before


@pytest.mark.db
def test_local_api_still_migrates_on_startup(database_url: str, older_schema: str) -> None:
    """Fails if local development loses the API's locked automatic migration."""
    from receptionist.api.composition import ApiSettings, build_api

    async def build_and_close() -> None:
        _, close = await build_api(
            ApiSettings(_local(database_url, older_schema), "http://localhost:3000")
        )
        await close()

    asyncio.run(build_and_close())
    assert "schema_migrations" in asyncio.run(_tables(database_url, older_schema))
    pool_check = DatabaseSettings(
        AppEnvironment.LOCAL,
        PostgresTarget(database_url, schema=older_schema),
        PostgresTarget(database_url, schema=older_schema),
        SchemaPolicy.CHECK,
    )
    from receptionist.database.composition import open_pool

    async def check() -> None:
        pool = await open_pool(pool_check)
        await pool.close()

    asyncio.run(check())  # raises if the startup migration left anything unapplied


@pytest.mark.db
def test_room_call_setup_runs_no_migration(database_url: str, older_schema: str) -> None:
    """Fails if each browser voice call migrates the database from its job process (DDL on
    the call's setup path); the worker's parent checked the schema once before registering."""
    from typing import cast

    from livekit import rtc

    from receptionist.textmode.composition import Settings
    from receptionist.voice.composition import VoiceSettings, open_room_call

    settings = VoiceSettings(
        text=replace(Settings.for_tests(), database=_local(database_url, older_schema))
    )
    not_a_room = cast(rtc.Room, object())  # setup stops at the missing owner profile

    async def on_opened(result: object) -> None:
        raise AssertionError("no call should open without an owner profile")

    tables_before = asyncio.run(_tables(database_url, older_schema))
    with pytest.raises(LookupError):
        asyncio.run(open_room_call(settings, not_a_room, None, on_opened))
    assert asyncio.run(_tables(database_url, older_schema)) == tables_before
    applied = asyncio.run(_count_applied(database_url, older_schema))
    assert applied == len(list(MIGRATIONS.glob("*.sql"))) - 1


async def _count_applied(database_url: str, schema: str) -> int:
    connection = await asyncpg.connect(database_url)
    try:
        count: int = await connection.fetchval(f'SELECT count(*) FROM "{schema}".schema_migrations')
        return count
    finally:
        await connection.close()
