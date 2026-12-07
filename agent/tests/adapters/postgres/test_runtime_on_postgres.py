"""The call actor wired to real Postgres stores and tracer (what DATABASE_URL gives you)."""

import asyncpg
import pytest

from receptionist.adapters.fakes.call_runtime import FakeClock, FakeOwnerChannel, FakeSpeechOutput
from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.system_notices import RecordingSystemNotices
from receptionist.adapters.postgres.directory import PostgresDirectorySource
from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.adapters.postgres.tracer import PostgresTracer
from receptionist.brain.call.actor import ActorDeps, CallActor
from receptionist.brain.context_service import ContextService
from receptionist.brain.directory import Directory
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import EntryPoint
from receptionist.brain.responder import Responder
from receptionist.brain.screener import Screener
from receptionist.core.call.events import CallerSpeechEnded, CallerSpeechStarted, CallerTurnFinal
from receptionist.core.config import TimeoutConfig
from receptionist.core.models import PurposeCategory, Resolution
from receptionist.textmode.timers import ManualCallTimers
from tests.adapters.postgres.conftest import STORE_POLICY
from tests.brain.test_screener import screened
from tests.core.factories import CONFIG, OWNER

pytestmark = pytest.mark.db


async def test_delivery_call_on_postgres_resolves_and_is_traced(
    pg_pool: asyncpg.Pool, database_url: str
) -> None:
    """Fails if a call wired to the real Postgres stores and tracer doesn't complete normally
    (the rider's "ok" after the instructions ends it), or leaves the post-call job or the
    call's spans unwritten."""
    stores = postgres_stores(pg_pool, STORE_POLICY)
    await stores.owner.save_profile(OWNER)
    tracer = PostgresTracer(pg_pool)
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(purpose=PurposeCategory.DELIVERY)]},
        text=[
            ["Sure, one second."],
            ["Please leave it with security at Gate 2."],
            ["Thank you, goodbye."],
        ],
    )
    timeouts = TimeoutConfig()
    directory = Directory(
        PostgresDirectorySource(pg_pool, PostgresTarget(database_url)),
        FakeClock(),
        timeouts,
        RecordingSystemNotices(),
    )
    await directory.start()
    deps = ActorDeps(
        context=ContextService(directory, stores.memory, timeouts, tracer),
        responder=Responder(model, tracer),
        screener=Screener(model, directory, CONFIG, timeouts, tracer),
        calls=stores.calls,
        jobs=stores.jobs,
        speech=FakeSpeechOutput(),
        timers=ManualCallTimers(),
        owner_channel=FakeOwnerChannel(),
        tracer=tracer,
        clock=FakeClock(),
        entry_point=EntryPoint.TEXT,
    )
    actor = CallActor(deps, CONFIG, timeouts, strict=True)
    try:
        opened = await actor.open("+919990000999")
        await actor.run_until_idle()
        actor.submit(CallerSpeechStarted())
        actor.submit(CallerSpeechEnded())
        actor.submit(CallerTurnFinal(1, "Swiggy delivery, where do I leave it?", "en"))
        await actor.run_until_idle()
        actor.submit(CallerSpeechStarted())
        actor.submit(CallerSpeechEnded())
        actor.submit(CallerTurnFinal(2, "ok", "en"))
        await actor.run_until_idle()
    finally:
        await directory.close()
    await tracer.flush()
    assert actor.result is not None and actor.result.resolution is Resolution.DELIVERY_RESOLVED
    bundle = await stores.calls.load_for_post_call(opened.call_id)
    assert bundle.call.resolution is Resolution.DELIVERY_RESOLVED
    assert await stores.jobs.claim_next() is not None
    names = {
        r["name"]
        for r in await pg_pool.fetch("SELECT name FROM spans WHERE call_id = $1", opened.call_id)
    }
    assert {"responder.reply", "screener.extract", "call"} <= names
