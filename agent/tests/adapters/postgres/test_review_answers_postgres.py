"""Review answers on Postgres: two tabs answering one review apply it once (Review Focus 1)."""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.brain.learning import LearningService
from receptionist.brain.ports.storage import EntryPoint, NewCall, NewReviewItem, ReviewAnswer
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.lifecycles import ReviewStatus
from tests.adapters.postgres.conftest import STORE_POLICY
from tests.brain.test_post_call import T0

pytestmark = pytest.mark.db
NUMBER = NumberE164("+919990000777")


async def test_concurrent_review_answers_apply_once(pg_pool: asyncpg.Pool) -> None:
    """Fails if two tabs answering one review at once both write rules, or the second gets an
    error instead of the first answer's result with `already_applied`."""
    stores = postgres_stores(pg_pool, STORE_POLICY)
    await stores.calls.create(
        NewCall(CallId("call-a"), NUMBER, NUMBER, None, "v1", T0, EntryPoint.TEXT)
    )
    review_id = await stores.reviews.create(
        NewReviewItem(
            CallId("call-a"), "Decline?", ("decline", "take_message"), {"number_e164": NUMBER}
        )
    )
    assert review_id is not None
    learning = LearningService(
        stores.reviews,
        stores.rules,
        stores.contacts,
        stores.learning,
        FakeChatModel(),
        TimeoutConfig(),
        RecordingTracer(),
    )
    first, second = await asyncio.gather(
        learning.apply_answer(review_id, ReviewAnswer("decline", None, None)),
        learning.apply_answer(review_id, ReviewAnswer("decline", None, None)),
    )
    assert sorted([first.already_applied, second.already_applied]) == [False, True]
    assert [r.rule_id for r in first.rules] == [r.rule_id for r in second.rules]
    assert await pg_pool.fetchval("SELECT count(*) FROM rules") == 1
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.APPLIED
