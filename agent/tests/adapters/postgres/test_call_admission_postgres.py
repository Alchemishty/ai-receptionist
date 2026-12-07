"""PostgresCallAdmission: the shared contract, then races across independent connections
(Plan 3d Task 2, Review Focus 1-3)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import asyncpg
import pytest

from receptionist.adapters.postgres.call_admission import PostgresCallAdmission
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.brain.ports.call_admission import (
    CallAdmission,
    CallCapacityExceeded,
    PermitUnavailable,
)
from receptionist.brain.ports.storage import StorageError
from receptionist.core.call_admission import AdmissionConfig, CallTransport, SlotPhase
from tests.contracts.call_admission_contract import CONTRACTS, LONG

pytestmark = pytest.mark.db


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda c: c.__name__)
async def test_postgres_admission_meets_contract(contract, pg_pool: asyncpg.Pool) -> None:  # type: ignore[no-untyped-def]  # contract callables share one signature
    """Fails if the Postgres store drifts from the capacity contract."""

    async def make(config: AdmissionConfig) -> CallAdmission:
        admission = PostgresCallAdmission(pg_pool, config)
        await admission.provision()
        return admission

    await contract(make)


@pytest.fixture
async def independent_pools(
    database_url: str, pg_schema: tuple[str, tuple[str, ...]], pg_pool: asyncpg.Pool
) -> AsyncIterator[list[asyncpg.Pool]]:
    """Ten separate pools (separate processes' connections) on the session schema;
    `pg_pool` first empties the tables."""
    schema, _ = pg_schema
    pools = [await create_pool(PostgresTarget(database_url, schema=schema)) for _ in range(10)]
    try:
        yield pools
    finally:
        await asyncio.gather(*(pool.close() for pool in pools))


async def test_ten_simultaneous_starts_admit_exactly_two(
    independent_pools: list[asyncpg.Pool],
) -> None:
    """Fails if concurrent starts from different processes overrun the cap (a count followed
    by an insert would): exactly two of ten reserve, the rest get a Retry-After."""
    stores = [PostgresCallAdmission(pool, LONG) for pool in independent_pools]
    await stores[0].provision()
    transports = [CallTransport.TEXT_WEB, CallTransport.VOICE_ROOM] * 5
    results = await asyncio.gather(
        *(store.reserve(t) for store, t in zip(stores, transports, strict=True)),
        return_exceptions=True,
    )
    admitted = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, CallCapacityExceeded)]
    assert len(admitted) == 2 and len(refused) == 8
    assert sorted(p.slot_number for p in admitted) == [1, 2]
    assert len({p.permit_id for p in admitted}) == 2


async def test_claim_versus_cancel_has_one_winner(
    independent_pools: list[asyncpg.Pool],
) -> None:
    """Fails if a job's claim and the browser's cancel of the same ticket both succeed
    (a running call whose slot was freed) or both fail (a slot neither holds)."""
    claimer = PostgresCallAdmission(independent_pools[0], LONG)
    canceller = PostgresCallAdmission(independent_pools[1], LONG)
    await claimer.provision()
    for _ in range(10):
        permit = await claimer.reserve(CallTransport.VOICE_ROOM)
        claim, cancelled = await asyncio.gather(
            claimer.claim(permit.permit_id, "job"),
            canceller.cancel_pending(permit.permit_id),
            return_exceptions=True,
        )
        claimed = not isinstance(claim, BaseException)
        if not claimed:
            assert isinstance(claim, PermitUnavailable)
        assert claimed != (cancelled is True)
        (slot,) = [s for s in await claimer.slots() if s.slot_number == permit.slot_number]
        assert slot.phase is (SlotPhase.ACTIVE if claimed else SlotPhase.FREE)
        await claimer.reconcile_stranded()


async def test_database_outage_raises_storage_error_and_keeps_active_slots(
    pg_pool: asyncpg.Pool, database_url: str, pg_schema: tuple[str, tuple[str, ...]]
) -> None:
    """Fails if a lost database connection is reported as an untyped error (the gate can't
    turn it into 503), or reclaims an active call's slot once the database is back."""
    schema, _ = pg_schema
    pool = await create_pool(PostgresTarget(database_url, schema=schema))
    store = PostgresCallAdmission(pool, LONG)
    await store.provision()
    permit = await store.reserve(CallTransport.VOICE_ROOM)
    await store.claim(permit.permit_id, "job-1")
    await pool.close()
    with pytest.raises(StorageError):
        await store.reserve(CallTransport.TEXT_WEB)
    after = PostgresCallAdmission(pg_pool, LONG)
    phases = [s.phase for s in await after.slots()]
    assert phases == [SlotPhase.ACTIVE, SlotPhase.FREE]


async def test_slot_rows_refuse_inconsistent_phases(pg_pool: asyncpg.Pool) -> None:
    """Fails if a hand edit or a bug can store an active slot without its owner, or a free
    slot still carrying a permit, which the stores would then misread."""
    await PostgresCallAdmission(pg_pool, LONG).provision()
    for statement in (
        "UPDATE call_slots SET phase = 'active', permit_id = 'p', transport = 'text_web',"
        " reserved_at = now(), pending_expires_at = now(), claimed_at = now()"
        " WHERE slot_number = 1",
        "UPDATE call_slots SET permit_id = 'p' WHERE slot_number = 1",
        "UPDATE call_slots SET phase = 'gone' WHERE slot_number = 1",
    ):
        with pytest.raises(asyncpg.CheckViolationError):
            await pg_pool.execute(statement)


async def test_claim_that_waits_on_a_lock_past_the_deadline_is_refused(
    independent_pools: list[asyncpg.Pool],
) -> None:
    """Fails if a claim decides expiry with its transaction's start time (`now()`), so a claim
    that queued behind a lock until after the ticket's deadline still starts the call (Task 2
    review M2): expiry must be judged after the row lock is held."""
    store = PostgresCallAdmission(independent_pools[0], AdmissionConfig(2, 0.3, 30))
    await store.provision()
    permit = await store.reserve(CallTransport.VOICE_ROOM)
    holder = await independent_pools[1].acquire()
    try:
        transaction = holder.transaction()
        await transaction.start()
        await holder.execute(
            "SELECT 1 FROM call_slots WHERE permit_id = $1 FOR UPDATE", permit.permit_id
        )
        claim = asyncio.create_task(store.claim(permit.permit_id, "late-job"))
        await asyncio.sleep(0.6)  # the claim has begun and is waiting; the deadline passes
        await transaction.rollback()
        with pytest.raises(PermitUnavailable, match="lapsed"):
            await claim
    finally:
        await independent_pools[1].release(holder)
