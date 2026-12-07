"""LazyLearning: the API's learning service, built on first use (no model key at startup)."""

from __future__ import annotations

import pytest

from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.api.learning import LazyLearning, LearningUnavailable
from receptionist.brain.learning import LearningService
from receptionist.brain.ports.storage import ReviewAnswer
from tests.brain.test_learning import review, service


async def test_failed_build_is_unavailable_and_retried() -> None:
    """Fails if a missing model key crashes as a 500-bound exception, is cached forever, or
    hides its cause (the 503 detail must name it)."""
    stores = in_memory_stores()
    review_id = await review(stores, ("block",))
    attempts: list[int] = []

    async def build() -> LearningService:
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("ANTHROPIC_API_KEY: required for the rule parser")
        return service(stores)

    learning = LazyLearning(build)
    with pytest.raises(LearningUnavailable, match="ANTHROPIC_API_KEY"):
        await learning.apply_answer(review_id, ReviewAnswer("block", None, None))
    result = await learning.apply_answer(review_id, ReviewAnswer("block", None, None))
    assert not result.already_applied
    await learning.apply_answer(review_id, ReviewAnswer("block", None, None))
    assert len(attempts) == 2  # built once after the failure, then kept
