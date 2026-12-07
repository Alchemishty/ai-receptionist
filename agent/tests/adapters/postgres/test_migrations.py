from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest

from receptionist.adapters.postgres.migrate import apply_migrations
from tests.adapters.postgres.conftest import MIGRATIONS

pytestmark = pytest.mark.db


async def test_migrations_apply_twice_idempotently(pg_pool: asyncpg.Pool) -> None:
    """Fails if re-running migrations errors or applies anything twice."""
    assert await apply_migrations(pg_pool, MIGRATIONS) == []


async def test_trace_label_verdict_constrained(pg_pool: asyncpg.Pool) -> None:
    """Fails if a label other than pass/fail can be stored and skew eval reports."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('c1', 'x', 'v1', now())"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg_pool.execute(
            "INSERT INTO trace_labels (label_id, call_id, verdict, note,"
            " labeller) VALUES ('l1', 'c1', 'maybe', '', 'me')"
        )


async def test_each_test_starts_with_empty_tables(pg_pool: asyncpg.Pool) -> None:
    """Fails if rows written by an earlier test (the label test above leaves a call) are
    still there, e.g. because the fixture's truncate list misses a table, so tests sharing
    the session's schema would depend on each other."""
    tables = [
        r["table_name"]
        for r in await pg_pool.fetch(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = current_schema() AND table_name <> 'schema_migrations'"
        )
    ]
    assert "calls" in tables
    counts = {t: await pg_pool.fetchval(f'SELECT count(*) FROM "{t}"') for t in tables}
    assert {t: n for t, n in counts.items() if n} == {}


async def test_migration_006_backfills_in_order(database_url: str, tmp_path: Path) -> None:
    """Fails if migration 006 numbers existing turns and decisions out of `seq` order, or
    across calls instead of per call, so the new unique keys reject or reorder old rows."""
    import shutil
    import uuid

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    before_006 = tmp_path / "before_006"
    before_006.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < "006":
            shutil.copy(path, before_006 / path.name)
    schema = f"test_m006_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before_006)
        for call_id in ("c1", "c2"):
            await pool.execute(
                "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
                " VALUES ($1, 'x', 'v1', now())",
                call_id,
            )
        # Interleaved across calls, so a global numbering would differ from a per-call one.
        for call_id, text in (("c1", "a"), ("c2", "p"), ("c1", "b"), ("c2", "q")):
            await pool.execute(
                "INSERT INTO call_turns (call_id, turn_index, speaker, text, language,"
                " was_interrupted) VALUES ($1, 0, 'caller', $2, 'en', false)",
                call_id,
                text,
            )
            await pool.execute(
                "INSERT INTO decisions (call_id, turn_index, goal, say_hint, rules_fired,"
                " identity_status, verification, risk_score, risk_flags)"
                " VALUES ($1, 0, $2, '', '{}', 'none', 'anonymous', 0, '{}')",
                call_id,
                text,
            )
        applied = await apply_migrations(pool, MIGRATIONS)
        assert applied[0] == "006_idempotent_call_writes.sql"  # later migrations follow it
        turns = await pool.fetch("SELECT call_id, text, turn_seq FROM call_turns ORDER BY seq")
        decisions = await pool.fetch(
            "SELECT call_id, goal, decision_seq FROM decisions ORDER BY seq"
        )
        calls = await pool.fetch("SELECT was_answered, resolution, ended_by FROM calls")
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
    expected = [("c1", "a", 1), ("c2", "p", 1), ("c1", "b", 2), ("c2", "q", 2)]
    assert [tuple(r) for r in turns] == expected
    assert [tuple(r) for r in decisions] == expected
    assert [tuple(r) for r in calls] == [(True, None, None), (True, None, None)]


async def test_turn_and_decision_keys_unique_per_call(pg_pool: asyncpg.Pool) -> None:
    """Fails if the database itself allows two turns (or decisions) with the same per-call
    sequence number, so a write that skips the adapter's ON CONFLICT duplicates rows."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('c1', 'x', 'v1', now())"
    )
    insert_turn = (
        "INSERT INTO call_turns (call_id, turn_seq, turn_index, speaker, text, language,"
        " was_interrupted) VALUES ('c1', 1, 0, 'caller', 'hi', 'en', false)"
    )
    await pg_pool.execute(insert_turn)
    with pytest.raises(asyncpg.UniqueViolationError):
        await pg_pool.execute(insert_turn)
    insert_decision = (
        "INSERT INTO decisions (call_id, decision_seq, turn_index, goal, say_hint, rules_fired,"
        " identity_status, verification, risk_score, risk_flags)"
        " VALUES ('c1', 1, 0, 'g', '', '{}', 'none', 'anonymous', 0, '{}')"
    )
    await pg_pool.execute(insert_decision)
    with pytest.raises(asyncpg.UniqueViolationError):
        await pg_pool.execute(insert_decision)


async def test_unknown_resolution_rejected(pg_pool: asyncpg.Pool) -> None:
    """Fails if a resolution or ended_by value outside the enums can be stored, so the call
    log shows a state the app doesn't know (data contract: unknown values fail)."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('c1', 'x', 'v1', now())"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg_pool.execute("UPDATE calls SET resolution = 'maybe' WHERE call_id = 'c1'")
    with pytest.raises(asyncpg.CheckViolationError):
        await pg_pool.execute("UPDATE calls SET ended_by = 'someone' WHERE call_id = 'c1'")


async def test_every_resolution_and_ended_by_storable(pg_pool: asyncpg.Pool) -> None:
    """Fails if the CHECK lists in migration 006 drift from the `Resolution` and `EndedBy`
    enums, so a real call ending is rejected and its outcome never stored."""
    from receptionist.core.models import EndedBy, Resolution

    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('c1', 'x', 'v1', now())"
    )
    for resolution in Resolution:
        await pg_pool.execute(
            "UPDATE calls SET resolution = $1 WHERE call_id = 'c1'", resolution.value
        )
    for ended_by in EndedBy:
        await pg_pool.execute("UPDATE calls SET ended_by = $1 WHERE call_id = 'c1'", ended_by.value)


async def test_directory_tables_notify_on_change(pg_pool: asyncpg.Pool) -> None:
    """Fails if migrations 007/007a miss one of the tables the directory snapshot reads, so an
    edit there (contacts, numbers, rules, owner, companies, name tokens) waits for the
    periodic reload."""
    triggers = {
        r["event_object_table"]
        for r in await pg_pool.fetch(
            "SELECT event_object_table FROM information_schema.triggers"
            " WHERE trigger_schema = current_schema()"
            " AND action_statement LIKE '%notify_directory_changed%'"
        )
    }
    assert triggers == {
        "contacts",
        "contact_phones",
        "rules",
        "owner_profile",
        "orgs",
        "name_tokens",
        "contact_name_tokens",
        "org_alias_keys",
        "blocked_numbers",
    }


async def test_migration_008_renames_available(database_url: str, tmp_path: Path) -> None:
    """Fails if migration 008 leaves an 'available' owner row (the app no longer knows that
    mode and would fail to load the owner) or still lets 'available' be stored."""
    import shutil
    import uuid

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    before_008 = tmp_path / "before_008"
    before_008.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < "008":
            shutil.copy(path, before_008 / path.name)
    schema = f"test_m008_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before_008)
        await pool.execute(
            "INSERT INTO owner_profile (display_name, spoken_name, pronoun_subject,"
            " pronoun_object, assistant_name, mode)"
            " VALUES ('A', 'A', 'she', 'her', 'hi', 'available')"
        )
        applied = await apply_migrations(pool, MIGRATIONS)
        assert applied[0] == "008_owner_mode_normal.sql"
        assert await pool.fetchval("SELECT mode FROM owner_profile") == "normal"
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE owner_profile SET mode = 'available'")
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_every_owner_mode_storable(pg_pool: asyncpg.Pool) -> None:
    """Fails if the owner_profile mode CHECK drifts from `OwnerMode`, so the owner can't be
    saved in a mode the app offers."""
    from receptionist.core.models import OwnerMode

    await pg_pool.execute(
        "INSERT INTO owner_profile (display_name, spoken_name, pronoun_subject,"
        " pronoun_object, assistant_name, mode) VALUES ('A', 'A', 'she', 'her', 'hi', 'busy')"
    )
    for mode in OwnerMode:
        await pg_pool.execute("UPDATE owner_profile SET mode = $1", mode.value)


async def test_notice_migration_converts_pending_flags(database_url: str, tmp_path: Path) -> None:
    """Fails if migration 012 drops a number's pending-message flag without turning it into
    an unseen message notice on that number's latest call, so a repeat caller's earlier
    message is forgotten."""
    import shutil
    import uuid

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    before = tmp_path / "before_012"
    before.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < "012":
            shutil.copy(path, before / path.name)
    schema = f"test_m012_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before)
        from datetime import UTC, datetime

        for call_id, day in (("c-old", 14), ("c-new", 15)):
            await pool.execute(
                "INSERT INTO calls (call_id, number_e164, raw_number, config_version, started_at)"
                " VALUES ($1, '+919990000601', 'x', 'v1', $2)",
                call_id,
                datetime(2026, 11, day, tzinfo=UTC),
            )
        await pool.execute(
            "INSERT INTO number_memory (number_e164, has_pending_message) VALUES"
            " ('+919990000601', true), ('+919990000602', false)"
        )
        await apply_migrations(pool, MIGRATIONS)
        rows = await pool.fetch("SELECT notice_id, call_id, kind, seen_at FROM owner_notices")
        columns = {
            r["column_name"]
            for r in await pool.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = current_schema() AND table_name = 'number_memory'"
            )
        }
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
    assert [tuple(r) for r in rows] == [("legacy:+919990000601", "c-new", "message", None)]
    assert "has_pending_message" not in columns


_LEGACY = {  # outcome → (resolution, ended_by), triage plan Task 10
    "connected_to_owner": ("connected", "agent"),
    "message_taken": ("message_saved", "agent"),
    "delivery_resolved": ("delivery_resolved", "agent"),
    "declined": ("declined", "agent"),
    "blocked": ("blocked", "agent"),
    "caller_hung_up": ("unresolved", "caller_hung_up"),
    "caller_silent": ("unresolved", "caller_silent"),
    "error_fallback": ("unresolved", "error"),
}


async def _schema_before(database_url: str, tmp_path: Path, below: str) -> tuple[str, Path]:
    import shutil
    import uuid

    before = tmp_path / f"before_{below}"
    before.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < below:
            shutil.copy(path, before / path.name)
    schema = f"test_m{below}_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await admin.close()
    return schema, before


async def _drop_schema(database_url: str, schema: str) -> None:
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
    finally:
        await admin.close()


async def test_migration_013_backfills(database_url: str, tmp_path: Path) -> None:
    """Fails if migration 013 maps a legacy outcome to the wrong resolution or ender, fills in
    a crashed call (neither set; it must stay NULL), overwrites a call that already has a
    resolution, loses a number's last outcome, or leaves the dropped columns behind."""
    from datetime import UTC, datetime

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    schema, before = await _schema_before(database_url, tmp_path, "013")
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before)
        at = datetime(2026, 11, 1, tzinfo=UTC)
        insert = (
            "INSERT INTO calls (call_id, raw_number, config_version, started_at, outcome,"
            " resolution, ended_by) VALUES ($1, 'x', 'v1', $2, $3, $4, $5)"
        )
        for outcome in _LEGACY:
            await pool.execute(insert, f"c-{outcome}", at, outcome, None, None)
        await pool.execute(insert, "c-crashed", at, None, None, None)
        await pool.execute(insert, "c-split", at, "message_taken", "message_saved", "caller_silent")
        await pool.execute(
            "INSERT INTO number_memory (number_e164, last_outcome) VALUES"
            " ('+919990000701', 'caller_hung_up'), ('+919990000702', 'message_taken'),"
            " ('+919990000703', NULL)"
        )
        await apply_migrations(pool, MIGRATIONS)
        calls = {
            r["call_id"]: (r["resolution"], r["ended_by"])
            for r in await pool.fetch("SELECT call_id, resolution, ended_by FROM calls")
        }
        memory = {
            r["number_e164"]: r["last_resolution"]
            for r in await pool.fetch("SELECT number_e164, last_resolution FROM number_memory")
        }
        columns = {
            (r["table_name"], r["column_name"])
            for r in await pool.fetch(
                "SELECT table_name, column_name FROM information_schema.columns"
                " WHERE table_schema = current_schema()"
            )
        }
    finally:
        await pool.close()
        await _drop_schema(database_url, schema)
    assert {k: calls[f"c-{k}"] for k in _LEGACY} == _LEGACY
    assert calls["c-crashed"] == (None, None)
    assert calls["c-split"] == ("message_saved", "caller_silent")
    assert memory == {
        "+919990000701": "unresolved",
        "+919990000702": "message_saved",
        "+919990000703": None,
    }
    dropped = {("calls", "outcome"), ("calls", "message"), ("number_memory", "last_outcome")}
    assert not dropped & columns
    assert ("review_items", "dedupe_key") in columns


async def test_migration_013_refuses_unknown_outcome(database_url: str, tmp_path: Path) -> None:
    """Fails if migration 013 guesses a resolution for an outcome it doesn't know, instead of
    stopping and naming the value (fail loudly on bad input)."""
    from datetime import UTC, datetime

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    schema, before = await _schema_before(database_url, tmp_path, "013")
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before)
        await pool.execute(
            "INSERT INTO calls (call_id, raw_number, config_version, started_at, outcome)"
            " VALUES ('c-odd', 'x', 'v1', $1, 'transferred')",
            datetime(2026, 11, 1, tzinfo=UTC),
        )
        with pytest.raises(asyncpg.RaiseError, match="transferred"):
            await apply_migrations(pool, MIGRATIONS)
    finally:
        await pool.close()
        await _drop_schema(database_url, schema)


async def test_migration_015_leases_jobs_already_running(database_url: str, tmp_path: Path) -> None:
    """Fails if a job left `running` by a worker that died before the upgrade gets no lease
    (NULL `lease_until` never expires), so it is never reclaimed and its call never gets a
    summary."""
    import shutil
    import uuid

    from receptionist.adapters.postgres.jobs import PostgresJobQueue
    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
    from receptionist.brain.ports.storage import Job

    before_015 = tmp_path / "before_015"
    before_015.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < "015":
            shutil.copy(path, before_015 / path.name)
    schema = f"test_m015_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before_015)
        await pool.execute(
            "INSERT INTO jobs (job_id, kind, payload, status, attempts)"
            " VALUES ('stuck', 'post_call', '{\"call_id\": \"c1\"}', 'running', 1)"
        )
        await apply_migrations(pool, MIGRATIONS)
        reclaimed = await PostgresJobQueue(pool, lease_seconds=120).claim_next()
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
    assert isinstance(reclaimed, Job)
    assert (reclaimed.job_id, reclaimed.attempts) == ("stuck", 2)


async def test_entry_point_backfill_marks_voice_config_as_voice_console(
    database_url: str, tmp_path: Path
) -> None:
    """Fails if migration 018 backfills a stored voice call (config_version ending
    `+voice-1`) as a text call, or a text call as anything but `text`, so the trace reader's
    entry-point filter and latency message misdescribe calls made before the column existed."""
    from datetime import UTC, datetime

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    schema, before = await _schema_before(database_url, tmp_path, "018")
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before)
        insert = (
            "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
            " VALUES ($1, 'x', $2, $3)"
        )
        at = datetime(2026, 11, 1, tzinfo=UTC)
        await pool.execute(insert, "c-text", "triage-1+responder-haiku-4-5", at)
        await pool.execute(insert, "c-voice", "triage-1+responder-haiku-4-5+voice-1", at)
        await pool.execute(insert, "c-voice-mid", "v+voice-1+later", at)  # not a suffix
        await apply_migrations(pool, MIGRATIONS)
        entry_points = {
            r["call_id"]: r["entry_point"]
            for r in await pool.fetch("SELECT call_id, entry_point FROM calls")
        }
    finally:
        await pool.close()
        await _drop_schema(database_url, schema)
    assert entry_points == {"c-text": "text", "c-voice": "voice_console", "c-voice-mid": "text"}


async def test_every_entry_point_storable_and_unknown_rejected(pg_pool: asyncpg.Pool) -> None:
    """Fails if the calls.entry_point CHECK drifts from `EntryPoint` (a root's calls would be
    rejected and never stored), or accepts a value the app doesn't know (data contract)."""
    from receptionist.brain.ports.storage import EntryPoint

    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('c1', 'x', 'v1', now())"
    )
    for entry_point in EntryPoint:
        await pg_pool.execute(
            "UPDATE calls SET entry_point = $1 WHERE call_id = 'c1'", entry_point.value
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg_pool.execute("UPDATE calls SET entry_point = 'phone' WHERE call_id = 'c1'")


@asynccontextmanager
async def _listen(
    connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record], channel: str
) -> AsyncIterator[asyncio.Queue[str]]:
    received: asyncio.Queue[str] = asyncio.Queue()

    def on_notification(
        connection: asyncpg.Connection, pid: int, channel: str, payload: str
    ) -> None:
        received.put_nowait(payload)

    await connection.add_listener(channel, on_notification)
    try:
        yield received
    finally:
        await connection.remove_listener(channel, on_notification)


async def _next(received: asyncio.Queue[str]) -> str:
    return await asyncio.wait_for(received.get(), 5)


async def test_ui_changed_notifies_with_ids_only(pg_pool: asyncpg.Pool) -> None:
    """Fails if a call insert sends no `ui_changed` notification, or one that carries row data
    (numbers, text) instead of exactly the table, operation, id and call id (spec §5.3)."""
    async with pg_pool.acquire() as listener, _listen(listener, "ui_changed") as received:
        await pg_pool.execute(
            "INSERT INTO calls (call_id, number_e164, raw_number, config_version, started_at)"
            " VALUES ('call-1', '+919990000101', '99900 00101', 'v1', now())"
        )
        payload = json.loads(await _next(received))
    assert payload == {"table": "calls", "op": "INSERT", "id": "call-1", "call_id": "call-1"}


async def test_ui_changed_names_each_tables_key_and_call(pg_pool: asyncpg.Pool) -> None:
    """Fails if a table's trigger passes the wrong key or call-id column (a turn reported
    without its call, the owner profile or a number's memory with a made-up call id, a
    delete not reported), so a tab refetches the wrong thing or nothing."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('call-1', 'x', 'v1', now())"
    )
    async with pg_pool.acquire() as listener, _listen(listener, "ui_changed") as received:
        turn_seq = await pg_pool.fetchval(
            "INSERT INTO call_turns (call_id, turn_seq, turn_index, speaker, text, language,"
            " was_interrupted) VALUES ('call-1', 1, 1, 'caller', 'hi', 'en', false)"
            " RETURNING seq"
        )
        await pg_pool.execute(
            "INSERT INTO owner_profile (display_name, spoken_name, pronoun_subject,"
            " pronoun_object, assistant_name, mode) VALUES ('A', 'A', 'she', 'her', 'hi', 'busy')"
        )
        await pg_pool.execute("INSERT INTO number_memory (number_e164) VALUES ('+919990000101')")
        await pg_pool.execute(
            "INSERT INTO owner_notices (notice_id, call_id, kind, text)"
            " VALUES ('n1', 'call-1', 'message', 'hello')"
        )
        await pg_pool.execute("DELETE FROM owner_notices WHERE notice_id = 'n1'")
        payloads = [json.loads(await _next(received)) for _ in range(5)]
    assert payloads == [
        {"table": "call_turns", "op": "INSERT", "id": str(turn_seq), "call_id": "call-1"},
        {"table": "owner_profile", "op": "INSERT", "id": "1", "call_id": None},
        {"table": "number_memory", "op": "INSERT", "id": "+919990000101", "call_id": None},
        {"table": "owner_notices", "op": "INSERT", "id": "n1", "call_id": "call-1"},
        {"table": "owner_notices", "op": "DELETE", "id": "n1", "call_id": "call-1"},
    ]


async def test_ui_changed_triggers_on_every_live_table(pg_pool: asyncpg.Pool) -> None:
    """Fails if migrations 019/020 miss a table a live page shows (spec §5.3; Rules & Memory
    adds contacts, companies and name tokens), so edits there never reach open tabs."""
    triggers = {
        (r["event_object_table"], r["event_manipulation"])
        for r in await pg_pool.fetch(
            "SELECT event_object_table, event_manipulation FROM information_schema.triggers"
            " WHERE trigger_schema = current_schema()"
            " AND action_statement LIKE '%notify_ui_changed%'"
        )
    }
    tables = {
        "calls",
        "call_turns",
        "decisions",
        "owner_notices",
        "review_items",
        "rules",
        "owner_rings",
        "owner_profile",
        "number_memory",
        "contacts",
        "orgs",
        "name_tokens",
        "blocked_numbers",
    }
    assert triggers == {(t, op) for t in tables for op in ("INSERT", "UPDATE", "DELETE")}


async def test_rules_memory_tables_notify_their_keys(pg_pool: asyncpg.Pool) -> None:
    """Fails if migration 020's contact, company or name-token trigger reports the wrong key,
    so the Rules & Memory page refetches nothing after an edit in another tab."""
    async with pg_pool.acquire() as listener, _listen(listener, "ui_changed") as received:
        await pg_pool.execute(
            "INSERT INTO contacts (contact_id, display_name) VALUES ('contact-1', 'Asha')"
        )
        await pg_pool.execute(
            "INSERT INTO orgs (org_id, name, name_key) VALUES ('org-1', 'Acme', 'acme')"
        )
        await pg_pool.execute(
            "INSERT INTO name_tokens (token, is_name, spoken_form, phonetic_key, source)"
            " VALUES ('asha', true, 'Asha', 'AS', 'llm')"
        )
        payloads = [json.loads(await _next(received)) for _ in range(3)]
    assert payloads == [
        {"table": "contacts", "op": "INSERT", "id": "contact-1", "call_id": None},
        {"table": "orgs", "op": "INSERT", "id": "org-1", "call_id": None},
        {"table": "name_tokens", "op": "INSERT", "id": "asha", "call_id": None},
    ]


async def _insert_rule(
    pool: asyncpg.Pool, rule_id: str, status: str = "active", replaces: str | None = None
) -> None:
    await pool.execute(
        "INSERT INTO rules (rule_id, scope, target, action, status, source, replaces)"
        " VALUES ($1, 'word', 'landlord', 'take_message', $2, 'owner', $3)",
        rule_id,
        status,
        replaces,
    )


async def test_one_pending_replacement_per_rule(pg_pool: asyncpg.Pool) -> None:
    """Fails if migration 020 lets two proposed replacements wait on one rule, so Confirm
    could activate either; a discarded (disabled) one doesn't count."""
    await _insert_rule(pg_pool, "old")
    await _insert_rule(pg_pool, "draft-1", "disabled", replaces="old")
    await _insert_rule(pg_pool, "draft-2", "proposed", replaces="old")
    with pytest.raises(asyncpg.UniqueViolationError, match="rules_one_pending_replacement"):
        await _insert_rule(pg_pool, "draft-3", "proposed", replaces="old")


async def test_rule_delete_cascades_replacements_and_nulls_replaced_by(
    pg_pool: asyncpg.Pool,
) -> None:
    """Fails if deleting a rule leaves its pending replacement behind (an orphan Confirm), or
    is refused because another rule's `replaced_by` points at it."""
    await _insert_rule(pg_pool, "old")
    await _insert_rule(pg_pool, "pending", "proposed", replaces="old")
    await _insert_rule(pg_pool, "older", "disabled")
    await pg_pool.execute("UPDATE rules SET replaced_by = 'old' WHERE rule_id = 'older'")
    await pg_pool.execute("DELETE FROM rules WHERE rule_id = 'old'")
    rows = await pg_pool.fetch("SELECT rule_id, replaced_by FROM rules ORDER BY rule_id")
    assert [(r["rule_id"], r["replaced_by"]) for r in rows] == [("older", None)]


async def test_owner_answer_notify_only_on_ringing_to_answered(pg_pool: asyncpg.Pool) -> None:
    """Fails if `owner_answer` fires for anything but a ringing ring being accepted or
    declined: a cancel, or a change from a non-ringing status, would wake the worker with an
    answer the owner never gave (spec §4.4)."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('call-1', 'x', 'v1', now())"
    )
    for ring_id in ("r-cancel", "r-late", "r-accept", "r-decline"):
        await pg_pool.execute(
            "INSERT INTO owner_rings (ring_id, call_id, attempt, card, status)"
            " VALUES ($1, 'call-1', 1, '{}', 'ringing')",
            ring_id,
        )
    async with pg_pool.acquire() as listener, _listen(listener, "owner_answer") as received:
        set_status = "UPDATE owner_rings SET status = $2 WHERE ring_id = $1"
        await pg_pool.execute(set_status, "r-cancel", "cancelled")  # ringing → cancelled
        await pg_pool.execute(set_status, "r-late", "cancelled")
        await pg_pool.execute(set_status, "r-late", "accepted")  # cancelled → accepted
        await pg_pool.execute(set_status, "r-accept", "accepted")
        await pg_pool.execute(set_status, "r-decline", "declined")
        # Notifications arrive in commit order: had a negative case fired, it would come first.
        notified = [await _next(received), await _next(received)]
    assert notified == ["r-accept", "r-decline"]


async def test_owner_ring_and_worker_tables_constrained(pg_pool: asyncpg.Pool) -> None:
    """Fails if a ring can be stored in a status the API doesn't know, or outlives its call,
    so a stale card could ring forever (data contract)."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('call-1', 'x', 'v1', now())"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg_pool.execute(
            "INSERT INTO owner_rings (ring_id, call_id, attempt, card, status)"
            " VALUES ('r1', 'call-1', 1, '{}', 'answered')"
        )
    await pg_pool.execute(
        "INSERT INTO owner_rings (ring_id, call_id, attempt, card, status)"
        " VALUES ('r1', 'call-1', 1, '{}', 'ringing')"
    )
    await pg_pool.execute("DELETE FROM calls WHERE call_id = 'call-1'")
    assert await pg_pool.fetchval("SELECT count(*) FROM owner_rings") == 0
    await pg_pool.execute(
        "INSERT INTO worker_status (worker_id, agent_name, last_seen_at)"
        " VALUES ('w1', 'receptionist', now())"
    )
    with pytest.raises(asyncpg.NotNullViolationError):
        await pg_pool.execute(
            "INSERT INTO worker_status (worker_id, agent_name) VALUES ('w2', 'x')"
        )


async def test_concurrent_migration_runs_apply_once(
    database_url: str, pg_schema: tuple[str, tuple[str, ...]]
) -> None:
    """Fails if two processes starting together on a fresh database (API, voice worker, job
    worker) race `apply_migrations`: one errors on a half-created table, or a file is
    recorded twice (L74). `pg_schema` makes sure the extensions exist."""
    import uuid

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    schema = f"test_mlock_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await admin.close()
    first = await create_pool(PostgresTarget(database_url, schema=schema))
    second = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        applied = await asyncio.gather(
            apply_migrations(first, MIGRATIONS), apply_migrations(second, MIGRATIONS)
        )
        recorded = [r["name"] for r in await first.fetch("SELECT name FROM schema_migrations")]
    finally:
        await first.close()
        await second.close()
        await _drop_schema(database_url, schema)
    files = sorted(path.name for path in MIGRATIONS.glob("*.sql"))
    assert sorted(applied, key=len) == [[], files]
    assert sorted(recorded) == files


async def test_failed_migration_releases_lock_and_rolls_back(
    database_url: str, tmp_path: Path
) -> None:
    """Fails if a bad migration leaks the advisory lock or commits a partial schema."""
    import uuid

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    schema = f"test_mlock_failure_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    migration = tmp_path / "001_failure.sql"
    migration.write_text("CREATE TABLE partial_table (id integer); SELECT missing_input;")
    try:
        with pytest.raises(asyncpg.UndefinedColumnError, match="missing_input") as raised:
            await apply_migrations(pool, tmp_path)
        # The release log must say which file failed (Plan 3d Task 1).
        assert raised.value.__notes__ == ["while applying migration 001_failure.sql"]
        assert (
            await admin.fetchval("SELECT pg_try_advisory_lock(hashtext('receptionist_migrations'))")
            is True
        )
        await admin.execute("SELECT pg_advisory_unlock(hashtext('receptionist_migrations'))")
        assert await pool.fetchval("SELECT to_regclass('partial_table')") is None
        migration.write_text("CREATE TABLE partial_table (id integer)")
        assert await apply_migrations(pool, tmp_path) == ["001_failure.sql"]
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_notification_level_removal_preserves_messages(
    database_url: str, tmp_path: Path
) -> None:
    """Removing levels must preserve saved content, notice identity and replay idempotency."""
    import shutil
    from uuid import uuid4

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    before = tmp_path / "before_four_outcomes"
    before.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < "024":
            shutil.copy(path, before / path.name)
    schema = f"test_outcomes_{uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before)
        message = {
            "who": "Ravi",
            "what": "invoice",
            "callback_e164": None,
            "level": "priority",
            "saved_at": "2026-11-17T10:00:00+00:00",
        }
        await pool.execute(
            "INSERT INTO calls (call_id, raw_number, config_version, started_at, saved_message)"
            " VALUES ('c-level', 'withheld', 'v1', now(), $1)",
            message,
        )
        await pool.execute(
            "INSERT INTO owner_notices (notice_id, call_id, level, kind, text)"
            " VALUES ('c-level:call', 'c-level', 'priority', 'message', 'Invoice question')"
        )
        assert await apply_migrations(pool, MIGRATIONS) == [
            "024_four_outcomes.sql",
            "025_targeted_rules.sql",
            "026_resolved_resolution.sql",
        ]
        assert await apply_migrations(pool, MIGRATIONS) == []
        stored = await pool.fetchval("SELECT saved_message FROM calls WHERE call_id='c-level'")
        assert stored == {k: v for k, v in message.items() if k != "level"}
        notice = await pool.fetchrow("SELECT * FROM owner_notices WHERE notice_id='c-level:call'")
        assert notice is not None and "level" not in notice
        assert (notice["kind"], notice["text"]) == ("message", "Invoice question")
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_targeted_rules_migration_maps_legacy_rules(
    database_url: str, tmp_path: Path
) -> None:
    """Fails if migration 025 loses an owner's intent: number/contact Block must become the
    manual block, company rules word rules on the company's name, the landlord global rule
    the word "landlord", every allow Always ring; untargeted global and Custom rules must go
    (no silent global fallback), open review options must use the new choices and the old
    company-precedence questions be dismissed. Applying it again must change nothing."""
    import shutil
    from uuid import uuid4

    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    before = tmp_path / "before_targeted_rules"
    before.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < "025":
            shutil.copy(path, before / path.name)
    schema = f"test_rules_{uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    try:
        await apply_migrations(pool, before)
        await pool.execute(
            "INSERT INTO orgs (org_id, name, name_key) VALUES"
            " ('o-hdfc', 'HDFC Bank', 'hdfc bank'), ('o-soc', 'Society Office', 'society office')"
        )
        await pool.execute(
            "INSERT INTO contacts (contact_id, display_name) VALUES ('c-1', 'Spam Caller')"
        )
        await pool.execute(
            "INSERT INTO contact_phones (number_e164, contact_id, source)"
            " VALUES ('+919990000201', 'c-1', 'import')"
        )
        await pool.execute(
            "INSERT INTO rules (rule_id, scope, target, action, instruction, status, source,"
            " allow_level) VALUES"
            " ('n-block', 'number', '+919990000101', 'block', '', 'active', 'owner', NULL),"
            " ('c-block', 'contact', 'c-1', 'block', '', 'active', 'owner', NULL),"
            " ('o-msg', 'org', 'o-hdfc', 'take_message', '', 'active', 'owner', NULL),"
            " ('o-ring', 'org', 'o-soc', 'put_through', '', 'active', 'owner', 'always_ring'),"
            " ('n-allow', 'number', '+919990000102', 'put_through', '', 'active', 'owner',"
            "  'always_ring'),"
            " ('g-land', 'global', NULL, 'take_message', 'Take a message when the landlord calls.',"
            "  'active', 'owner', NULL),"
            " ('g-sales', 'global', 'sales', 'decline', '', 'active', 'owner', NULL),"
            " ('custom', 'number', '+919990000103', 'custom', 'Ask for the PO', 'active', 'owner',"
            "  NULL)"
        )
        await pool.execute(
            "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
            " VALUES ('call-r', 'withheld', 'v1', now())"
        )
        await pool.execute(
            "INSERT INTO review_items (review_id, call_id, question, options, status) VALUES"
            " ('rv-prior', 'call-r', 'Did you?',"
            "  '{put_through_org,put_through,take_message,block+decline_org,custom}', 'open'),"
            " ('rv-prec', 'call-r', 'Precedence?', '{contacts_first,company_rules_first}', 'open')"
        )
        assert await apply_migrations(pool, MIGRATIONS) == [
            "025_targeted_rules.sql",
            "026_resolved_resolution.sql",
        ]
        assert await apply_migrations(pool, MIGRATIONS) == []
        rules = {
            r["rule_id"]: (r["scope"], r["target"], r["action"])
            for r in await pool.fetch("SELECT rule_id, scope, target, action FROM rules")
        }
        assert rules == {
            "o-msg": ("word", "hdfc bank", "take_message"),
            "o-ring": ("word", "society office", "always_ring"),
            "n-allow": ("number", "+919990000102", "always_ring"),
            "g-land": ("word", "landlord", "take_message"),
        }
        blocked = {r["number_e164"] for r in await pool.fetch("SELECT * FROM blocked_numbers")}
        assert blocked == {"+919990000101", "+919990000201"}
        reviews = {
            r["review_id"]: (r["status"], list(r["options"]))
            for r in await pool.fetch("SELECT review_id, status, options FROM review_items")
        }
        assert reviews == {
            "rv-prior": (
                "open",
                ["always_ring", "take_message", "block+decline_company", "custom"],
            ),
            "rv-prec": ("dismissed", ["contacts_first", "company_rules_first"]),
        }
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "INSERT INTO rules (rule_id, scope, target, action, status, source)"
                " VALUES ('bad', 'word', '  ', 'decline', 'active', 'owner')"
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "INSERT INTO rules (rule_id, scope, target, action, status, source)"
                " VALUES ('bad', 'org', 'o-hdfc', 'decline', 'active', 'owner')"
            )
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_resolved_resolution_is_stored_and_others_still_rejected(
    pg_pool: asyncpg.Pool,
) -> None:
    """Fails if a call handled without a message (owner, 2026-11-19) can't be stored as
    `resolved` on the call or the number's memory, so finishing the call fails; or if
    migration 026 dropped the checks, so a misspelt resolution could be stored."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at, resolution,"
        " ended_by) VALUES ('c-res', 'x', 'v1', now(), 'resolved', 'agent')"
    )
    await pg_pool.execute(
        "INSERT INTO number_memory (number_e164, last_resolution)"
        " VALUES ('+919800000001', 'resolved')"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg_pool.execute(
            "INSERT INTO calls (call_id, raw_number, config_version, started_at, resolution)"
            " VALUES ('c-bad', 'x', 'v1', now(), 'handled')"
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await pg_pool.execute(
            "INSERT INTO number_memory (number_e164, last_resolution)"
            " VALUES ('+919800000002', 'handled')"
        )
