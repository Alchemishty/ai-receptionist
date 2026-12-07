"""CallAdmission over Postgres (migration 021). Database time is the one clock for deadlines
across the API and voice job processes.

Deadlines are judged with `clock_timestamp()` read after the row locks are held, never the
transaction's start time: a claim that queued behind a lock past the deadline is refused.

Lock order (shared with `PostgresDemoReset`): `call_slots` rows in ascending `slot_number`,
then, only for reset, the `calls` table. Reserve and reconcile lock every capped slot row in
that order; claim, release and cancel lock the single row holding their permit. No
transaction here touches `calls`, so none can wait on a call's writes."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

import asyncpg

from receptionist.adapters.postgres.errors import storage_errors
from receptionist.brain.ports.call_admission import (
    CallCapacityExceeded,
    CallPermit,
    PermitUnavailable,
    SlotView,
)
from receptionist.core.call_admission import (
    AdmissionConfig,
    CallTransport,
    PermitId,
    SlotAction,
    SlotPhase,
    effective_phase,
    retry_after_seconds,
    slot_transition,
)

_COLUMNS = (
    "slot_number, phase, permit_id, transport, owner_id, reserved_at, pending_expires_at,"
    " claimed_at"
)


async def _clock(connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record]) -> datetime:
    """The database's current time (not the transaction start)."""
    now: datetime = await connection.fetchval("SELECT clock_timestamp()")
    return now


def _phase(row: asyncpg.Record, now: datetime) -> SlotPhase:
    return effective_phase(SlotPhase(row["phase"]), row["pending_expires_at"], now)


def _permit(row: asyncpg.Record) -> CallPermit:
    return CallPermit(
        PermitId(row["permit_id"]),
        row["slot_number"],
        CallTransport(row["transport"]),
        row["reserved_at"],
        row["pending_expires_at"],
        row["owner_id"],
        row["claimed_at"],
    )


_FREE = (
    "UPDATE call_slots SET phase = $2, permit_id = NULL, transport = NULL, owner_id = NULL,"
    " reserved_at = NULL, pending_expires_at = NULL, claimed_at = NULL WHERE slot_number = $1"
)


class PostgresCallAdmission:
    def __init__(self, pool: asyncpg.Pool, config: AdmissionConfig) -> None:
        self._pool = pool
        self._config = config

    async def provision(self) -> None:
        """Ensure a row exists for every capped slot (idempotent; data, not DDL)."""
        with storage_errors("call_slots.provision"):
            await self._pool.execute(
                "INSERT INTO call_slots (slot_number) SELECT generate_series(1, $1::int)"
                " ON CONFLICT (slot_number) DO NOTHING",
                self._config.max_concurrent_calls,
            )

    async def reserve(self, transport: CallTransport) -> CallPermit:
        with storage_errors("call_slots.reserve"):
            async with self._pool.acquire() as connection, connection.transaction():
                rows = await connection.fetch(
                    f"SELECT {_COLUMNS} FROM call_slots WHERE slot_number <= $1"
                    " ORDER BY slot_number FOR UPDATE",
                    self._config.max_concurrent_calls,
                )
                now = await _clock(connection)
                for row in rows:
                    phase = _phase(row, now)
                    if phase is SlotPhase.FREE:
                        target = slot_transition(phase, SlotAction.RESERVE)
                        expires = now + timedelta(seconds=self._config.pending_ttl_seconds)
                        permit_id = PermitId(secrets.token_urlsafe(24))
                        await connection.execute(
                            "UPDATE call_slots SET phase = $2, permit_id = $3, transport = $4,"
                            " owner_id = NULL, reserved_at = $5, pending_expires_at = $6,"
                            " claimed_at = NULL WHERE slot_number = $1",
                            row["slot_number"],
                            target.value,
                            permit_id,
                            transport.value,
                            now,
                            expires,
                        )
                        return CallPermit(permit_id, row["slot_number"], transport, now, expires)
                pending = [
                    row["pending_expires_at"]
                    for row in rows
                    if _phase(row, now) is SlotPhase.RESERVED
                ]
        raise CallCapacityExceeded(
            retry_after_seconds(pending, now, self._config.capacity_retry_after_seconds)
        )

    async def claim(self, permit_id: PermitId, owner_id: str) -> CallPermit:
        with storage_errors("call_slots.claim"):
            async with self._pool.acquire() as connection, connection.transaction():
                row = await connection.fetchrow(
                    f"SELECT {_COLUMNS} FROM call_slots WHERE permit_id = $1 FOR UPDATE",
                    permit_id,
                )
                now = await _clock(connection)
                if row is None:
                    raise PermitUnavailable("call permit is unknown, cancelled or released")
                phase = _phase(row, now)
                if phase is SlotPhase.ACTIVE:
                    raise PermitUnavailable("call permit was already claimed (a replayed ticket)")
                if phase is SlotPhase.FREE:
                    raise PermitUnavailable("call permit lapsed before a call claimed it")
                target = slot_transition(phase, SlotAction.CLAIM)
                claimed = await connection.fetchrow(
                    f"UPDATE call_slots SET phase = $3, owner_id = $4, claimed_at = $5"
                    f" WHERE slot_number = $1 AND permit_id = $2 RETURNING {_COLUMNS}",
                    row["slot_number"],
                    permit_id,
                    target.value,
                    owner_id,
                    now,
                )
                if claimed is None:  # the row is locked by this transaction
                    raise RuntimeError(f"call slot {row['slot_number']}: vanished during claim")
        return _permit(claimed)

    async def release(self, permit_id: PermitId, owner_id: str) -> bool:
        with storage_errors("call_slots.release"):
            async with self._pool.acquire() as connection, connection.transaction():
                row = await connection.fetchrow(
                    f"SELECT {_COLUMNS} FROM call_slots WHERE permit_id = $1 FOR UPDATE",
                    permit_id,
                )
                phase = SlotPhase(row["phase"]) if row is not None else SlotPhase.FREE
                if row is None or phase is not SlotPhase.ACTIVE or row["owner_id"] != owner_id:
                    return False
                await connection.execute(
                    _FREE, row["slot_number"], slot_transition(phase, SlotAction.RELEASE).value
                )
                return True

    async def cancel_pending(self, permit_id: PermitId) -> bool:
        with storage_errors("call_slots.cancel_pending"):
            async with self._pool.acquire() as connection, connection.transaction():
                row = await connection.fetchrow(
                    f"SELECT {_COLUMNS} FROM call_slots WHERE permit_id = $1 FOR UPDATE",
                    permit_id,
                )
                now = await _clock(connection)
                if row is None or _phase(row, now) is not SlotPhase.RESERVED:
                    return False  # gone, lapsed, or an active call a browser can't free
                target = slot_transition(SlotPhase.RESERVED, SlotAction.CANCEL)
                await connection.execute(_FREE, row["slot_number"], target.value)
                return True

    async def slots(self) -> tuple[SlotView, ...]:
        with storage_errors("call_slots.slots"):
            async with self._pool.acquire() as connection:
                now = await _clock(connection)
                rows = await connection.fetch(
                    f"SELECT {_COLUMNS} FROM call_slots WHERE slot_number <= $1"
                    " ORDER BY slot_number",
                    self._config.max_concurrent_calls,
                )
        views = []
        for row in rows:
            phase = _phase(row, now)
            held = phase is not SlotPhase.FREE
            views.append(
                SlotView(
                    row["slot_number"],
                    phase,
                    CallTransport(row["transport"]) if held else None,
                    row["owner_id"] if held else None,
                )
            )
        return tuple(views)

    async def reconcile_stranded(self) -> tuple[int, ...]:
        """Every slot row, not only the capped ones: a lowered cap leaves no stranded row."""
        with storage_errors("call_slots.reconcile"):
            async with self._pool.acquire() as connection, connection.transaction():
                rows = await connection.fetch(
                    f"SELECT {_COLUMNS} FROM call_slots ORDER BY slot_number FOR UPDATE"
                )
                now = await _clock(connection)
                freed = []
                for row in rows:
                    stored, phase = SlotPhase(row["phase"]), _phase(row, now)
                    if phase is not SlotPhase.FREE:
                        target = slot_transition(phase, SlotAction.RECONCILE)
                        freed.append(row["slot_number"])
                    elif stored is not SlotPhase.FREE:
                        target = slot_transition(stored, SlotAction.EXPIRE)
                    else:
                        continue
                    await connection.execute(_FREE, row["slot_number"], target.value)
        return tuple(freed)
