"""NumberMemoryStore over Postgres: post-call's memory, plus the number facts the call's
finish writes (the forward grant, the decline hold) and the pending item from notices."""

from __future__ import annotations

import asyncpg

from receptionist.adapters.postgres.notices import importance_from_json
from receptionist.brain.ports.storage import MemoryUpdate
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import NumberMemory, Resolution
from receptionist.core.triage.types import DeclineHold, ForwardGrant, PendingKind

_PENDING = """
    SELECT CASE WHEN bool_or(kind = 'message') THEN 'message'
                WHEN bool_or(kind = 'missed_call') THEN 'missed_call' END
    FROM owner_notices
    WHERE number_e164 = $1 AND seen_at IS NULL AND superseded_at IS NULL
"""


class PostgresNumberMemory:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def get(self, number_e164: NumberE164) -> NumberMemory | None:
        row = await self._pool.fetchrow(
            "SELECT *, (" + _PENDING + ") AS pending FROM number_memory WHERE number_e164 = $1",
            number_e164,
        )
        if row is None:
            # A pending notice alone counts: post-call may not have written the row yet.
            pending = await self._pool.fetchval(_PENDING, number_e164)
            if pending is None:
                return None
            return NumberMemory(number_e164, 0, (), None, None, pending=PendingKind(pending))
        grant = None
        if row["forward_grant_expires_at"] is not None:
            grant = ForwardGrant(
                row["forward_grant_expires_at"],
                importance_from_json(row["forward_grant_importance"]),
                CallId(row["forward_grant_call_id"]),
            )
        hold_until = row["decline_hold_expires_at"]
        return NumberMemory(
            NumberE164(row["number_e164"]),
            row["call_count"],
            tuple(row["identity_claims"]),
            row["org_name"],
            Resolution(row["last_resolution"]) if row["last_resolution"] else None,
            pending=PendingKind(row["pending"]) if row["pending"] else None,
            forward_grant=grant,
            decline_hold=DeclineHold(hold_until) if hold_until is not None else None,
        )

    async def record_call(self, call_id: CallId, update: MemoryUpdate) -> None:
        """Post-call's update, once per call (`number_memory_calls`); never touches the
        grant or hold columns."""
        claims = [update.identity_claim] if update.identity_claim else []
        async with self._pool.acquire() as connection, connection.transaction():
            inserted = await connection.fetchval(
                "INSERT INTO number_memory_calls (call_id, number_e164) VALUES ($1, $2)"
                " ON CONFLICT (call_id) DO NOTHING RETURNING call_id",
                call_id,
                update.number_e164,
            )
            if inserted is None:
                return  # at least once: this call is already counted
            await connection.execute(
                """
                INSERT INTO number_memory (number_e164, call_count, identity_claims, org_name,
                                           last_resolution)
                VALUES ($1, 1, $2::text[], $3, $4)
                ON CONFLICT (number_e164) DO UPDATE SET
                  call_count = number_memory.call_count + 1,
                  identity_claims = number_memory.identity_claims || EXCLUDED.identity_claims,
                  org_name = coalesce(EXCLUDED.org_name, number_memory.org_name),
                  last_resolution = EXCLUDED.last_resolution,
                  last_seen_at = now()
                """,
                update.number_e164,
                claims,
                update.org_name,
                update.resolution.value,
            )

    async def forget(self, number_e164: NumberE164) -> bool:
        """Delete the number's row (its grant and hold are columns of it). Its counted calls
        (`number_memory_calls`) stay, so a late post-call retry doesn't recount them."""
        deleted = await self._pool.fetchval(
            "DELETE FROM number_memory WHERE number_e164 = $1 RETURNING number_e164", number_e164
        )
        return deleted is not None
