"""CallReadModel over Postgres: the trace reader's SELECTs (no writes).

Event payloads are returned as stored, never decoded with the event codec (L40). Driver
errors leave as the port's typed storage errors (runtime design §7.4).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

import asyncpg

from receptionist.adapters.postgres.calls import _to_decision, _to_llm_call, _to_turn
from receptionist.adapters.postgres.errors import storage_errors
from receptionist.adapters.postgres.eval_scores import eval_score_from_row
from receptionist.adapters.postgres.labels import _to_label
from receptionist.adapters.postgres.notices import to_stored_notice
from receptionist.brain.ports.live import RingStatus
from receptionist.brain.ports.read_model import (
    REVIEW_SAID_MAX_CHARS,
    ActiveRing,
    CallListFilter,
    CallListPage,
    CallListRow,
    CallTrace,
    CallTranscript,
    JsonValue,
    LabelFilter,
    NoticeRow,
    PickerContact,
    RawEvent,
    ReviewCaller,
    SpanRow,
    check_recent_notices_args,
)
from receptionist.brain.ports.storage import EntryPoint, StoredNotice, TraceLabel, Verdict
from receptionist.core.ids import CallId, ContactId, NumberE164
from receptionist.core.models import EndedBy, Resolution

# One row per call with its contact name, turn count and latest label (DISTINCT ON, as in
# `PostgresTraceLabels.latest`). Label columns are prefixed so they don't shadow the call's.
_CALL_ROWS = """
WITH latest_label AS (
  SELECT DISTINCT ON (call_id) * FROM trace_labels WHERE step_kind IS NULL
  ORDER BY call_id, seq DESC
), latest_step AS (
  SELECT DISTINCT ON (call_id, step_kind, step_ref) call_id, verdict FROM trace_labels
  WHERE step_kind IS NOT NULL ORDER BY call_id, step_kind, step_ref, seq DESC
)
SELECT c.*, ct.display_name AS contact_name,
  (SELECT count(*) FROM call_turns t WHERE t.call_id = c.call_id) AS turn_count,
  (SELECT count(*) FROM latest_step s WHERE s.call_id = c.call_id) AS labelled_steps,
  EXISTS (SELECT 1 FROM latest_step s WHERE s.call_id = c.call_id AND s.verdict = 'fail')
    AS has_failed_step,
  l.label_id AS label_id, l.verdict AS label_verdict, l.note AS label_note,
  l.labeller AS label_labeller, l.created_at AS label_created_at
FROM calls c
LEFT JOIN contacts ct ON ct.contact_id = c.contact_id
LEFT JOIN latest_label l ON l.call_id = c.call_id
"""

type Connection = asyncpg.pool.PoolConnectionProxy[asyncpg.Record]


class PostgresCallReadModel:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def active_rings(self, since: datetime) -> tuple[ActiveRing, ...]:
        if since.utcoffset() is None:
            raise ValueError("since: expected timezone-aware UTC timestamp")
        with storage_errors("active_rings"):
            rows = await self._pool.fetch(
                "SELECT r.*, c.resolution, c.ended_by, c.ended_at FROM owner_rings r"
                " JOIN calls c ON c.call_id=r.call_id WHERE r.created_at > $1"
                " ORDER BY r.created_at DESC, r.ring_id DESC",
                since,
            )
        return tuple(_to_active_ring(row) for row in rows)

    async def recent_notices(self, seen_since: datetime, limit: int) -> tuple[StoredNotice, ...]:
        check_recent_notices_args(seen_since, limit)
        with storage_errors("recent_notices"):
            rows = await self._pool.fetch(
                "SELECT * FROM owner_notices WHERE superseded_at IS NULL"
                " AND (seen_at IS NULL OR seen_at > $1)"
                " ORDER BY created_at DESC, notice_id DESC LIMIT $2",
                seen_since,
                limit,
            )
        return tuple(to_stored_notice(row) for row in rows)

    async def review_callers(self, call_ids: Sequence[CallId]) -> dict[CallId, ReviewCaller]:
        with storage_errors("review_callers"):
            rows = await self._pool.fetch(
                "SELECT c.call_id, c.number_e164, c.resolution, c.started_at, nm.call_count,"
                " (SELECT t.text FROM call_turns t WHERE t.call_id = c.call_id"
                "  AND t.speaker = 'caller' ORDER BY length(t.text) DESC, t.turn_seq LIMIT 1)"
                " AS said"
                " FROM calls c LEFT JOIN number_memory nm ON nm.number_e164 = c.number_e164"
                " WHERE c.call_id = ANY($1::text[])",
                list(call_ids),
            )
        return {
            CallId(row["call_id"]): ReviewCaller(
                CallId(row["call_id"]),
                NumberE164(row["number_e164"]) if row["number_e164"] else None,
                _quote(row["said"]),
                Resolution(row["resolution"]) if row["resolution"] else None,
                row["call_count"],
                row["started_at"],
            )
            for row in rows
        }

    async def worker_last_seen(self, agent_name: str) -> datetime | None:
        with storage_errors("worker_last_seen"):
            seen: datetime | None = await self._pool.fetchval(
                "SELECT max(last_seen_at) FROM worker_status WHERE agent_name = $1", agent_name
            )
        return seen

    async def contacts_for_picker(self) -> tuple[PickerContact, ...]:
        with storage_errors("contacts_for_picker"):
            rows = await self._pool.fetch(
                "SELECT c.contact_id, c.display_name,"
                " coalesce(array_agg(p.number_e164 ORDER BY p.number_e164)"
                " FILTER (WHERE p.number_e164 IS NOT NULL), '{}') AS numbers"
                " FROM contacts c LEFT JOIN contact_phones p ON p.contact_id = c.contact_id"
                " GROUP BY c.contact_id, c.display_name"
                " ORDER BY lower(c.display_name), c.contact_id"
            )
        return tuple(
            PickerContact(row["contact_id"], row["display_name"], tuple(row["numbers"]))
            for row in rows
        )

    async def call_transcript(self, call_id: CallId) -> CallTranscript:
        with storage_errors("call_transcript"):
            async with (
                self._pool.acquire() as connection,
                connection.transaction(isolation="repeatable_read", readonly=True),
            ):
                call = await connection.fetchrow(
                    "SELECT resolution, ended_by, ended_at FROM calls WHERE call_id = $1",
                    call_id,
                )
                turns = await connection.fetch(
                    "SELECT * FROM call_turns WHERE call_id = $1 ORDER BY turn_seq", call_id
                )
                decisions = await connection.fetch(
                    "SELECT DISTINCT ON (turn_index) * FROM decisions WHERE call_id = $1"
                    " ORDER BY turn_index, decision_seq DESC",
                    call_id,
                )
        if call is None:
            raise KeyError(f"no call with id {call_id}")
        return CallTranscript(
            call_id,
            tuple(_to_turn(row) for row in turns),
            Resolution(call["resolution"]) if call["resolution"] is not None else None,
            EndedBy(call["ended_by"]) if call["ended_by"] is not None else None,
            call["ended_at"],
            tuple(_to_decision(row) for row in decisions),
        )

    async def list_calls(self, filters: CallListFilter) -> CallListPage:
        where, args = _where(filters)
        args.append(filters.limit + 1)  # one extra row says whether another page exists
        query = (
            f"{_CALL_ROWS} {where} ORDER BY c.started_at DESC, c.call_id DESC LIMIT ${len(args)}"
        )
        with storage_errors("list_calls"):
            rows = await self._pool.fetch(query, *args)
        page = tuple(_to_row(r) for r in rows[: filters.limit])
        has_more = len(rows) > filters.limit
        next_before = (page[-1].started_at, page[-1].call_id) if has_more else None
        return CallListPage(page, next_before)

    async def call_trace(self, call_id: CallId) -> CallTrace:
        with storage_errors("call_trace"):
            async with (
                self._pool.acquire() as connection,
                connection.transaction(isolation="repeatable_read", readonly=True),
            ):
                return await _load_trace(connection, call_id)


def _where(filters: CallListFilter) -> tuple[str, list[object]]:
    """The WHERE clause for the filters, with its positional arguments."""
    conditions: list[str] = []
    args: list[object] = []

    def arg(value: object) -> str:
        args.append(value)
        return f"${len(args)}"

    if filters.resolution is not None:
        conditions.append(f"c.resolution = {arg(filters.resolution.value)}")
    if filters.category is not None:
        conditions.append(f"c.category = {arg(filters.category)}")
    if filters.entry_point is not None:
        conditions.append(f"c.entry_point = {arg(filters.entry_point.value)}")
    if filters.config_version is not None:
        conditions.append(f"c.config_version = {arg(filters.config_version)}")
    if filters.started_from is not None:
        conditions.append(f"c.started_at >= {arg(filters.started_from)}")
    if filters.started_to is not None:
        conditions.append(f"c.started_at < {arg(filters.started_to)}")
    if filters.before is not None:
        started_at, before_call_id = filters.before
        conditions.append(f"(c.started_at, c.call_id) < ({arg(started_at)}, {arg(before_call_id)})")
    match filters.label:
        case LabelFilter.PASS | LabelFilter.FAIL:
            conditions.append(f"l.verdict = {arg(filters.label.value)}")
        case LabelFilter.HAS_FAIL:
            conditions.append(
                "(l.verdict = 'fail' OR EXISTS (SELECT 1 FROM latest_step s"
                " WHERE s.call_id = c.call_id AND s.verdict = 'fail'))"
            )
        case LabelFilter.UNLABELLED:
            conditions.append(
                "NOT EXISTS (SELECT 1 FROM trace_labels tl WHERE tl.call_id = c.call_id)"
            )
        case None:
            pass
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, args


async def _load_trace(connection: Connection, call_id: CallId) -> CallTrace:
    row = await connection.fetchrow(f"{_CALL_ROWS} WHERE c.call_id = $1", call_id)
    if row is None:
        raise KeyError(f"no call with id {call_id}")

    async def fetch(query: str) -> list[asyncpg.Record]:
        return await connection.fetch(query, call_id)

    turns = await fetch("SELECT * FROM call_turns WHERE call_id = $1 ORDER BY seq")
    decisions = await fetch("SELECT * FROM decisions WHERE call_id = $1 ORDER BY seq")
    events = await fetch("SELECT * FROM call_events WHERE call_id = $1 ORDER BY seq")
    llm_calls = await fetch("SELECT * FROM llm_calls WHERE call_id = $1 ORDER BY seq")
    spans = await fetch("SELECT * FROM spans WHERE call_id = $1 ORDER BY started_at, span_id")
    notices = await fetch(
        "SELECT * FROM owner_notices WHERE call_id = $1 ORDER BY created_at, notice_id"
    )
    labels = await fetch("SELECT * FROM trace_labels WHERE call_id = $1 ORDER BY seq")
    eval_scores = await fetch("SELECT * FROM eval_scores WHERE call_id = $1 ORDER BY check_name")
    return CallTrace(
        call=_to_row(row),
        summary=row["summary"],
        entities=_json_object(row["entities"], "calls.entities", call_id),
        saved_message=_json_object(row["saved_message"], "calls.saved_message", call_id),
        importance_reasons=row["importance_reasons"],
        relationship=row["relationship"],
        need=row["need"],
        turns=tuple(_to_turn(t) for t in turns),
        decisions=tuple(_to_decision(d) for d in decisions),
        events=tuple(_to_event(e) for e in events),
        llm_calls=tuple(_to_llm_call(c) for c in llm_calls),
        spans=tuple(_to_span(s) for s in spans),
        notices=tuple(_to_notice(n) for n in notices),
        labels=tuple(_to_label(lab) for lab in labels),
        eval_scores=tuple(eval_score_from_row(s) for s in eval_scores),
    )


def _quote(text: str | None) -> str | None:
    if not text:
        return None
    if len(text) <= REVIEW_SAID_MAX_CHARS:
        return text
    return text[: REVIEW_SAID_MAX_CHARS - 1] + "…"


def _to_row(row: asyncpg.Record) -> CallListRow:
    cost_usd = row["cost_usd"]  # numeric: a Decimal from the driver
    return CallListRow(
        call_id=CallId(row["call_id"]),
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        number_e164=NumberE164(row["number_e164"]) if row["number_e164"] else None,
        raw_number=row["raw_number"],
        contact_id=ContactId(row["contact_id"]) if row["contact_id"] else None,
        contact_name=row["contact_name"],
        resolution=Resolution(row["resolution"]) if row["resolution"] else None,
        ended_by=EndedBy(row["ended_by"]) if row["ended_by"] else None,
        was_answered=row["was_answered"],
        category=row["category"],
        summary_line=row["summary_line"],
        importance_score=row["importance_score"],
        cost_usd=float(cost_usd) if cost_usd is not None else None,
        config_version=row["config_version"],
        entry_point=EntryPoint(row["entry_point"]),
        turn_count=row["turn_count"],
        latest_label=_to_latest_label(row),
        labelled_steps=row["labelled_steps"],
        has_failed_step=row["has_failed_step"],
    )


def _to_latest_label(row: asyncpg.Record) -> TraceLabel | None:
    if row["label_id"] is None:
        return None
    return TraceLabel(
        row["label_id"],
        CallId(row["call_id"]),
        Verdict(row["label_verdict"]),
        row["label_note"],
        row["label_labeller"],
        row["label_created_at"],
    )


def _to_event(row: asyncpg.Record) -> RawEvent:
    payload = _json_object(row["payload"], "call_events.payload", row["event_id"])
    if payload is None:
        raise ValueError(f"call_events.payload is null for event {row['event_id']}")
    return RawEvent(row["event_id"], row["kind"], payload, row["occurred_at"], row["seq"])


def _to_span(row: asyncpg.Record) -> SpanRow:
    attributes = _json_object(row["attributes"], "spans.attributes", row["span_id"])
    if attributes is None:
        raise ValueError(f"spans.attributes is null for span {row['span_id']}")
    return SpanRow(
        row["span_id"],
        row["parent_span_id"],
        row["name"],
        attributes,
        row["started_at"],
        row["ended_at"],
        row["error"],
    )


def _to_notice(row: asyncpg.Record) -> NoticeRow:
    return NoticeRow(
        row["notice_id"],
        row["kind"],
        row["text"],
        tuple(row["flags"]),
        row["created_at"],
        row["seen_at"],
        row["superseded_at"],
    )


def _json_object(stored: object, column: str, row_id: str) -> Mapping[str, JsonValue] | None:
    """A stored JSON object as is; raises naming the column and row if it isn't an object."""
    if stored is None:
        return None
    if not isinstance(stored, dict):
        raise ValueError(
            f"{column} must be a JSON object for {row_id}, got {type(stored).__name__}"
        )
    return stored


def _to_active_ring(row: asyncpg.Record) -> ActiveRing:
    card = _json_object(row["card"], "owner_rings.card", row["ring_id"])
    if card is None:
        raise ValueError(f"owner_rings.card is null for ring {row['ring_id']}")
    return ActiveRing(
        row["ring_id"],
        CallId(row["call_id"]),
        row["attempt"],
        card,
        RingStatus(row["status"]),
        row["created_at"],
        row["answered_at"],
        Resolution(row["resolution"]) if row["resolution"] is not None else None,
        EndedBy(row["ended_by"]) if row["ended_by"] is not None else None,
        row["ended_at"],
    )
