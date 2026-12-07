"""TraceLabelStore over Postgres: append-only labels; the latest label per call wins."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import asyncpg

from receptionist.brain.ports.storage import LabelStep, StepKind, TraceLabel, Verdict
from receptionist.core.ids import CallId


def _to_label(row: asyncpg.Record) -> TraceLabel:
    return TraceLabel(
        row["label_id"],
        CallId(row["call_id"]),
        Verdict(row["verdict"]),
        row["note"],
        row["labeller"],
        row["created_at"],
        LabelStep(StepKind(row["step_kind"]), row["step_ref"]) if row["step_kind"] else None,
    )


class PostgresTraceLabels:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def label(
        self,
        call_id: CallId,
        verdict: Verdict,
        note: str,
        labeller: str,
        step: LabelStep | None = None,
    ) -> str:
        label_id = uuid.uuid4().hex
        try:
            await self._pool.execute(
                "INSERT INTO trace_labels"
                " (label_id, call_id, verdict, note, labeller, step_kind, step_ref)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7)",
                label_id,
                call_id,
                verdict.value,
                note,
                labeller,
                step.kind.value if step else None,
                step.ref if step else None,
            )
        except asyncpg.ForeignKeyViolationError as error:
            raise KeyError(f"no call with id {call_id}") from error
        return label_id

    async def history(self, call_id: CallId) -> list[TraceLabel]:
        rows = await self._pool.fetch(
            "SELECT * FROM trace_labels WHERE call_id = $1 ORDER BY seq", call_id
        )
        return [_to_label(r) for r in rows]

    async def latest(self, call_ids: Sequence[CallId]) -> dict[CallId, TraceLabel]:
        rows = await self._pool.fetch(
            "SELECT DISTINCT ON (call_id) * FROM trace_labels WHERE call_id = ANY($1::text[])"
            " AND step_kind IS NULL ORDER BY call_id, seq DESC",
            list(call_ids),
        )
        return {CallId(r["call_id"]): _to_label(r) for r in rows}
