"""Tracing port. Every LLM call, screener step and policy decision is a span."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Protocol

type AttributeValue = str | int | float | bool | None


class Span(Protocol):
    def set(self, **attributes: AttributeValue) -> None: ...
    def error(self, message: str) -> None: ...


class Tracer(Protocol):
    def span(
        self, name: str, **attributes: AttributeValue
    ) -> AbstractAsyncContextManager[Span]: ...
    async def flush(self) -> None:
        """Wait for background span writes (call before the process exits)."""
        ...
