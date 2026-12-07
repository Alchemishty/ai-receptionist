"""The owner's mode: read the effective mode, and set it as the owner (no expiry)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.schemas import ErrorResponse, OwnerModeRequest, OwnerModeResponse
from receptionist.brain.ports.storage import OwnerStore
from receptionist.core.models import OwnerProfile
from receptionist.core.triage.mode import effective_mode
from receptionist.core.triage.types import ModeSource

router = APIRouter()
PROFILE_MISSING_DETAIL = "no owner profile saved; complete onboarding or load the demo owner"
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_MISSING: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
_MISSING_OR_INVALID: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


async def _profile(owner: OwnerStore) -> OwnerProfile:
    try:
        return await owner.get_profile()
    except LookupError as error:
        raise ApiError(409, "owner_profile_missing", PROFILE_MISSING_DETAIL) from error


def _to_response(profile: OwnerProfile) -> OwnerModeResponse:
    return OwnerModeResponse(
        mode=effective_mode(profile, datetime.now(UTC)),
        mode_source=profile.mode_source,
        mode_expires_at=profile.mode_expires_at,
    )


@router.get("/owner/mode", response_model=OwnerModeResponse, responses=_MISSING)
async def get_mode(request: Request) -> OwnerModeResponse:
    deps: ApiDeps = request.app.state.deps
    return _to_response(await _profile(deps.owner))


@router.put("/owner/mode", response_model=OwnerModeResponse, responses=_MISSING_OR_INVALID)
async def put_mode(request: Request, body: OwnerModeRequest) -> OwnerModeResponse:
    deps: ApiDeps = request.app.state.deps
    await _profile(deps.owner)  # 409 before writing when onboarding hasn't happened
    await deps.owner.set_mode(body.mode, ModeSource.OWNER, None, None)
    return _to_response(await _profile(deps.owner))
