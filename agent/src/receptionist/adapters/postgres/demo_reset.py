"""DemoReset over Postgres: one transaction, TRUNCATE then the demo owner and contacts."""

from __future__ import annotations

import json
from collections.abc import Sequence

import asyncpg

from receptionist.adapters.postgres.contacts import upsert_contact_rows
from receptionist.brain.ports.demo_reset import LIVE_CALL_WINDOW_MINUTES, CallLive
from receptionist.brain.ports.storage import ContactImportRow, ContactWriteResult
from receptionist.core.call_admission import SlotPhase, effective_phase

# Everything a reset clears (web design §5.8). Kept: name_tokens, pronunciation_entries,
# jobs (but post-call jobs, whose calls are gone), worker_status, schema_migrations.
RESET_TABLES = (
    "calls",
    "call_events",
    "call_turns",
    "decisions",
    "owner_notices",
    "owner_declines",
    "owner_rings",
    "review_items",
    "rules",
    "blocked_numbers",
    "number_memory",
    "number_memory_calls",
    "orgs",
    "org_alias_keys",
    "contacts",
    "contact_phones",
    "contact_name_tokens",
    "trace_labels",
    "eval_scores",
    "spans",
    "llm_calls",
)
# Tables open pages watch (migrations 019, 020). TRUNCATE fires no row triggers, so each gets
# one notification after the reset; pages refetch on it.
WATCHED_TABLES = (
    "owner_profile",
    "calls",
    "owner_notices",
    "owner_rings",
    "review_items",
    "rules",
    "blocked_numbers",
    "number_memory",
    "orgs",
    "contacts",
)


class PostgresDemoReset:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def reset(self, contacts: Sequence[ContactImportRow]) -> ContactWriteResult:
        async with self._pool.acquire() as connection, connection.transaction():
            # Lock order shared with PostgresCallAdmission: slot rows by number, then calls.
            # Held to commit: a start can't reserve until the reset has finished.
            slots = await connection.fetch(
                "SELECT slot_number, phase, transport, pending_expires_at FROM call_slots"
                " ORDER BY slot_number FOR UPDATE"
            )
            now = await connection.fetchval("SELECT clock_timestamp()")  # after the locks
            for slot in slots:
                phase = effective_phase(SlotPhase(slot["phase"]), slot["pending_expires_at"], now)
                if phase is not SlotPhase.FREE:
                    raise CallLive(
                        f"call slot {slot['slot_number']} is held by a {phase} {slot['transport']}"
                        " call or voice ticket; end it before resetting"
                    )
            # Held to commit: a call starting now waits, so it can't slip in after the check.
            await connection.execute("LOCK TABLE calls IN ACCESS EXCLUSIVE MODE")
            live = await connection.fetchrow(
                "SELECT call_id, started_at FROM calls WHERE ended_at IS NULL"
                " AND started_at > now() - make_interval(mins => $1)"
                " ORDER BY started_at DESC LIMIT 1",
                LIVE_CALL_WINDOW_MINUTES,
            )
            if live is not None:
                raise CallLive(
                    f"call {live['call_id']} is in progress (started {live['started_at']}); "
                    "end it before resetting"
                )
            await connection.execute(f"TRUNCATE {', '.join(RESET_TABLES)}")
            await connection.execute("DELETE FROM jobs WHERE kind = 'post_call'")
            await connection.execute("DELETE FROM owner_profile")
            result = await upsert_contact_rows(connection, contacts)
            for table in WATCHED_TABLES:
                await connection.execute(
                    "SELECT pg_notify('ui_changed', $1)",
                    json.dumps(
                        {"table": table, "op": "DELETE", "id": "demo_reset", "call_id": None}
                    ),
                )
        return result
