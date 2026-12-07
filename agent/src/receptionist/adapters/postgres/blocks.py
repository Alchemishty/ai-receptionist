"""BlockStore over Postgres: the owner's manual block list (`blocked_numbers`)."""

from __future__ import annotations

import asyncpg

from receptionist.adapters.postgres.errors import storage_errors
from receptionist.brain.ports.storage import BlockedNumber
from receptionist.core.ids import CallId, NumberE164


class PostgresBlockStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def block(self, number_e164: NumberE164, origin_call_id: CallId | None) -> None:
        with storage_errors("block_number"):
            await self._pool.execute(
                "INSERT INTO blocked_numbers (number_e164, origin_call_id) VALUES ($1, $2)"
                " ON CONFLICT (number_e164) DO NOTHING",
                number_e164,
                origin_call_id,
            )

    async def unblock(self, number_e164: NumberE164) -> bool:
        with storage_errors("unblock_number"):
            deleted = await self._pool.fetchval(
                "DELETE FROM blocked_numbers WHERE number_e164 = $1 RETURNING number_e164",
                number_e164,
            )
        return deleted is not None

    async def all(self) -> tuple[BlockedNumber, ...]:
        with storage_errors("blocked_numbers"):
            rows = await self._pool.fetch(
                "SELECT number_e164, origin_call_id, blocked_at FROM blocked_numbers"
                " ORDER BY blocked_at DESC, number_e164"
            )
        return tuple(
            BlockedNumber(
                NumberE164(row["number_e164"]),
                row["blocked_at"],
                CallId(row["origin_call_id"]) if row["origin_call_id"] else None,
            )
            for row in rows
        )
