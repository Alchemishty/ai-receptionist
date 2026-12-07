"""Tracer that stores spans in Postgres. Best-effort and off the speaking path."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

import asyncpg
import structlog

from receptionist.brain.ports.call_context import current_call_id
from receptionist.brain.ports.tracing import AttributeValue

_current_span_id: ContextVar[str | None] = ContextVar("current_span_id", default=None)
_log = structlog.get_logger()


class PostgresSpan:
    def __init__(self, attributes: dict[str, AttributeValue]) -> None:
        self.attributes = attributes
        self.error_message: str | None = None

    def set(self, **attributes: AttributeValue) -> None:
        self.attributes.update(attributes)

    def error(self, message: str) -> None:
        self.error_message = message


class PostgresTracer:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool
        self._pending: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def span(self, name: str, **attributes: AttributeValue) -> AsyncIterator[PostgresSpan]:
        span_id = uuid.uuid4().hex
        parent_id = _current_span_id.get()
        _current_span_id.set(span_id)
        started_at = datetime.now(UTC)
        call_id = current_call_id.get()
        span = PostgresSpan(dict(attributes))
        try:
            yield span
        finally:
            # A span can end in a different task than it started in (async generators), so
            # restore the parent by value: a ContextVar token can't be reset across contexts.
            _current_span_id.set(parent_id)
            row = (
                span_id,
                call_id,
                parent_id,
                name,
                dict(span.attributes),
                started_at,
                datetime.now(UTC),
                span.error_message,
            )
            task = asyncio.ensure_future(self._write(row))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

    async def _write(self, row: tuple[object, ...]) -> None:
        try:
            await self._pool.execute(
                "INSERT INTO spans (span_id, call_id, parent_span_id, name, attributes,"
                " started_at, ended_at, error) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                *row,
            )
        except Exception as error:  # Tracing outage: log and drop, never break the call.
            _log.warning("trace_write_failed", error_type=type(error).__name__)

    async def flush(self) -> None:
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
