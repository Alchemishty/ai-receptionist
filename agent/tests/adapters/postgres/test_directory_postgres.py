import asyncio
from collections.abc import AsyncIterator

import asyncpg
import pytest

from receptionist.adapters.postgres.directory import (
    LISTENER_APPLICATION_NAME,
    PostgresDirectorySource,
)
from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.brain.ports.storage import ContactImportRow
from receptionist.core.ids import NumberE164
from tests.adapters.postgres.conftest import STORE_POLICY
from tests.contracts.directory_contract import ALL_DIRECTORY_CONTRACTS
from tests.contracts.stores import Stores

pytestmark = pytest.mark.db


@pytest.mark.parametrize("contract", ALL_DIRECTORY_CONTRACTS, ids=lambda c: c.__name__)
async def test_postgres_directory_source_meets_contract(
    contract,  # type: ignore[no-untyped-def]  # parametrised contract runner
    pg_pool: asyncpg.Pool,
    database_url: str,
) -> None:
    """Fails if the Postgres snapshot drifts from what the fake promises: a contact, rule or
    linked company the stores hold is missing from what calls are screened against."""

    async def make() -> Stores:
        bundle = postgres_stores(pg_pool, STORE_POLICY)
        return Stores(
            bundle.contacts,
            bundle.contacts,
            bundle.contacts,
            bundle.owner,
            bundle.rules,
            bundle.memory,
            bundle.calls,
            bundle.reviews,
            bundle.jobs,
            bundle.labels,
            bundle.orgs,
            bundle.notices,
            PostgresDirectorySource(pg_pool, PostgresTarget(database_url)),
            bundle.learning,
            bundle.blocks,
        )

    await contract(make)


async def _next(changes: AsyncIterator[None], timeout_seconds: float = 1.0) -> None:
    await asyncio.wait_for(anext(changes), timeout_seconds)


async def _add_contact(pg_pool: asyncpg.Pool, number: str) -> None:
    await postgres_stores(pg_pool, STORE_POLICY).contacts.upsert_contacts(
        [ContactImportRow(f"Person {number[-4:]}", (NumberE164(number),), None, (), False, None)]
    )


async def test_postgres_change_notifies(pg_pool: asyncpg.Pool, database_url: str) -> None:
    """Fails if an owner edit never notifies the worker (the snapshot would wait for the
    periodic refresh), or if a dropped LISTEN connection silently stops notifications for
    the rest of the worker's life."""
    changes = PostgresDirectorySource(pg_pool, PostgresTarget(database_url)).changes()
    try:
        await _next(changes)  # connected
        await _add_contact(pg_pool, "+919990001001")
        await _next(changes)

        terminated = await pg_pool.fetchval(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"
            # Only this database's listener: a live worker on the same server has its own.
            " WHERE application_name = $1 AND datname = current_database()",
            LISTENER_APPLICATION_NAME,
        )
        assert terminated == 1
        await _next(changes)  # reconnected: changes may have been missed
        await _add_contact(pg_pool, "+919990001002")
        await _next(changes)
    finally:
        await changes.aclose()  # type: ignore[attr-defined]  # an async generator underneath
    remaining = await pg_pool.fetchval(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1",
        LISTENER_APPLICATION_NAME,
    )
    assert remaining == 0


async def test_rule_and_owner_edits_notify(pg_pool: asyncpg.Pool, database_url: str) -> None:
    """Fails if a table the snapshot reads has no trigger, so that edit (a new rule, a manual
    block, a changed owner mode, a new company) reaches calls only after a minute."""
    from receptionist.core.ids import RuleId
    from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
    from tests.contracts.storage_contract import OWNER_PROFILE

    stores = postgres_stores(pg_pool, STORE_POLICY)
    changes = PostgresDirectorySource(pg_pool, PostgresTarget(database_url)).changes()
    try:
        await _next(changes)
        await stores.owner.save_profile(OWNER_PROFILE)
        await _next(changes)
        await stores.rules.save(
            Rule(
                RuleId("d1"),
                RuleScope.NUMBER,
                "+919990001003",
                RuleAction.DECLINE,
                "",
                RuleStatus.ACTIVE,
                "owner",
                None,
            )
        )
        await _next(changes)
        await stores.blocks.block(NumberE164("+919990001003"), None)
        await _next(changes)
        acme = await stores.orgs.get_or_create("Acme Loans")
        await _next(changes)
        await stores.orgs.link_number(acme.org_id, NumberE164("+919990001003"))
        await _next(changes)
    finally:
        await changes.aclose()  # type: ignore[attr-defined]  # an async generator underneath


async def test_token_write_triggers_reload(pg_pool: asyncpg.Pool, database_url: str) -> None:
    """Fails if a finished transliteration job (a `name_tokens` write) or a contact's token
    rows don't notify the worker, so a Devanagari form reaches calls only after the 60 s
    reload (identity design §3.2)."""
    from receptionist.brain.ports.storage import NameTokenEntry

    stores = postgres_stores(pg_pool, STORE_POLICY)
    changes = PostgresDirectorySource(pg_pool, PostgresTarget(database_url)).changes()
    try:
        await _next(changes)  # connected
        await stores.contacts.save([NameTokenEntry("rahul", True, "राहुल", "Rahul", "rahul", "llm")])
        await _next(changes)
        await _add_contact(pg_pool, "+919990001004")  # contacts, phones and token rows
        await _next(changes)
        await pg_pool.execute("DELETE FROM contact_name_tokens")
        await _next(changes)
    finally:
        await changes.aclose()  # type: ignore[attr-defined]  # an async generator underneath


async def test_org_index_has_every_company_and_alias(
    pg_pool: asyncpg.Pool, database_url: str
) -> None:
    """Fails if the snapshot's company index misses a company with no linked number, or a
    confirmed alias (`org_alias_keys`), so a claim naming it is never matched to the company."""
    from receptionist.core.orgs import OrgId
    from tests.contracts.storage_contract import OWNER_PROFILE

    await postgres_stores(pg_pool, STORE_POLICY).owner.save_profile(OWNER_PROFILE)
    await pg_pool.execute(
        "INSERT INTO orgs (org_id, name, name_key)"
        " VALUES ('o-sbi', 'State Bank of India', 'state bank of india')"
    )
    await pg_pool.execute(
        "INSERT INTO org_alias_keys (org_id, alias, alias_key) VALUES ('o-sbi', 'SBI', 'sbi')"
    )
    snapshot = await PostgresDirectorySource(pg_pool, PostgresTarget(database_url)).load()
    assert snapshot.org_index.by_key["state bank of india"] == OrgId("o-sbi")
    assert snapshot.org_index.by_key["sbi"] == OrgId("o-sbi")
    assert snapshot.org_index.orgs[OrgId("o-sbi")].name == "State Bank of India"


async def test_snapshot_reloads_on_alias_change(pg_pool: asyncpg.Pool, database_url: str) -> None:
    """Fails if confirming an alias doesn't notify the worker (migration 010b's trigger on
    `org_alias_keys`), so the variant keeps matching nothing until the 60 s reload, or if the
    reloaded snapshot doesn't match it."""
    from tests.contracts.storage_contract import OWNER_PROFILE

    stores = postgres_stores(pg_pool, STORE_POLICY)
    await stores.owner.save_profile(OWNER_PROFILE)
    hdfc = await stores.orgs.get_or_create("HDFC Bank")
    source = PostgresDirectorySource(pg_pool, PostgresTarget(database_url))
    changes = source.changes()
    try:
        await _next(changes)  # connected
        await stores.orgs.add_alias(hdfc.org_id, "HDFC")
        await _next(changes)
    finally:
        await changes.aclose()  # type: ignore[attr-defined]  # an async generator underneath
    snapshot = await source.load()
    assert snapshot.org_index.by_key["hdfc"] == hdfc.org_id
