import asyncpg
import pytest

from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.adapters.postgres.tracer import PostgresTracer
from receptionist.brain.ports.tracing import Tracer


async def contract_span_never_swallows_errors(tracer: Tracer) -> None:
    """Fails if tracing hides an exception from the code being traced."""
    with pytest.raises(RuntimeError, match="boom"):
        async with tracer.span("outer"), tracer.span("inner") as span:
            span.set(step=1)
            span.error("about to fail")
            raise RuntimeError("boom")


async def test_recording_tracer_meets_contract() -> None:
    """Fails if the fake tracer behaves differently from the real one."""
    await contract_span_never_swallows_errors(RecordingTracer())


@pytest.mark.db
async def test_postgres_tracer_meets_contract(pg_pool: asyncpg.Pool) -> None:
    """Fails if the Postgres tracer swallows errors from traced code."""
    tracer = PostgresTracer(pg_pool)
    await contract_span_never_swallows_errors(tracer)
    await tracer.flush()


async def contract_span_can_end_in_another_task(tracer: Tracer) -> None:
    """Fails if a span opened in one task and closed in another raises (async generators)."""
    import asyncio

    async def reply():  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        async with tracer.span("responder.reply"):
            yield "a"
            yield "b"

    stream = reply()
    first = await asyncio.ensure_future(anext(stream))
    rest = [chunk async for chunk in stream]
    assert [first, *rest] == ["a", "b"]


async def test_recording_tracer_spans_cross_tasks() -> None:
    """Fails if the fake tracer can't follow a span across tasks like the real one must."""
    await contract_span_can_end_in_another_task(RecordingTracer())


@pytest.mark.db
async def test_postgres_tracer_spans_cross_tasks(pg_pool: asyncpg.Pool) -> None:
    """Fails if a Responder span started in the first-token task breaks the reply (C1)."""
    tracer = PostgresTracer(pg_pool)
    await contract_span_can_end_in_another_task(tracer)
    await tracer.flush()
    assert await pg_pool.fetchval("SELECT count(*) FROM spans WHERE name='responder.reply'") == 1
