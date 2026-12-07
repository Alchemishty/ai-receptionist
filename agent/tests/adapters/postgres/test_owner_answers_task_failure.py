"""A crashed owner-answer background task must be logged, never die silently."""

from __future__ import annotations

import asyncio
from typing import cast

import asyncpg
from structlog.testing import capture_logs

from receptionist.adapters.postgres.owner_rings import PostgresOwnerAnswers
from receptionist.adapters.postgres.pool import PostgresTarget


async def test_crashed_listen_task_is_logged(monkeypatch) -> None:
    """Fails if the listener task can die from an unexpected error without an error log, which
    would silently stop every owner answer in the process."""
    not_a_pool = cast(asyncpg.Pool, object())  # both background tasks are replaced below
    answers = PostgresOwnerAnswers(not_a_pool, PostgresTarget("postgresql://unused"))

    async def no_connect() -> None:
        return None

    async def crash() -> None:
        raise RuntimeError("listener broke")

    monkeypatch.setattr(answers, "_connect", no_connect)
    monkeypatch.setattr(answers, "_listen", crash)
    with capture_logs() as logs:
        await answers.start()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await answers.stop()
    failures = [log for log in logs if log["event"] == "owner_answer_task_failed"]
    assert failures == [
        {
            "event": "owner_answer_task_failed",
            "log_level": "error",
            "task": "owner_answer_listen",
            "error_type": "RuntimeError",
            "error_message": "listener broke",
        }
    ]
