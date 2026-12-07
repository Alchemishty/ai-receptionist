"""Migration 010/010b: companies become entities keyed by the Python normaliser (triage Task 4)."""

import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest

from receptionist.adapters.postgres import migrate
from receptionist.adapters.postgres.migrate import apply_migrations
from receptionist.adapters.postgres.org_keys import backfill_org_keys
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.core.orgs import normalise_org_name
from tests.adapters.postgres.conftest import MIGRATIONS

pytestmark = pytest.mark.db


@asynccontextmanager
async def _schema_before(
    database_url: str, tmp_path: Path, first_new: str
) -> AsyncIterator[asyncpg.Pool]:
    """A fresh schema migrated up to, not including, `first_new`."""
    before = tmp_path / f"before_{first_new}"
    before.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < first_new:
            shutil.copy(path, before / path.name)
    schema = f"test_m010_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before)
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_data_step_runs_once_in_order(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if the org-key backfill runs before 010 (no `name_key` yet), after 010b (the
    NOT NULL key would already have failed), or twice, or isn't registered at all."""
    assert migrate.DATA_STEPS["010_org_entities.sql"] is backfill_org_keys
    seen: list[tuple[bool, bool]] = []

    async def recording(connection: asyncpg.Connection) -> None:
        columns = {
            r["column_name"]
            for r in await connection.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = current_schema() AND table_name = 'orgs'"
            )
        }
        seen.append(("name_key" in columns, "aliases" in columns))
        await backfill_org_keys(connection)

    monkeypatch.setitem(migrate.DATA_STEPS, "010_org_entities.sql", recording)
    async with _schema_before(database_url, tmp_path, "010") as pool:
        applied = await apply_migrations(pool, MIGRATIONS)
        assert applied[:2] == ["010_org_entities.sql", "010b_org_constraints.sql"]
        assert await apply_migrations(pool, MIGRATIONS) == []
    assert seen == [(True, True)]  # after 010 added the key, before 010b dropped aliases


async def test_backfill_keys_use_python_normaliser(database_url: str, tmp_path: Path) -> None:
    """Fails if a stored company key isn't exactly `normalise_org_name` (full-width letters,
    legal suffixes), so `get_or_create` and the snapshot disagree and duplicate the company."""
    name = "\uff28\uff24\uff26\uff23 Bank Pvt. Ltd."  # full-width HDFC
    async with _schema_before(database_url, tmp_path, "010") as pool:
        await pool.execute("INSERT INTO orgs (org_id, name) VALUES ('o1', $1)", name)
        await apply_migrations(pool, MIGRATIONS)
        assert await pool.fetchval("SELECT name_key FROM orgs") == normalise_org_name(name)


async def test_org_migration_merges_and_backfills(database_url: str, tmp_path: Path) -> None:
    """Fails if two spellings of one company stay two companies, if their aliases or linked
    numbers are lost in the merge, if a rule naming the company isn't pointed at the merged
    entity, or if a PUT_THROUGH rule is left without an allow level (U8)."""
    async with _schema_before(database_url, tmp_path, "010") as pool:
        await pool.execute(
            "INSERT INTO orgs (org_id, name, aliases, linked_numbers) VALUES"
            " ('o-a', 'HDFC Bank', '{HDFC}', '{+919990000101}'),"
            " ('o-b', 'hdfc  bank', '{HDFC,\"H D F C\"}', '{+919990000102}')"
        )
        await pool.execute(
            "INSERT INTO rules (rule_id, scope, target, action, instruction, status, source)"
            " VALUES ('r1', 'org', 'HDFC Bank Ltd', 'put_through', '', 'active', 'owner'),"
            " ('r2', 'org', 'Acme Loans', 'decline', '', 'active', 'owner'),"
            " ('r3', 'number', '+919990000103', 'put_through', '', 'active', 'owner')"
        )
        # Assert this historical migration's own contract before later migrations replace it.
        through_010 = tmp_path / "through_010"
        through_010.mkdir()
        for path in MIGRATIONS.glob("*.sql"):
            if path.name <= "010b_org_constraints.sql":
                shutil.copy(path, through_010 / path.name)
        await apply_migrations(pool, through_010)
        orgs = await pool.fetch("SELECT org_id, name_key, linked_numbers FROM orgs")
        by_key = {r["name_key"]: r for r in orgs}
        assert set(by_key) == {"hdfc bank", "acme loans"}
        assert by_key["hdfc bank"]["org_id"] == "o-a"
        assert sorted(by_key["hdfc bank"]["linked_numbers"]) == ["+919990000101", "+919990000102"]
        aliases = await pool.fetch(
            "SELECT org_id, alias_key FROM org_alias_keys ORDER BY alias_key"
        )
        assert [(r["org_id"], r["alias_key"]) for r in aliases] == [
            ("o-a", "h d f c"),
            ("o-a", "hdfc"),
        ]
        rules = {
            r["rule_id"]: (r["target"], r["allow_level"])
            for r in await pool.fetch("SELECT rule_id, target, allow_level FROM rules")
        }
        assert rules == {
            "r1": ("o-a", "notify"),
            "r2": (by_key["acme loans"]["org_id"], None),
            "r3": ("+919990000103", "always_ring"),
        }
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE rules SET allow_level = NULL WHERE rule_id = 'r1'")
        with pytest.raises(asyncpg.UniqueViolationError):
            await pool.execute(
                "INSERT INTO orgs (org_id, name, name_key) VALUES ('o-c', 'HDFC BANK', 'hdfc bank')"
            )


async def test_clashing_alias_skipped_with_warning(database_url: str, tmp_path: Path) -> None:
    """Fails if an alias whose key is already another company's name (or alias) is moved
    anyway, breaking alias uniqueness, or skipped without a warning naming the alias and the
    company holding its key (tr-4 review I2)."""
    from structlog.testing import capture_logs

    async with _schema_before(database_url, tmp_path, "010") as pool:
        await pool.execute(
            "INSERT INTO orgs (org_id, name, aliases) VALUES"
            " ('o-a', 'HDFC Bank', '{Acme}'), ('o-b', 'Acme', '{}')"
        )
        await pool.execute(
            "INSERT INTO rules (rule_id, scope, target, action, instruction, status, source)"
            " VALUES ('r1', 'org', 'Blue Dart', 'decline', '', 'active', 'owner')"
        )
        await pool.execute("UPDATE orgs SET aliases = '{Acme,\"Blue Dart\"}' WHERE org_id = 'o-a'")
        with capture_logs() as logs:
            await apply_migrations(pool, MIGRATIONS)
        aliases = await pool.fetch("SELECT org_id, alias_key FROM org_alias_keys")
        blue_dart = await pool.fetchval("SELECT org_id FROM orgs WHERE name_key = 'blue dart'")
    assert aliases == []
    skipped = [entry for entry in logs if entry["event"] == "org_alias_skipped"]
    assert sorted((e["org_id"], e["alias"], e["held_by"]) for e in skipped) == [
        ("o-a", "Acme", "o-b"),
        ("o-a", "Blue Dart", blue_dart),
    ]
