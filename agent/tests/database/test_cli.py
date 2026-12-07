"""`receptionist-migrate`: the explicit release migration and its `--check` (Plan 3d Task 1)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest

from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.database import cli
from receptionist.database.composition import AppEnvironment, DatabaseSettings, SchemaPolicy
from tests.adapters.postgres.conftest import MIGRATIONS


def test_main_without_database_url_names_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if the release migration silently does nothing (or uses in-memory stores)
    when DATABASE_URL is missing."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setattr("sys.argv", ["receptionist-migrate"])
    with pytest.raises(SystemExit) as raised:
        cli.main()
    assert raised.value.code == 2
    assert "DATABASE_URL: required for receptionist-migrate" in capsys.readouterr().err


@pytest.fixture
async def empty_schema(database_url: str, pg_schema: object) -> AsyncIterator[str]:
    schema = f"test_cli_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        yield schema
    finally:
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


def _settings(
    database_url: str, schema: str, application_url: str | None = None
) -> DatabaseSettings:
    """Migration through `database_url`; the application connects to `application_url`
    (default: the same database)."""
    return DatabaseSettings(
        app_environment=AppEnvironment.LOCAL,
        target=PostgresTarget(application_url or database_url, schema=schema),
        migration_target=PostgresTarget(database_url, schema=schema),
        schema_policy=SchemaPolicy.CHECK,
    )


async def _table_count(database_url: str, schema: str) -> int:
    admin = await asyncpg.connect(database_url)
    try:
        count: int = await admin.fetchval(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = $1", schema
        )
        return count
    finally:
        await admin.close()


@pytest.mark.db
async def test_check_refuses_an_unmigrated_database_without_ddl(
    database_url: str, empty_schema: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if `--check` passes, migrates, or exits zero on a database the release hasn't
    migrated, so a deployment would open starts against a missing schema."""
    assert await cli.run(["--check"], _settings(database_url, empty_schema)) == 1
    assert "schema_migrations table is missing" in capsys.readouterr().err
    assert await _table_count(database_url, empty_schema) == 0


@pytest.mark.db
async def test_migrate_uses_the_migration_url_then_check_passes(
    database_url: str, empty_schema: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if the release migration connects through the application DSN instead of
    MIGRATION_DATABASE_URL, doesn't apply every file, or `--check` then still refuses."""
    unreachable_application = "postgresql://unused.invalid/x"
    settings = _settings(database_url, empty_schema, application_url=unreachable_application)
    assert await cli.run([], settings) == 0
    names = [path.name for path in sorted(MIGRATIONS.glob("*.sql"))]
    assert f"applied {len(names)} migration(s)" in capsys.readouterr().out
    assert await cli.run([], settings) == 0
    assert "schema already current" in capsys.readouterr().out
    checked = _settings(database_url, empty_schema)
    assert await cli.run(["--check"], checked) == 0
    assert f"schema matches this release ({len(names)} migrations)" in capsys.readouterr().out


async def test_unreachable_database_exits_one_with_a_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails if a release step against an unreachable (or wrongly certified) database exits
    zero, or prints a traceback instead of the reason without credentials."""
    target = PostgresTarget("postgresql://u:pw-secret@unused.invalid/x")
    settings = DatabaseSettings(AppEnvironment.LOCAL, target, target, SchemaPolicy.CHECK)
    assert await cli.run(["--check"], settings) == 1
    assert await cli.run([], settings) == 1
    err = capsys.readouterr().err
    assert "could not create a connection pool for postgresql://unused.invalid/x" in err
    assert "pw-secret" not in err


@pytest.mark.db
async def test_failing_migration_file_exits_one_naming_it(
    database_url: str,
    empty_schema: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails if a broken migration file escapes as a raw driver traceback, so the release
    operator can't see which file failed and why (Task 1 review M1)."""
    (tmp_path / "001_broken.sql").write_text("SELECT missing_column_for_test;")
    monkeypatch.setattr("receptionist.database.composition.MIGRATIONS_DIRECTORY", tmp_path)
    assert await cli.run([], _settings(database_url, empty_schema)) == 1
    err = capsys.readouterr().err
    assert "001_broken.sql" in err and "UndefinedColumnError" in err
    assert "Traceback" not in err
