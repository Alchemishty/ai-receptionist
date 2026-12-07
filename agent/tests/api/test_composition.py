"""The API composition root: settings and the Postgres build."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime

import asyncpg
import httpx
import pytest

from receptionist.adapters.cartesia_speech import CartesiaSpeechPreview, UnavailableSpeechPreview
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.api.composition import (
    DEFAULT_DATASET_PATH,
    ApiSettings,
    LiveKitSettings,
    build_api,
)
from receptionist.core.call_admission import CallTransport
from receptionist.database.composition import AppEnvironment, DatabaseSettings, SchemaPolicy
from tests.api.conftest import client_for


def test_api_settings_require_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the API starts on in-memory stores instead of refusing without DATABASE_URL."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="DATABASE_URL: required for the API"):
        ApiSettings.from_environment()


def test_api_settings_refuse_blank_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a blank DATABASE_URL is passed on to the pool instead of refused by name."""
    monkeypatch.setenv("DATABASE_URL", "   ")
    with pytest.raises(ValueError, match="DATABASE_URL: required for the API"):
        ApiSettings.from_environment()


def test_api_typed_calls_get_the_configured_call_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the API's typed calls ignore MAX_CALL_SECONDS (a public tab left open would
    hold a call and its capacity forever)."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://user@host/db")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("MAX_CALL_SECONDS", "600")
    assert ApiSettings.from_environment().timeouts.max_call_seconds == 600.0
    monkeypatch.delenv("MAX_CALL_SECONDS")
    assert ApiSettings.from_environment().timeouts.max_call_seconds is None


def test_api_settings_read_web_origin_with_local_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if CORS is opened to a different origin than WEB_ORIGIN or the local web app."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://user@host/db")
    monkeypatch.delenv("WEB_ORIGIN", raising=False)
    monkeypatch.delenv("CARTESIA_API_KEY", raising=False)
    monkeypatch.delenv("EVAL_DATASET_PATH", raising=False)
    assert ApiSettings.from_environment() == ApiSettings(
        DatabaseSettings.local("postgresql://user@host/db"),
        "http://localhost:3000",
        dataset_path=DEFAULT_DATASET_PATH,
    )
    monkeypatch.setenv("WEB_ORIGIN", "https://screener.example")
    assert ApiSettings.from_environment().web_origin == "https://screener.example"


async def test_api_settings_choose_the_speech_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a missing CARTESIA_API_KEY isn't the preview that answers 503 naming it, or a
    set key isn't used for the Cartesia preview."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://user@host/db")
    monkeypatch.delenv("CARTESIA_API_KEY", raising=False)
    async with httpx.AsyncClient() as http:
        assert isinstance(ApiSettings.from_environment().speech(http), UnavailableSpeechPreview)
        monkeypatch.setenv("CARTESIA_API_KEY", " key-1 ")
        settings = ApiSettings.from_environment()
        assert settings.cartesia_api_key == "key-1"
        assert isinstance(settings.speech(http), CartesiaSpeechPreview)


def _settings(database_url: str, schema: str) -> ApiSettings:
    """Local API settings (migrate on startup) on an isolated schema."""
    target = PostgresTarget(database_url, schema=schema)
    database = DatabaseSettings(AppEnvironment.LOCAL, target, target, SchemaPolicy.MIGRATE)
    return ApiSettings(database, "http://localhost:3000")


@pytest.fixture
async def fresh_schema(database_url: str) -> AsyncIterator[str]:
    schema = f"test_api_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
        await admin.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        yield schema
    finally:
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


@pytest.mark.db
async def test_build_api_serves_postgres_health_and_closer_closes_pool(
    database_url: str, fresh_schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if build_api skips migrations, isn't wired to the Postgres owner store, read model
    and label store, or its closer leaves the pool open."""
    pools: list[asyncpg.Pool] = []

    async def recorded_pool(target: PostgresTarget) -> asyncpg.Pool:
        pool = await create_pool(target)
        pools.append(pool)
        return pool

    monkeypatch.setattr("receptionist.database.composition.create_pool", recorded_pool)
    app, close = await build_api(_settings(database_url, fresh_schema))
    try:
        async with client_for(app) as http:
            response = await http.get("/api/health")
            traces = await http.get("/api/traces")
            missing = await http.get("/api/traces/call-missing")
            label = await http.post(
                "/api/traces/call-missing/labels",
                json={"verdict": "pass", "note": "", "labeller": "asha"},
            )
        assert response.json() == {
            "status": "ok",
            "owner_profile": False,
            "setup_complete": False,
            "voice_worker": {"last_seen_at": None, "is_alive": False},
        }
        assert traces.json() == {"rows": [], "next_before": None}
        assert (missing.status_code, label.status_code) == (404, 404)
    finally:
        await close()
    assert [pool.is_closing() for pool in pools] == [True]


@pytest.mark.db
async def test_api_lifespan_owns_and_stops_the_change_listener(
    database_url: str, fresh_schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if the API serves without LISTEN or leaves its dedicated connection open on exit."""
    from receptionist.adapters.postgres.change_feed import LISTENER_APPLICATION_NAME

    app, close = await build_api(_settings(database_url, fresh_schema))
    admin = await asyncpg.connect(database_url)
    try:
        async with app.router.lifespan_context(app):
            pid = await admin.fetchval(
                "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
                " AND application_name = $1",
                LISTENER_APPLICATION_NAME,
            )
            assert pid is not None
        async with asyncio.timeout(2):
            while await admin.fetchval("SELECT count(*) FROM pg_stat_activity WHERE pid = $1", pid):
                await asyncio.sleep(0.01)
    finally:
        await close()
        await admin.close()


@pytest.mark.db
async def test_api_lifespan_owns_and_stops_the_owner_answer_listener(
    database_url: str, fresh_schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if typed calls' owner answers have no listener while serving (an Accept would never
    reach the call), or the listener connection outlives the API."""
    from receptionist.adapters.postgres.owner_rings import LISTENER_APPLICATION_NAME

    app, close = await build_api(_settings(database_url, fresh_schema))
    admin = await asyncpg.connect(database_url)

    async def listener_pids() -> set[int]:
        rows = await admin.fetch(
            "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
            " AND application_name = $1",
            LISTENER_APPLICATION_NAME,
        )
        return {row["pid"] for row in rows}

    try:
        before = await listener_pids()
        async with app.router.lifespan_context(app):
            started = await listener_pids() - before
            assert len(started) == 1
        async with asyncio.timeout(2):
            while started & await listener_pids():
                await asyncio.sleep(0.01)
    finally:
        await close()
        await admin.close()


def test_api_settings_read_livekit_and_name_the_first_missing_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if the API refuses to start without LiveKit (traces must still work), or the voice
    route can't name which LiveKit variable is missing."""
    from receptionist.adapters.livekit_rooms.rooms import LiveKitCallRooms, UnavailableCallRooms

    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example/receptionist")
    monkeypatch.setenv("LIVEKIT_URL", "wss://lk.example")
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.delenv("LIVEKIT_API_SECRET", raising=False)
    partial = ApiSettings.from_environment()
    assert (partial.livekit, partial.livekit_missing_variable) == (None, "LIVEKIT_API_SECRET")
    assert isinstance(partial.rooms(), UnavailableCallRooms)
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")
    complete = ApiSettings.from_environment()
    assert isinstance(complete.rooms(), LiveKitCallRooms)


async def test_shutdown_runs_every_step_even_after_a_failure() -> None:
    """Fails if one failing shutdown step (say, typed calls) leaves the owner-answer listener
    and change feed running against a pool about to close, or hides the failure."""
    from structlog.testing import capture_logs

    from receptionist.api.composition import run_every_step

    ran: list[str] = []

    async def broken() -> None:
        ran.append("typed calls")
        raise RuntimeError("hang-up failed")

    async def step(name: str) -> None:
        ran.append(name)

    with capture_logs() as logs, pytest.raises(RuntimeError, match="hang-up failed"):
        await run_every_step(
            [
                ("typed calls", broken),
                ("owner answers", lambda: step("owner answers")),
                ("change feed", lambda: step("change feed")),
            ]
        )
    assert ran == ["typed calls", "owner answers", "change feed"]
    failures = [log for log in logs if log["event"] == "api_shutdown_step_failed"]
    assert [(f["step"], f["error_type"]) for f in failures] == [("typed calls", "RuntimeError")]


@pytest.mark.db
async def test_build_api_with_guardrails_provisions_and_enforces_capacity(
    database_url: str, fresh_schema: str
) -> None:
    """Fails if the public API serves starts without the shared capacity gate (a third call
    would be admitted), or its room tickets outlive the voice ticket deadline."""
    from receptionist.core.call_admission import AdmissionConfig
    from receptionist.deployment.composition import DeploymentSettings

    settings = replace(
        _settings(database_url, fresh_schema),
        deployment=DeploymentSettings(AppEnvironment.LOCAL, AdmissionConfig(1, 45, 30)),
    )
    app, close = await build_api(settings)
    try:
        deps = app.state.deps
        assert deps.admission is not None
        await deps.admission.reserve(CallTransport.TEXT_WEB)
        async with client_for(app) as http:
            refused = await http.post("/api/simulator/voice-calls", json={"caller_number": "98200"})
        assert refused.status_code == 429
        rooms = replace(settings, livekit=LiveKitSettings("wss://lk", "k", "s" * 32)).rooms()
        ticket = await rooms.start("98200", permit_id=None)
        lifetime = (ticket.expires_at - datetime.now(UTC)).total_seconds()
        assert 40 <= lifetime <= 45
    finally:
        await close()


@pytest.mark.db
async def test_api_with_guardrails_limits_paid_starts(database_url: str, fresh_schema: str) -> None:
    """Fails if the public API serves without the request limits the deployment configured
    (a script could start paid calls without bound)."""
    from receptionist.core.call_admission import AdmissionConfig
    from receptionist.deployment.composition import DEFAULT_RATE_LIMITS, DeploymentSettings

    rate_limits = {**DEFAULT_RATE_LIMITS, "speech_previews": "1/hour"}
    settings = replace(
        _settings(database_url, fresh_schema),
        deployment=DeploymentSettings(
            AppEnvironment.LOCAL, AdmissionConfig(2, 60, 30), rate_limits
        ),
    )
    app, close = await build_api(settings)
    try:
        async with client_for(app) as http:
            await http.post("/api/speech/preview", json={"text": "Asha"})
            refused = await http.post("/api/speech/preview", json={"text": "Asha"})
        assert refused.status_code == 429
        assert (
            app.state.deps.voice_agent_wait_seconds == settings.deployment.voice_agent_wait_seconds
        )
    finally:
        await close()


test_api_with_guardrails_limits_paid_starts = pytest.mark.db(
    test_api_with_guardrails_limits_paid_starts
)


def test_promote_dataset_path_defaults_locally_but_not_in_public() -> None:
    """Fails if Promote has no golden file locally, or writes one inside the public demo's
    container where it would be lost."""
    from pathlib import Path

    from receptionist.api.composition import eval_dataset_path

    assert eval_dataset_path({}, AppEnvironment.LOCAL) == DEFAULT_DATASET_PATH
    assert eval_dataset_path({}, AppEnvironment.PUBLIC_DEMO) is None
    configured = {"EVAL_DATASET_PATH": "/data/golden.json"}
    assert eval_dataset_path(configured, AppEnvironment.PUBLIC_DEMO) == Path("/data/golden.json")
