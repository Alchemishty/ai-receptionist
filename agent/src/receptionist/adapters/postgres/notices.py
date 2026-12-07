"""Owner notices over Postgres (`owner_notices`), and the JSON shapes the triage tables store
(the brief, the importance). The call's notices are inserted by `finish_call`."""

from __future__ import annotations

from datetime import UTC, datetime

import asyncpg

from receptionist.adapters.postgres.errors import storage_errors
from receptionist.brain.ports.storage import StoredNotice
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import (
    Importance,
    MessageBrief,
    Need,
    NoticeChoice,
    NoticeKind,
    Relationship,
)

type Connection = asyncpg.pool.PoolConnectionProxy[asyncpg.Record] | asyncpg.Pool


def brief_json(brief: MessageBrief | None) -> dict[str, str | None] | None:
    if brief is None:
        return None
    return {"who": brief.who, "what": brief.what, "callback_e164": brief.callback_e164}


def brief_from_json(stored: object) -> MessageBrief | None:
    if stored is None:
        return None
    if not isinstance(stored, dict):
        raise ValueError(f"a stored brief must be an object, got {type(stored).__name__}")
    return MessageBrief(stored["who"], stored["what"], stored["callback_e164"])


def importance_json(importance: Importance) -> dict[str, object]:
    return {
        "score": importance.score,
        "relationship": importance.relationship.value,
        "need": importance.need.value,
        "reasons": list(importance.reasons),
    }


def importance_from_json(stored: object) -> Importance:
    if not isinstance(stored, dict):
        raise ValueError(f"a stored importance must be an object, got {type(stored).__name__}")
    return Importance(
        float(stored["score"]),
        Relationship(stored["relationship"]),
        Need(stored["need"]),
        tuple(stored["reasons"]),
    )


def to_stored_notice(row: asyncpg.Record) -> StoredNotice:
    return StoredNotice(
        row["notice_id"],
        CallId(row["call_id"]) if row["call_id"] else None,
        row["number_e164"],
        NoticeKind(row["kind"]),
        row["text"],
        tuple(row["flags"]),
        brief_from_json(row["brief"]),
        tuple(NoticeChoice(o) for o in row["options"]),
        row["created_at"],
        row["seen_at"],
        row["superseded_at"],
        NoticeChoice(row["response"]) if row["response"] else None,
        row["response_reply"],
    )


async def insert_notice(
    connection: Connection, notice: OwnerNotice, call_id: CallId | None, at: datetime
) -> bool:
    """Insert unless its key exists; returns whether this call inserted it."""
    inserted = await connection.fetchval(
        "INSERT INTO owner_notices (notice_id, call_id, number_e164, kind, text, flags,"
        " brief, options, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)"
        " ON CONFLICT (notice_id) DO NOTHING RETURNING notice_id",
        notice.notice_key,
        call_id,
        notice.number_e164,
        notice.kind.value,
        notice.text,
        list(notice.flags),
        brief_json(notice.brief),
        [o.value for o in notice.options],
        at,
    )
    return inserted is not None


class PostgresNoticeStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def list_unseen(self) -> tuple[StoredNotice, ...]:
        with storage_errors("list_unseen"):
            rows = await self._pool.fetch(
                "SELECT * FROM owner_notices WHERE seen_at IS NULL AND superseded_at IS NULL"
                " ORDER BY created_at DESC, notice_id DESC"
            )
        return tuple(to_stored_notice(r) for r in rows)

    async def get(self, notice_id: str) -> StoredNotice:
        row = await self._pool.fetchrow(
            "SELECT * FROM owner_notices WHERE notice_id = $1", notice_id
        )
        if row is None:
            raise KeyError(f"no owner notice with id {notice_id}")
        return to_stored_notice(row)

    async def mark_seen(self, notice_id: str) -> None:
        updated = await self._pool.fetchval(
            "UPDATE owner_notices SET seen_at = coalesce(seen_at, $2) WHERE notice_id = $1"
            " RETURNING notice_id",
            notice_id,
            datetime.now(UTC),
        )
        if updated is None:
            raise KeyError(f"no owner notice with id {notice_id}")

    async def record_response(
        self, notice_id: str, choice: NoticeChoice, *, reply: str | None = None
    ) -> StoredNotice:
        row = await self._pool.fetchrow(
            "UPDATE owner_notices SET response = $2, seen_at = coalesce(seen_at, $3),"
            " response_reply = $4"
            " WHERE notice_id = $1 RETURNING *",
            notice_id,
            choice.value,
            datetime.now(UTC),
            reply,
        )
        if row is None:
            raise KeyError(f"no owner notice with id {notice_id}")
        return to_stored_notice(row)

    async def create_system(self, key: str, text: str) -> None:
        notice = OwnerNotice(key, NoticeKind.SYSTEM, text, None, (), None, ())
        with storage_errors("create_system"):
            await insert_notice(self._pool, notice, None, datetime.now(UTC))
