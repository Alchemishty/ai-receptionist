"""Tracers for tests: one that records spans, one that does nothing."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from receptionist.brain.ports.tracing import AttributeValue


@dataclass
class RecordedSpan:
    name: str
    attributes: dict[str, AttributeValue] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def set(self, **attributes: AttributeValue) -> None:
        self.attributes.update(attributes)

    def error(self, message: str) -> None:
        self.errors.append(message)


class RecordingTracer:
    def __init__(self) -> None:
        self.spans: list[RecordedSpan] = []

    @asynccontextmanager
    async def span(self, name: str, **attributes: AttributeValue) -> AsyncIterator[RecordedSpan]:
        recorded = RecordedSpan(name, dict(attributes))
        self.spans.append(recorded)
        yield recorded

    async def flush(self) -> None:
        return None

    def named(self, name: str) -> list[RecordedSpan]:
        return [s for s in self.spans if s.name == name]


class NoopTracer(RecordingTracer):
    """Same interface; tests that don't inspect spans use this for clarity."""
