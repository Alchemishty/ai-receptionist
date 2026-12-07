import asyncio

import asyncpg
import pytest

from receptionist.adapters.postgres.tracer import PostgresTracer
from receptionist.brain.ports.call_context import bind_call
from receptionist.core.ids import CallId

pytestmark = pytest.mark.db


async def _rows(pool: asyncpg.Pool) -> dict[str, asyncpg.Record]:
    return {r["name"]: r for r in await pool.fetch("SELECT * FROM spans")}


async def test_nested_spans_record_parent_and_call(pg_pool: asyncpg.Pool) -> None:
    """Fails if the trace reader can't rebuild the step tree of a call."""
    tracer = PostgresTracer(pg_pool)
    with bind_call(CallId("c1"), "v1"):
        async with (
            tracer.span("call.event", kind="CallerTurnFinal"),
            tracer.span("screener.extract") as inner,
        ):
            inner.set(result="ok")
    await tracer.flush()
    rows = await _rows(pg_pool)
    assert rows["screener.extract"]["parent_span_id"] == rows["call.event"]["span_id"]
    assert rows["call.event"]["parent_span_id"] is None
    assert rows["call.event"]["call_id"] == "c1"
    assert rows["screener.extract"]["attributes"] == {"result": "ok"}
    assert rows["screener.extract"]["ended_at"] >= rows["screener.extract"]["started_at"]


async def test_concurrent_tasks_get_independent_parents(pg_pool: asyncpg.Pool) -> None:
    """Fails if spans from the screener and speech tasks running at once get crossed parents."""
    tracer = PostgresTracer(pg_pool)

    async def branch(name: str) -> None:
        async with tracer.span(f"{name}.outer"):
            await asyncio.sleep(0.01)
            async with tracer.span(f"{name}.inner"):
                await asyncio.sleep(0.01)

    await asyncio.gather(branch("a"), branch("b"))
    await tracer.flush()
    rows = await _rows(pg_pool)
    assert rows["a.inner"]["parent_span_id"] == rows["a.outer"]["span_id"]
    assert rows["b.inner"]["parent_span_id"] == rows["b.outer"]["span_id"]


async def test_error_recorded(pg_pool: asyncpg.Pool) -> None:
    """Fails if a traced failure isn't visible in the trace reader."""
    tracer = PostgresTracer(pg_pool)
    async with tracer.span("responder.reply") as span:
        span.error("timeout: slow")
    await tracer.flush()
    assert (await _rows(pg_pool))["responder.reply"]["error"] == "timeout: slow"


async def test_span_write_failure_does_not_raise(pg_pool: asyncpg.Pool) -> None:
    """Fails if a tracing outage raises into, or delays, the call being traced."""
    import time

    import structlog

    # Hidden, not dropped: the session's schema is shared, and later tests need the table.
    await pg_pool.execute("ALTER TABLE spans RENAME TO spans_hidden_by_test")
    try:
        tracer = PostgresTracer(pg_pool)
        with structlog.testing.capture_logs() as logs:
            started = time.monotonic()
            async with tracer.span("call.event") as span:
                span.set(kind="x")
            assert time.monotonic() - started < 0.01  # span exit never waits on the write
            await tracer.flush()
    finally:
        await pg_pool.execute("ALTER TABLE spans_hidden_by_test RENAME TO spans")
    failures = [r for r in logs if r["event"] == "trace_write_failed"]
    assert len(failures) == 1 and failures[0]["error_type"] == "UndefinedTableError"
