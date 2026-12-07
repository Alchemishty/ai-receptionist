"""PostgresDemoReset: one transaction, refused while a call is live (Review Focus 3)."""

from __future__ import annotations

import asyncio
import json

import asyncpg
import pytest

from receptionist.adapters.postgres.call_admission import PostgresCallAdmission
from receptionist.adapters.postgres.demo_reset import RESET_TABLES, PostgresDemoReset
from receptionist.adapters.postgres.owner import PostgresOwnerStore
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.brain.onboarding import demo_seed
from receptionist.brain.ports.demo_reset import CallLive
from receptionist.brain.ports.storage import ContactImportRow
from receptionist.core.call_admission import AdmissionConfig, CallTransport
from receptionist.core.config import PolicyConfig
from receptionist.core.ids import NumberE164
from tests.contracts.demo_reset_contract import (
    ADMISSION_CONTRACTS,
    ADMISSION_TTL_SECONDS,
    CONTRACTS,
)

pytestmark = pytest.mark.db


async def _seed_everything(pool: asyncpg.Pool, live_call: bool = False) -> None:
    """One row in every table a reset clears, plus the tables it keeps."""
    started = "now()" if live_call else "now() - interval '1 hour'"
    ended = "NULL" if live_call else "now() - interval '50 minutes'"
    await pool.execute(
        f"INSERT INTO calls (call_id, raw_number, config_version, started_at, ended_at)"
        f" VALUES ('call-1', '+919990000101', 'v1', {started}, {ended})"
    )
    statements = [
        "INSERT INTO call_events (event_id, call_id, kind, payload)"
        " VALUES ('e1', 'call-1', 'X', '{}')",
        "INSERT INTO call_turns (call_id, turn_seq, turn_index, speaker, text, language,"
        " was_interrupted) VALUES ('call-1', 1, 1, 'caller', 'hi', 'en', false)",
        "INSERT INTO decisions (call_id, decision_seq, turn_index, goal, say_hint, rules_fired,"
        " identity_status, verification, risk_score, risk_flags) VALUES"
        " ('call-1', 1, 1, 'g', 'h', '{}', 'unknown', 'none', 0, '{}')",
        "INSERT INTO owner_notices (notice_id, call_id, kind, text) VALUES"
        " ('n1', 'call-1', 'message', 'x')",
        "INSERT INTO owner_declines (call_id, declined_at) VALUES ('call-1', now())",
        "INSERT INTO owner_rings (ring_id, call_id, attempt, card, status) VALUES"
        " ('r1', 'call-1', 1, '{}', 'cancelled')",
        "INSERT INTO review_items (review_id, call_id, question, options, status) VALUES"
        " ('rv1', 'call-1', 'q', '{no_change}', 'open')",
        "INSERT INTO rules (rule_id, scope, target, action, status, source) VALUES"
        " ('rule-1', 'word', 'landlord', 'take_message', 'active', 'owner')",
        "INSERT INTO blocked_numbers (number_e164) VALUES ('+919990000102')",
        "INSERT INTO number_memory (number_e164) VALUES ('+919990000101')",
        "INSERT INTO number_memory_calls (call_id, number_e164) VALUES ('call-1', '+919990000101')",
        "INSERT INTO orgs (org_id, name, name_key) VALUES ('org-1', 'Acme', 'acme')",
        "INSERT INTO org_alias_keys (org_id, alias, alias_key)"
        " VALUES ('org-1', 'Acme Fin', 'acme fin')",
        "INSERT INTO contacts (contact_id, display_name) VALUES ('old-contact', 'Old Friend')",
        "INSERT INTO contact_phones (number_e164, contact_id, source) VALUES"
        " ('+919990000777', 'old-contact', 'import')",
        "INSERT INTO contact_name_tokens (contact_id, position, token, phonetic_key) VALUES"
        " ('old-contact', 0, 'old', 'OLD')",
        "INSERT INTO trace_labels (label_id, call_id, verdict, labeller) VALUES"
        " ('l1', 'call-1', 'pass', 'asha')",
        "INSERT INTO spans (span_id, call_id, name, started_at)"
        " VALUES ('s1', 'call-1', 'x', now())",
        "INSERT INTO llm_calls (llm_call_id, call_id, role, model, prompt_version, system_text,"
        " messages, result, latency_ms, tokens_in, tokens_out, cache_read_tokens, fallback_used,"
        " started_at) VALUES ('llm1', 'call-1', 'screener', 'm', 'v1', 's', '[]', 'ok', 1, 1, 1,"
        " 0, false, now())",
        # kept by a reset
        "INSERT INTO name_tokens (token, is_name, spoken_form, phonetic_key, source) VALUES"
        " ('zorawar', true, 'Zorawar', 'SRWR', 'owner')",
        "INSERT INTO jobs (job_id, kind, payload, status) VALUES"
        " ('j-translit', 'transliterate', '{}', 'queued'), ('j-post', 'post_call', '{}', 'queued')",
        "INSERT INTO worker_status (worker_id, agent_name, last_seen_at) VALUES ('w1', 'a', now())",
        "INSERT INTO owner_profile (display_name, spoken_name, pronoun_subject, pronoun_object,"
        " assistant_name, mode) VALUES ('Someone Else', 'Someone', 'they', 'them', 'hi', 'busy')",
    ]
    for statement in statements:
        await pool.execute(statement)


async def _counts(pool: asyncpg.Pool) -> dict[str, int]:
    return {
        table: await pool.fetchval(f"SELECT count(*) FROM {table}")
        for table in (*RESET_TABLES, "name_tokens", "jobs", "worker_status", "owner_profile")
    }


async def test_reset_refuses_while_call_live(pg_pool: asyncpg.Pool) -> None:
    """Fails if Reset to demo deletes anything while a call is in progress (Review Focus 3)."""
    await _seed_everything(pg_pool, live_call=True)
    before = await _counts(pg_pool)
    contacts = demo_seed().contacts
    with pytest.raises(CallLive, match="call-1"):
        await PostgresDemoReset(pg_pool).reset(contacts.rows)
    assert await _counts(pg_pool) == before


async def test_reset_clears_listed_tables_and_keeps_tokens_and_jobs(pg_pool: asyncpg.Pool) -> None:
    """Fails if a table the reset should clear keeps rows, a kept table (name tokens,
    transliteration jobs, the heartbeat) is cleared, a post-call job for a deleted call is
    left to fail, the owner profile survives (redesign spec §8.3), or the demo contacts aren't
    written."""
    await _seed_everything(pg_pool)
    contacts = demo_seed().contacts
    result = await PostgresDemoReset(pg_pool).reset(contacts.rows)
    counts = await _counts(pg_pool)
    demo_tables = {"contacts", "contact_phones", "contact_name_tokens"}
    assert {t: n for t, n in counts.items() if t in RESET_TABLES and t not in demo_tables} == {
        t: 0 for t in RESET_TABLES if t not in demo_tables
    }
    assert counts["contacts"] == result.imported == len(contacts.rows)
    assert (
        await pg_pool.fetchval("SELECT count(*) FROM contacts WHERE contact_id = 'old-contact'")
        == 0
    )
    assert (counts["name_tokens"], counts["worker_status"]) == (1, 1)
    assert [r["job_id"] for r in await pg_pool.fetch("SELECT job_id FROM jobs")] == ["j-translit"]
    with pytest.raises(LookupError):
        await PostgresOwnerStore(pg_pool).get_profile()


async def test_reset_clears_listed_tables_in_one_transaction(pg_pool: asyncpg.Pool) -> None:
    """Fails if a failure while writing the demo contacts leaves the database half reset:
    every table must be exactly as before."""
    await _seed_everything(pg_pool)
    before = await _counts(pg_pool)
    broken = [ContactImportRow("Bad", (NumberE164("not-a-number"),), None, (), False, None)]
    with pytest.raises(asyncpg.CheckViolationError):  # contact_phones number CHECK
        await PostgresDemoReset(pg_pool).reset(broken)
    assert await _counts(pg_pool) == before
    assert (await PostgresOwnerStore(pg_pool).get_profile()).display_name == "Someone Else"


async def test_an_old_unfinished_call_does_not_block_and_pages_are_told(
    pg_pool: asyncpg.Pool,
) -> None:
    """Fails if a crashed call (unfinished, over 30 minutes old) blocks the reset forever, or
    open pages get no `ui_changed` notice (TRUNCATE fires no row triggers)."""
    await pg_pool.execute(
        "INSERT INTO calls (call_id, raw_number, config_version, started_at)"
        " VALUES ('crashed', 'x', 'v1', now() - interval '31 minutes')"
    )
    received: asyncio.Queue[str] = asyncio.Queue()

    def on_notification(connection: object, pid: int, channel: str, payload: str) -> None:
        received.put_nowait(payload)

    tables = set()
    async with pg_pool.acquire() as listener:
        await listener.add_listener("ui_changed", on_notification)
        try:
            contacts = demo_seed().contacts
            await PostgresDemoReset(pg_pool).reset(contacts.rows)
            while True:
                try:
                    payload = json.loads(await asyncio.wait_for(received.get(), 2))
                except TimeoutError:
                    break
                if payload["id"] == "demo_reset":
                    tables.add(payload["table"])
        finally:
            await listener.remove_listener("ui_changed", on_notification)
    assert {"calls", "rules", "contacts", "number_memory", "review_items"} <= tables
    assert await pg_pool.fetchval("SELECT count(*) FROM calls") == 0


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda contract: contract.__name__)
async def test_demo_reset_postgres_contract(contract, pg_pool: asyncpg.Pool) -> None:  # type: ignore[no-untyped-def]  # parametrized contract callable
    """Fails if the durable reset differs from the fake's contract."""
    stores = postgres_stores(pg_pool, PolicyConfig("test"))
    await contract(PostgresDemoReset(pg_pool), stores, stores.contacts, stores.contacts)


@pytest.mark.parametrize("contract", ADMISSION_CONTRACTS, ids=lambda contract: contract.__name__)
async def test_postgres_reset_admission_contract(contract, pg_pool: asyncpg.Pool) -> None:  # type: ignore[no-untyped-def]  # parametrized contract callable
    """Fails if the durable reset ignores held call capacity (Plan 3d Task 2)."""
    admission = PostgresCallAdmission(pg_pool, AdmissionConfig(2, ADMISSION_TTL_SECONDS, 30))
    await admission.provision()
    stores = postgres_stores(pg_pool, PolicyConfig("test"))
    await contract(PostgresDemoReset(pg_pool), admission, stores, stores.contacts)


async def test_reset_and_reserve_racing_never_clear_under_a_held_slot(
    pg_pool: asyncpg.Pool, database_url: str, pg_schema: tuple[str, tuple[str, ...]]
) -> None:
    """Fails if a reset and a call start racing through independent connections deadlock, or
    the reset clears data although the start had already reserved (the shared lock order:
    slot rows, then the calls table)."""
    from receptionist.adapters.postgres.pool import PostgresTarget, create_pool

    schema, _ = pg_schema
    other = await create_pool(PostgresTarget(database_url, schema=schema))
    config = AdmissionConfig(2, 60, 30)
    try:
        starts = PostgresCallAdmission(other, config)
        await starts.provision()
        contacts = demo_seed().contacts
        marker = "INSERT INTO contacts (contact_id, display_name) VALUES ('marker', 'Marker')"
        outcomes = set()
        for _ in range(10):
            await pg_pool.execute(marker + " ON CONFLICT DO NOTHING")
            reset_result, permit = await asyncio.gather(
                PostgresDemoReset(pg_pool).reset(contacts.rows),
                starts.reserve(CallTransport.VOICE_ROOM),
                return_exceptions=True,
            )
            assert not isinstance(permit, BaseException), permit  # never a deadlock
            marker_kept = await pg_pool.fetchval(
                "SELECT count(*) FROM contacts WHERE contact_id = 'marker'"
            )
            if isinstance(reset_result, BaseException):
                # The start reserved first: the reset must have cleared nothing.
                assert isinstance(reset_result, CallLive), reset_result
                assert marker_kept == 1
                outcomes.add("start first")
            else:
                # The reset ran first, then the start reserved on the kept slot rows.
                assert marker_kept == 0
                outcomes.add("reset first")
            assert await starts.cancel_pending(permit.permit_id) is True
        assert outcomes  # at least one ordering observed; both are checked when they occur
    finally:
        await other.close()
