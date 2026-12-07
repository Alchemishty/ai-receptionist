"""CallLogReader over Postgres: the owner's call log SELECTs (no writes).

A blocked attempt (`was_answered = false`) is built as the minimal record only (spec A6):
its other columns are never read into the result.
"""

from __future__ import annotations

import asyncpg

from receptionist.adapters.postgres.calls import _to_turn
from receptionist.adapters.postgres.errors import storage_errors
from receptionist.adapters.postgres.notices import to_stored_notice
from receptionist.adapters.postgres.read_model import _json_object
from receptionist.adapters.postgres.reviews import _to_item
from receptionist.brain.ports.call_log import (
    OwnerCallDetail,
    OwnerCallFilter,
    OwnerCallPage,
    OwnerCallRow,
    OwnerCallView,
)
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import EndedBy, Resolution

_OWNER_ROWS = """
SELECT c.call_id, c.started_at, c.ended_at, c.number_e164, c.raw_number, c.resolution,
  c.ended_by, c.was_answered, c.category, c.summary_line, c.importance_score,
  c.saved_message IS NOT NULL AS has_saved_message, ct.display_name AS contact_name,
  (SELECT count(*) FROM review_items r WHERE r.call_id = c.call_id AND r.status = 'open')
    AS open_review_count
FROM calls c
LEFT JOIN contacts ct ON ct.contact_id = c.contact_id
"""

type Connection = asyncpg.pool.PoolConnectionProxy[asyncpg.Record]


class PostgresCallLogReader:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def owner_calls(self, filters: OwnerCallFilter) -> OwnerCallPage:
        where, args = _where(filters)
        args.append(filters.limit + 1)  # one extra row says whether another page exists
        query = (
            f"{_OWNER_ROWS} {where} ORDER BY c.started_at DESC, c.call_id DESC LIMIT ${len(args)}"
        )
        with storage_errors("owner_calls"):
            rows = await self._pool.fetch(query, *args)
        page = tuple(_to_row(r) for r in rows[: filters.limit])
        has_more = len(rows) > filters.limit
        next_before = (page[-1].started_at, page[-1].call_id) if has_more else None
        return OwnerCallPage(page, next_before)

    async def owner_call(self, call_id: CallId) -> OwnerCallDetail:
        with storage_errors("owner_call"):
            async with (
                self._pool.acquire() as connection,
                connection.transaction(isolation="repeatable_read", readonly=True),
            ):
                return await _load_detail(connection, call_id)


def _where(filters: OwnerCallFilter) -> tuple[str, list[object]]:
    conditions: list[str] = []
    args: list[object] = []

    def arg(value: object) -> str:
        args.append(value)
        return f"${len(args)}"

    match filters.view:
        case OwnerCallView.ANSWERED:
            conditions.append("c.was_answered")
        case OwnerCallView.BLOCKED:
            conditions.append("NOT c.was_answered")
        case OwnerCallView.ALL:
            pass
    if filters.resolution is not None:
        conditions.append(f"c.resolution = {arg(filters.resolution.value)}")
    if filters.needs_review:
        conditions.append(
            "EXISTS (SELECT 1 FROM review_items r WHERE r.call_id = c.call_id"
            " AND r.status = 'open')"
        )
    if filters.before is not None:
        started_at, before_call_id = filters.before
        conditions.append(f"(c.started_at, c.call_id) < ({arg(started_at)}, {arg(before_call_id)})")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, args


async def _load_detail(connection: Connection, call_id: CallId) -> OwnerCallDetail:
    row = await connection.fetchrow(f"{_OWNER_ROWS} WHERE c.call_id = $1", call_id)
    if row is None:
        raise KeyError(f"no call with id {call_id}")
    owner_row = _to_row(row)
    if not owner_row.was_answered:
        return OwnerCallDetail(owner_row, None, None, (), (), None, ())
    extra = await connection.fetchrow(
        "SELECT summary, saved_message, cost_usd FROM calls WHERE call_id = $1", call_id
    )
    assert extra is not None  # the same row, read in the same snapshot
    turns = await connection.fetch(
        "SELECT * FROM call_turns WHERE call_id = $1 ORDER BY turn_seq", call_id
    )
    notices = await connection.fetch(
        "SELECT * FROM owner_notices WHERE call_id = $1 ORDER BY created_at, notice_id", call_id
    )
    reviews = await connection.fetch(
        "SELECT * FROM review_items WHERE call_id = $1"
        " ORDER BY status <> 'open', created_at, review_id",
        call_id,
    )
    cost_usd = extra["cost_usd"]  # numeric: a Decimal from the driver
    return OwnerCallDetail(
        row=owner_row,
        summary=extra["summary"],
        saved_message=_json_object(extra["saved_message"], "calls.saved_message", call_id),
        turns=tuple(_to_turn(t) for t in turns),
        notices=tuple(to_stored_notice(n) for n in notices),
        cost_usd=float(cost_usd) if cost_usd is not None else None,
        reviews=tuple(_to_item(r) for r in reviews),
    )


def _to_row(row: asyncpg.Record) -> OwnerCallRow:
    call_id = CallId(row["call_id"])
    number = NumberE164(row["number_e164"]) if row["number_e164"] else None
    if not row["was_answered"]:
        return OwnerCallRow.blocked(call_id, row["started_at"], number, row["raw_number"])
    ended_by = EndedBy(row["ended_by"]) if row["ended_by"] else None
    return OwnerCallRow(
        call_id=call_id,
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        number_e164=number,
        raw_number=row["raw_number"],
        contact_name=row["contact_name"],
        resolution=Resolution(row["resolution"]) if row["resolution"] else None,
        ended_by=ended_by,
        category=row["category"],
        summary_line=row["summary_line"],
        importance_score=row["importance_score"],
        has_saved_message=row["has_saved_message"],
        open_review_count=row["open_review_count"],
        is_aborted=ended_by is EndedBy.ERROR,
        was_answered=True,
    )
