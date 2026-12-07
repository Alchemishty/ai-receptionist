"""Scripted ChatModel for pipeline tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Sequence

from pydantic import BaseModel

from receptionist.brain.ports.models import (
    ModelError,
    ModelFailure,
    ModelRole,
    StructuredRequest,
    TextRequest,
)


class FakeChatModel:
    """Returns scripted results in order. A ModelFailure in the script is raised instead."""

    def __init__(
        self,
        structured: dict[ModelRole, list[BaseModel | ModelFailure]] | None = None,
        text: Sequence[Sequence[str] | ModelFailure] = (),
        first_token_delay_seconds: float = 0.0,
    ) -> None:
        self._structured = {role: list(items) for role, items in (structured or {}).items()}
        self._text = list(text)
        self.first_token_delay_seconds = first_token_delay_seconds
        self.structured_calls: list[StructuredRequest[BaseModel]] = []
        self.text_calls: list[TextRequest] = []

    async def structured[T: BaseModel](self, request: StructuredRequest[T]) -> T:
        self.structured_calls.append(request)
        queue = self._structured.get(request.role, [])
        if not queue:
            raise ModelError(f"no scripted {request.role} response left")
        item = queue.pop(0)
        if isinstance(item, ModelFailure):
            raise item
        if not isinstance(item, request.schema):
            raise ModelError(f"scripted {type(item).__name__} is not {request.schema.__name__}")
        return item

    async def flush(self) -> None:
        return None

    async def stream_text(self, request: TextRequest) -> AsyncGenerator[str]:
        self.text_calls.append(request)
        if not self._text:
            raise ModelError("no scripted text response left")
        item = self._text.pop(0)
        if self.first_token_delay_seconds:
            await asyncio.sleep(self.first_token_delay_seconds)
        if isinstance(item, ModelFailure):
            raise item
        for chunk in item:
            yield chunk
