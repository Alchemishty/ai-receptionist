"""The learning loop as the API's routes see it: review answers and plain-text rules.

`LearningService` needs a chat model, and the API starts without one, so the trace and call
pages work with no model key. `LazyLearning` builds the service on first use; a failed build
is `LearningUnavailable` naming the cause, and the next request tries again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

from receptionist.brain.learning import LearningService
from receptionist.brain.ports.storage import ReviewAnswer
from receptionist.core.ids import CallId, RuleId
from receptionist.core.learning_plan import ApplyResult
from receptionist.core.models import Rule


class LearningUnavailable(Exception):
    """The learning service couldn't be built (no chat model): routes answer 503."""


class Learning(Protocol):
    async def apply_answer(self, review_id: str, answer: ReviewAnswer) -> ApplyResult: ...
    async def propose_from_text(self, instruction: str, origin: CallId | None = None) -> Rule: ...
    async def propose_replacement(self, rule_id: RuleId, instruction: str) -> Rule: ...


class LazyLearning:
    """A `Learning` that builds its `LearningService` on first use and keeps it."""

    def __init__(self, build: Callable[[], Awaitable[LearningService]]) -> None:
        self._build = build
        self._lock = asyncio.Lock()
        self._service: LearningService | None = None

    async def apply_answer(self, review_id: str, answer: ReviewAnswer) -> ApplyResult:
        return await (await self._started()).apply_answer(review_id, answer)

    async def propose_from_text(self, instruction: str, origin: CallId | None = None) -> Rule:
        return await (await self._started()).propose_from_text(instruction, origin)

    async def propose_replacement(self, rule_id: RuleId, instruction: str) -> Rule:
        return await (await self._started()).propose_replacement(rule_id, instruction)

    async def _started(self) -> LearningService:
        async with self._lock:
            if self._service is None:
                try:
                    self._service = await self._build()
                except Exception as error:  # a missing key or bad model config; retried later
                    raise LearningUnavailable(
                        f"the learning service needs a chat model: {type(error).__name__}: {error}"
                    ) from error
            return self._service
