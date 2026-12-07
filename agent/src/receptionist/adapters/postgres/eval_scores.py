"""EvalScoreStore over Postgres: batch INSERT with ON CONFLICT upsert."""

from __future__ import annotations

from collections.abc import Sequence

import asyncpg

from receptionist.brain.ports.storage import CheckVerdict, EvalScore
from receptionist.core.ids import CallId


def eval_score_from_row(row: asyncpg.Record) -> EvalScore:
    return EvalScore(
        row["score_id"],
        CallId(row["call_id"]),
        row["check_name"],
        CheckVerdict(row["verdict"]),
        row["detail"],
        row["scored_at"],
    )


class PostgresEvalScores:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def save_scores(self, scores: Sequence[EvalScore]) -> None:
        if not scores:
            return
        # Batch INSERT with ON CONFLICT (call_id, check_name) DO UPDATE
        await self._pool.executemany(
            "INSERT INTO eval_scores"
            " (score_id, call_id, check_name, verdict, detail, scored_at)"
            " VALUES ($1, $2, $3, $4, $5, $6)"
            " ON CONFLICT (call_id, check_name) DO UPDATE"
            " SET verdict = EXCLUDED.verdict,"
            "     detail = EXCLUDED.detail,"
            "     scored_at = EXCLUDED.scored_at,"
            "     score_id = EXCLUDED.score_id",
            [
                (
                    score.score_id,
                    score.call_id,
                    score.check_name,
                    score.verdict.value,
                    score.detail,
                    score.scored_at,
                )
                for score in scores
            ],
        )

    async def for_call(self, call_id: CallId) -> tuple[EvalScore, ...]:
        rows = await self._pool.fetch(
            "SELECT * FROM eval_scores WHERE call_id = $1 ORDER BY check_name", call_id
        )
        return tuple(eval_score_from_row(r) for r in rows)
