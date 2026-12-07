"""PostgresCallLogReader: the owner's call log over the stored rows (Plan 3c Task 1)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

import asyncpg
import pytest

from receptionist.adapters.postgres.call_log import PostgresCallLogReader
from tests.api.call_log_double import SeedCall
from tests.contracts.call_log_contract import CONTRACTS, scenario

pytestmark = pytest.mark.db


async def seed_calls(pool: asyncpg.Pool, calls: Sequence[SeedCall]) -> None:
    """Write each call's rows as the call path and post-call would have stored them."""
    for call in calls:
        contact_id = None
        if call.contact_name is not None:
            contact_id = f"contact-{call.call_id}"
            await pool.execute(
                "INSERT INTO contacts (contact_id, display_name) VALUES ($1, $2)",
                contact_id,
                call.contact_name,
            )
        await pool.execute(
            "INSERT INTO calls (call_id, number_e164, raw_number, contact_id, config_version,"
            " started_at, ended_at, resolution, ended_by, was_answered, category, summary_line,"
            " summary, importance_score, saved_message, cost_usd)"
            " VALUES ($1, $2, $3, $4, 'test', $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)",
            call.call_id,
            call.number_e164,
            call.raw_number,
            contact_id,
            call.started_at,
            call.ended_at,
            call.resolution.value if call.resolution else None,
            call.ended_by.value if call.ended_by else None,
            call.was_answered,
            call.category,
            call.summary_line,
            call.summary,
            call.importance_score,
            call.saved_message,
            call.cost_usd,
        )
        for turn in call.turns:
            await pool.execute(
                "INSERT INTO call_turns (call_id, turn_seq, turn_index, speaker, text, language,"
                " was_interrupted, latency_ms) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                call.call_id,
                turn.turn_seq,
                turn.turn_index,
                turn.speaker.value,
                turn.text,
                turn.language,
                turn.was_interrupted,
                dict(turn.latency_ms),
            )
        for notice in call.notices:
            await pool.execute(
                "INSERT INTO owner_notices (notice_id, call_id, number_e164, kind, text,"
                " flags, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                notice.notice_id,
                call.call_id,
                notice.number_e164,
                notice.kind.value,
                notice.text,
                list(notice.flags),
                notice.created_at,
            )
        for position, review in enumerate(call.reviews):
            answer = review.answer
            await pool.execute(
                "INSERT INTO review_items (review_id, call_id, question, options, context, status,"
                " answer, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                review.review_id,
                call.call_id,
                review.question,
                list(review.options),
                dict(review.context),
                review.status.value,
                {"choice": answer.choice, "free_text": answer.free_text, "contact_id": None}
                if answer
                else None,
                call.started_at + timedelta(seconds=position),
            )


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda c: c.__name__)
async def test_postgres_call_log_meets_contract(pg_pool, contract):
    """Fails if the SQL views, badges, paging or detail differ from the contract."""
    await seed_calls(pg_pool, scenario())
    await contract(PostgresCallLogReader(pg_pool))
