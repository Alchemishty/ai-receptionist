"""CallStore over Postgres: call rows, the event log, turns, decisions and LLM usage.

Every write is idempotent by key (`INSERT … ON CONFLICT DO NOTHING`), and driver errors
leave as the port's typed storage errors (runtime design §7.4).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import asyncpg

from receptionist.adapters.postgres.errors import storage_errors
from receptionist.adapters.postgres.notices import importance_json, insert_notice
from receptionist.adapters.postgres.owner import to_owner_profile
from receptionist.brain.ports.storage import (
    CallBundle,
    CallSummary,
    DecisionRecord,
    EntryPoint,
    FinishResult,
    LlmCallRecord,
    LoggedEvent,
    NewCall,
    PermanentStorageError,
    PostCallReport,
    Speaker,
    StoredAnalysis,
    StoredEvent,
    TurnRecord,
)
from receptionist.core.call.commands import CallEnded
from receptionist.core.config import PolicyConfig
from receptionist.core.event_codec import encode_event
from receptionist.core.ids import CallId, ContactId, NumberE164
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.grant import ClearGrant, GrantWrite, KeepGrant, SetGrant
from receptionist.core.triage.mode import StepToBusy, SuggestDnd, mode_step
from receptionist.core.triage.notices import OwnerNotice, mode_notices
from receptionist.core.triage.types import MessageBrief, SavedMessage


class PostgresCallStore:
    def __init__(self, pool: asyncpg.Pool, policy: PolicyConfig) -> None:
        self._pool = pool
        self._policy = policy  # the mode step's window and counts (spec §7.5)

    async def create(self, call: NewCall) -> None:
        with storage_errors("create"):
            await self._pool.execute(
                "INSERT INTO calls (call_id, number_e164, raw_number, contact_id, config_version,"
                " started_at, entry_point) VALUES ($1, $2, $3, $4, $5, $6, $7)"
                " ON CONFLICT (call_id) DO NOTHING",
                call.call_id,
                call.number_e164,
                call.raw_number,
                call.contact_id,
                call.config_version,
                call.started_at,
                call.entry_point.value,
            )

    async def append_event(self, call_id: CallId, event: LoggedEvent) -> None:
        stored = StoredEvent(event.event_id, *encode_event(event), event.occurred_at)
        with storage_errors("append_event"):
            await self._pool.execute(
                "INSERT INTO call_events (event_id, call_id, kind, payload, occurred_at)"
                " VALUES ($1, $2, $3, $4, $5) ON CONFLICT (event_id) DO NOTHING",
                stored.event_id,
                call_id,
                stored.kind,
                dict(stored.payload),
                stored.occurred_at,
            )

    async def append_turn(self, call_id: CallId, turn: TurnRecord) -> None:
        with storage_errors("append_turn"):
            await self._pool.execute(
                "INSERT INTO call_turns (call_id, turn_seq, turn_index, speaker, text, language,"
                " was_interrupted, latency_ms) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)"
                " ON CONFLICT (call_id, turn_seq) DO NOTHING",
                call_id,
                turn.turn_seq,
                turn.turn_index,
                turn.speaker.value,
                turn.text,
                turn.language,
                turn.was_interrupted,
                dict(turn.latency_ms),
            )

    async def append_decision(self, call_id: CallId, decision: DecisionRecord) -> None:
        with storage_errors("append_decision"):
            await self._insert_decision(call_id, decision)

    async def _insert_decision(self, call_id: CallId, decision: DecisionRecord) -> None:
        await self._pool.execute(
            """
            INSERT INTO decisions (call_id, decision_seq, turn_index, goal, say_hint, rules_fired,
              identity_status, verification, risk_score, risk_flags, purpose, purpose_confidence,
              conflicting_rules, weak_signals, relationship, need, importance, mode, actions)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17,
              $18, $19)
            ON CONFLICT (call_id, decision_seq) DO NOTHING
            """,
            call_id,
            decision.decision_seq,
            decision.turn_index,
            decision.goal,
            decision.say_hint,
            list(decision.rules_fired),
            decision.identity_status,
            decision.verification,
            decision.risk_score,
            list(decision.risk_flags),
            decision.purpose,
            decision.purpose_confidence,
            list(decision.conflicting_rules),
            list(decision.weak_signals),
            decision.relationship,
            decision.need,
            decision.importance,
            decision.mode,
            list(decision.actions),
        )

    async def append_llm_call(self, call_id: CallId | None, record: LlmCallRecord) -> None:
        with storage_errors("append_llm_call"):
            await self._insert_llm_call(call_id, record)

    async def _insert_llm_call(self, call_id: CallId | None, record: LlmCallRecord) -> None:
        await self._pool.execute(
            """
            INSERT INTO llm_calls (llm_call_id, call_id, role, model, prompt_version,
              config_version, system_text, messages, output, result, stop_reason, latency_ms,
              first_token_ms, tokens_in, tokens_out, cache_read_tokens, fallback_used, started_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17,
                    $18)
            ON CONFLICT (llm_call_id) DO NOTHING
            """,
            record.llm_call_id,
            call_id,
            record.role,
            record.model,
            record.prompt_version,
            record.config_version,
            record.system_text,
            [dict(m) for m in record.messages],
            {"text": record.output}
            if isinstance(record.output, str)
            else (dict(record.output) if record.output is not None else None),
            record.result,
            record.stop_reason,
            record.latency_ms,
            record.first_token_ms,
            record.tokens_in,
            record.tokens_out,
            record.cache_read_tokens,
            record.fallback_used,
            record.started_at,
        )

    async def unattached_llm_calls(self, limit: int) -> list[LlmCallRecord]:
        with storage_errors("unattached_llm_calls"):
            rows = await self._pool.fetch(
                "SELECT * FROM llm_calls WHERE call_id IS NULL ORDER BY seq DESC LIMIT $1", limit
            )
        return [_to_llm_call(r) for r in reversed(rows)]

    async def finish_call(self, call_id: CallId, ended: CallEnded) -> FinishResult:
        with storage_errors("finish_call"):
            async with self._pool.acquire() as connection, connection.transaction():
                return await self._finish(connection, call_id, ended)

    async def _finish(
        self,
        connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record],
        call_id: CallId,
        ended: CallEnded,
    ) -> FinishResult:
        """One transaction (spec §7.5); a failure anywhere rolls every part back."""
        importance = ended.importance
        updated = await connection.fetchval(
            "UPDATE calls SET resolution = $2, ended_by = $3, ended_at = $4, was_answered = $5,"
            " importance_score = $6, importance_reasons = $7, relationship = $8, need = $9"
            " WHERE call_id = $1 RETURNING call_id",
            call_id,
            ended.resolution.value,
            ended.ended_by.value,
            ended.ended_at,
            ended.was_answered,
            importance.score if importance else None,
            list(importance.reasons) if importance else None,
            importance.relationship.value if importance else None,
            importance.need.value if importance else None,
        )
        if updated is None:
            raise PermanentStorageError(f"finish_call failed: no call with id {call_id}")
        for notice in ended.notices.notices:
            await insert_notice(connection, notice, call_id, ended.ended_at)
        superseded = ended.notices.supersedes_call_id
        if superseded is not None:
            await connection.execute(
                "UPDATE owner_notices SET superseded_at = $2 WHERE call_id = $1"
                " AND seen_at IS NULL AND superseded_at IS NULL",
                superseded,
                ended.ended_at,
            )
        number = ended.number_e164
        if number is not None:
            await _write_grant(connection, number, ended.grant_write)
            if ended.decline_hold is not None:
                await connection.execute(
                    "INSERT INTO number_memory (number_e164, decline_hold_expires_at)"
                    " VALUES ($1, $2) ON CONFLICT (number_e164)"
                    " DO UPDATE SET decline_hold_expires_at = EXCLUDED.decline_hold_expires_at",
                    number,
                    ended.decline_hold.expires_at,
                )
        if ended.owner_declined_at is None:
            return FinishResult(())
        return FinishResult(await self._mode_step(connection, call_id, ended))

    async def _mode_step(
        self,
        connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record],
        call_id: CallId,
        ended: CallEnded,
    ) -> tuple[OwnerNotice, ...]:
        """The automatic mode step under the owner row's lock (Decision 6): it is decided on
        the declines committed before it, so two finishes can't both step."""
        inserted_call_id = await connection.fetchval(
            "INSERT INTO owner_declines (call_id, declined_at) VALUES ($1, $2)"
            " ON CONFLICT (call_id) DO NOTHING RETURNING call_id",
            call_id,
            ended.owner_declined_at,
        )
        if inserted_call_id is None:
            return ()  # The committed decline already made its mode decision.
        row = await connection.fetchrow("SELECT * FROM owner_profile WHERE id = 1 FOR UPDATE")
        if row is None:
            return ()
        owner = to_owner_profile(row)
        policy = self._policy
        since = ended.ended_at - timedelta(minutes=policy.decline_window_minutes)
        times = [
            r["declined_at"]
            for r in await connection.fetch(
                "SELECT declined_at FROM owner_declines WHERE declined_at BETWEEN $1 AND $2",
                since,
                ended.ended_at,
            )
        ]
        step = mode_step(owner, times, ended.ended_at, policy)
        if isinstance(step, StepToBusy):
            await connection.execute(
                "UPDATE owner_profile SET mode = 'busy', mode_source = 'auto',"
                " mode_expires_at = $1, updated_at = now() WHERE id = 1",
                step.expires_at,
            )
        elif isinstance(step, SuggestDnd):
            recent = await connection.fetchval(
                "SELECT count(*) FROM owner_notices WHERE kind = 'mode_suggestion'"
                " AND created_at >= $1",
                since,
            )
            if recent:
                return ()
        inserted = []
        for notice in mode_notices(step, call_id):
            if await insert_notice(connection, notice, call_id, ended.ended_at):
                inserted.append(notice)
        return tuple(inserted)

    async def load_for_post_call(self, call_id: CallId) -> CallBundle:
        with storage_errors("load_for_post_call"):
            return await self._load_for_post_call(call_id)

    async def _load_for_post_call(self, call_id: CallId) -> CallBundle:
        row = await self._pool.fetchrow("SELECT * FROM calls WHERE call_id = $1", call_id)
        if row is None:
            raise KeyError(f"no call with id {call_id}")
        summary = CallSummary(
            CallId(row["call_id"]),
            NumberE164(row["number_e164"]) if row["number_e164"] else None,
            row["raw_number"],
            ContactId(row["contact_id"]) if row["contact_id"] else None,
            row["config_version"],
            row["started_at"],
            row["ended_at"],
            Resolution(row["resolution"]) if row["resolution"] else None,
            EndedBy(row["ended_by"]) if row["ended_by"] else None,
            row["was_answered"],
            EntryPoint(row["entry_point"]),
        )
        turns = await self._pool.fetch(
            "SELECT * FROM call_turns WHERE call_id = $1 ORDER BY seq", call_id
        )
        decisions = await self._pool.fetch(
            "SELECT * FROM decisions WHERE call_id = $1 ORDER BY seq", call_id
        )
        events = await self._pool.fetch(
            "SELECT * FROM call_events WHERE call_id = $1 ORDER BY seq", call_id
        )
        llm_calls = await self._pool.fetch(
            "SELECT * FROM llm_calls WHERE call_id = $1 ORDER BY seq", call_id
        )
        return CallBundle(
            summary,
            tuple(_to_turn(t) for t in turns),
            tuple(_to_decision(d) for d in decisions),
            tuple(
                StoredEvent(e["event_id"], e["kind"], dict(e["payload"]), e["occurred_at"])
                for e in events
            ),
            tuple(_to_llm_call(c) for c in llm_calls),
            _to_saved_message(row["saved_message"]),
        )

    async def save_message(self, call_id: CallId, saved: SavedMessage) -> None:
        with storage_errors("save_message"):
            updated = await self._pool.fetchval(
                """
                UPDATE calls
                SET saved_message = CASE
                    WHEN (saved_message ->> 'saved_at')::timestamptz
                        > ($2::jsonb ->> 'saved_at')::timestamptz
                    THEN saved_message ELSE $2::jsonb END
                WHERE call_id = $1
                RETURNING call_id
                """,
                call_id,
                {
                    "who": saved.brief.who,
                    "what": saved.brief.what,
                    "callback_e164": saved.brief.callback_e164,
                    "saved_at": saved.saved_at.isoformat(),
                },
            )
        if updated is None:
            raise PermanentStorageError(f"save_message failed: no call with id {call_id}")

    async def save_post_call(self, call_id: CallId, report: PostCallReport) -> None:
        updated = await self._pool.fetchval(
            """
            UPDATE calls SET summary_line = $2, summary = $3, category = $4, entities = $5,
              cost_usd = $6
            WHERE call_id = $1 RETURNING call_id
            """,
            call_id,
            report.summary_line,
            report.summary,
            report.category,
            dict(report.entities),
            report.cost_usd,
        )
        if updated is None:
            raise KeyError(f"no call with id {call_id}")

    async def load_analysis(self, call_id: CallId) -> StoredAnalysis | None:
        row = await self._pool.fetchrow(
            "SELECT post_call_analysis, post_call_prompt_version FROM calls WHERE call_id = $1",
            call_id,
        )
        if row is None:
            raise KeyError(f"no call with id {call_id}")
        analysis, version = row["post_call_analysis"], row["post_call_prompt_version"]
        if analysis is None or version is None:
            return None
        return StoredAnalysis(dict(analysis), version)

    async def save_analysis(self, call_id: CallId, stored: StoredAnalysis) -> None:
        updated = await self._pool.fetchval(
            "UPDATE calls SET post_call_analysis = $2, post_call_prompt_version = $3"
            " WHERE call_id = $1 RETURNING call_id",
            call_id,
            dict(stored.analysis),
            stored.prompt_version,
        )
        if updated is None:
            raise KeyError(f"no call with id {call_id}")


def _to_turn(row: asyncpg.Record) -> TurnRecord:
    return TurnRecord(
        row["turn_seq"],
        row["turn_index"],
        Speaker(row["speaker"]),
        row["text"],
        row["language"],
        row["was_interrupted"],
        dict(row["latency_ms"]),
    )


def _to_decision(row: asyncpg.Record) -> DecisionRecord:
    return DecisionRecord(
        row["decision_seq"],
        row["turn_index"],
        row["goal"],
        row["say_hint"],
        tuple(row["rules_fired"]),
        row["identity_status"],
        row["verification"],
        row["risk_score"],
        tuple(row["risk_flags"]),
        row["purpose"],
        row["purpose_confidence"],
        tuple(row["conflicting_rules"]),
        tuple(row["weak_signals"]),
        row["relationship"],
        row["need"],
        row["importance"],
        row["mode"],
        tuple(row["actions"]),
    )


def _to_llm_call(row: asyncpg.Record) -> LlmCallRecord:
    output = row["output"]
    if isinstance(output, dict) and set(output) == {"text"}:
        output = output["text"]
    return LlmCallRecord(
        row["llm_call_id"],
        row["role"],
        row["model"],
        row["prompt_version"],
        row["config_version"],
        row["system_text"],
        tuple(dict(m) for m in row["messages"]),
        output,
        row["result"],
        row["stop_reason"],
        row["latency_ms"],
        row["first_token_ms"],
        row["tokens_in"],
        row["tokens_out"],
        row["cache_read_tokens"],
        row["fallback_used"],
        row["started_at"],
    )


def _to_saved_message(stored: object) -> SavedMessage | None:
    """The stored `calls.saved_message` JSON as a message; raises naming a missing field."""
    if stored is None:
        return None
    if not isinstance(stored, dict):
        raise ValueError(f"calls.saved_message must be an object, got {type(stored).__name__}")
    try:
        brief = MessageBrief(stored["who"], stored["what"], stored["callback_e164"])
        return SavedMessage(brief, datetime.fromisoformat(stored["saved_at"]))
    except KeyError as missing:
        raise ValueError(f"calls.saved_message is missing {missing}") from None


async def _write_grant(
    connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record], number: str, write: GrantWrite
) -> None:
    """Only the grant columns; `KeepGrant` writes nothing (Decision 12)."""
    match write:
        case SetGrant(grant):
            await connection.execute(
                "INSERT INTO number_memory (number_e164, forward_grant_expires_at,"
                " forward_grant_importance, forward_grant_call_id) VALUES ($1, $2, $3, $4)"
                " ON CONFLICT (number_e164) DO UPDATE SET"
                " forward_grant_expires_at = EXCLUDED.forward_grant_expires_at,"
                " forward_grant_importance = EXCLUDED.forward_grant_importance,"
                " forward_grant_call_id = EXCLUDED.forward_grant_call_id",
                number,
                grant.expires_at,
                importance_json(grant.importance),
                grant.granted_by_call_id,
            )
        case ClearGrant():
            await connection.execute(
                "UPDATE number_memory SET forward_grant_expires_at = NULL,"
                " forward_grant_importance = NULL, forward_grant_call_id = NULL"
                " WHERE number_e164 = $1",
                number,
            )
        case KeepGrant():
            pass
