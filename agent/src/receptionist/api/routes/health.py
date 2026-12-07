"""GET /api/health: whether the API is up, onboarding has saved the owner profile, and a
voice worker is beating (web design §4.5, §5.8)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import APIRouter, Request

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.schemas import HealthResponse, ReadyResponse, VoiceWorkerHealth

router = APIRouter()
VOICE_AGENT_NAME = "receptionist-one-model"
WORKER_ALIVE_WINDOW = timedelta(seconds=45)  # three missed 15 s heartbeats


@router.get("/health", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse:
    deps: ApiDeps = request.app.state.deps
    last_seen_at = await deps.read_model.worker_last_seen(VOICE_AGENT_NAME)
    is_alive = last_seen_at is not None and datetime.now(UTC) - last_seen_at <= WORKER_ALIVE_WINDOW
    voice_worker = VoiceWorkerHealth(last_seen_at=last_seen_at, is_alive=is_alive)
    try:
        await deps.owner.get_profile()
    except LookupError:  # expected before onboarding; reported, not hidden
        return HealthResponse(
            status="ok", owner_profile=False, setup_complete=False, voice_worker=voice_worker
        )
    setup_complete = await deps.owner.setup_completed_at() is not None
    return HealthResponse(
        status="ok", owner_profile=True, setup_complete=setup_complete, voice_worker=voice_worker
    )


@router.get("/ready", response_model=ReadyResponse)
async def ready(request: Request) -> ReadyResponse:
    """Release readiness: bounded, read-only connectivity and exact schema check."""
    deps: ApiDeps = request.app.state.deps
    if deps.readiness_check is None:
        raise ApiError(503, "not_ready", "database readiness check is not configured")
    try:
        async with asyncio.timeout(3):
            await deps.readiness_check()
    except Exception as error:
        structlog.get_logger().warning("api_not_ready", error_type=type(error).__name__)
        raise ApiError(503, "not_ready", "database connectivity or schema check failed") from None
    return ReadyResponse(status="ok")
