"""ReviewStore over Postgres. Status changes go through the review lifecycle."""

from __future__ import annotations

import uuid

import asyncpg

from receptionist.brain.ports.storage import (
    EMERGENCY_NO_BLOCK,
    EMERGENCY_YES,
    NewReviewItem,
    ReviewAnswer,
    ReviewItem,
)
from receptionist.core.ids import CallId, ContactId, RuleId
from receptionist.core.lifecycles import ReviewAction, ReviewStatus, review_transition


def _to_item(row: asyncpg.Record) -> ReviewItem:
    raw = row["answer"]
    answer = (
        ReviewAnswer(
            raw["choice"],
            raw["free_text"],
            ContactId(raw["contact_id"]) if raw["contact_id"] else None,
        )
        if raw
        else None
    )
    return ReviewItem(
        row["review_id"],
        CallId(row["call_id"]),
        row["question"],
        tuple(row["options"]),
        dict(row["context"]),
        ReviewStatus(row["status"]),
        answer,
        row["dedupe_key"],
        tuple(RuleId(r["rule_id"]) for r in (row["result"] or {}).get("rules", [])),
    )


class PostgresReviewStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def create(self, item: NewReviewItem) -> str | None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.fetchval(
                "SELECT call_id FROM calls WHERE call_id = $1 FOR UPDATE", item.call_id
            )
            created: str | None = await connection.fetchval(
                "INSERT INTO review_items (review_id, call_id, question, options, context, status,"
                " dedupe_key) VALUES ($1, $2, $3, $4, $5, 'open', $6)"
                " ON CONFLICT (dedupe_key) DO NOTHING RETURNING review_id",
                uuid.uuid4().hex,
                item.call_id,
                item.question,
                list(item.options),
                dict(item.context),
                item.dedupe_key,
            )
        return created

    async def get(self, review_id: str) -> ReviewItem:
        row = await self._pool.fetchrow(
            "SELECT * FROM review_items WHERE review_id = $1", review_id
        )
        if row is None:
            raise KeyError(f"no review item with id {review_id}")
        return _to_item(row)

    async def for_call(self, call_id: CallId) -> list[ReviewItem]:
        rows = await self._pool.fetch(
            "SELECT * FROM review_items WHERE call_id = $1 ORDER BY created_at, review_id", call_id
        )
        return [_to_item(row) for row in rows]

    async def conversion_calls(self) -> list[CallId]:
        rows = await self._pool.fetch(
            "SELECT DISTINCT call_id FROM review_items WHERE status = 'open'"
            " OR jsonb_array_length(coalesce(result->'rules', '[]'::jsonb)) > 0"
        )
        return [CallId(row["call_id"]) for row in rows]

    async def _transition(
        self, review_id: str, action: ReviewAction, answer: ReviewAnswer | None = None
    ) -> ReviewItem:
        async with self._pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT status FROM review_items WHERE review_id = $1 FOR UPDATE", review_id
            )
            if row is None:
                raise KeyError(f"no review item with id {review_id}")
            status = review_transition(ReviewStatus(row["status"]), action)
            answer_json = (
                {
                    "choice": answer.choice,
                    "free_text": answer.free_text,
                    "contact_id": answer.contact_id,
                }
                if answer
                else None
            )
            updated = await connection.fetchrow(
                """
                UPDATE review_items SET status = $2, answer = coalesce($3, answer),
                  answered_at = CASE WHEN $3::jsonb IS NULL THEN answered_at ELSE now() END
                WHERE review_id = $1 RETURNING *
                """,
                review_id,
                status.value,
                answer_json,
            )
        assert updated is not None
        return _to_item(updated)

    async def answer(self, review_id: str, answer: ReviewAnswer) -> ReviewItem:
        return await self._transition(review_id, ReviewAction.ANSWER, answer)

    async def mark_applied(self, review_id: str) -> None:
        await self._transition(review_id, ReviewAction.APPLY)

    async def false_emergency_rate(self) -> tuple[int, int]:
        row = await self._pool.fetchrow(
            "SELECT count(*) FILTER (WHERE answer->>'choice' = ANY($1::text[])) AS false_count,"
            " count(*) FILTER (WHERE answer->>'choice' = ANY($2::text[])) AS answered"
            " FROM review_items WHERE answer IS NOT NULL",
            [EMERGENCY_NO_BLOCK, "severity_none"],
            [
                EMERGENCY_NO_BLOCK,
                EMERGENCY_YES,
                "severity_none",
                "severity_claimed",
                "severity_critical",
                "severity_extreme",
            ],
        )
        assert row is not None  # an aggregate always returns one row
        return row["false_count"], row["answered"]

    async def list_open(self) -> list[ReviewItem]:
        rows = await self._pool.fetch(
            "SELECT * FROM review_items WHERE status = 'open' ORDER BY created_at, review_id"
        )
        return [_to_item(r) for r in rows]
