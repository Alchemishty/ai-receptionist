"""The owner's call log (web design §5.6): list, detail and the false-emergency rate."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from receptionist.api.cursor import format_cursor, parse_cursor
from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.owner_views import owner_detail_response, owner_row_response
from receptionist.api.schemas import (
    CallStatsResponse,
    ErrorResponse,
    FalseEmergencyRate,
    OwnerCallDetailResponse,
    OwnerCallListResponse,
)
from receptionist.brain.ports.call_log import OwnerCallFilter, OwnerCallView
from receptionist.brain.ports.read_model import MAX_LIST_LIMIT
from receptionist.core.ids import CallId
from receptionist.core.models import Resolution

router = APIRouter()
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_INVALID: dict[int | str, dict[str, Any]] = {422: {"model": ErrorResponse}}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


@router.get("/calls", response_model=OwnerCallListResponse, responses=_INVALID)
async def list_calls(
    request: Request,
    view: OwnerCallView = OwnerCallView.ANSWERED,
    resolution: Resolution | None = None,
    needs_review: bool = False,
    before: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 50,
) -> OwnerCallListResponse:
    deps: ApiDeps = request.app.state.deps
    try:  # built before the reader is called, so its ValueErrors can't be confused
        filters = OwnerCallFilter(
            view=view,
            resolution=resolution,
            needs_review=needs_review,
            before=parse_cursor(before) if before is not None else None,
            limit=limit,
        )
    except ValueError as error:
        raise ApiError(422, "invalid_request", str(error)) from error
    page = await deps.call_log.owner_calls(filters)
    return OwnerCallListResponse(
        rows=[owner_row_response(row) for row in page.rows],
        next_before=format_cursor(*page.next_before) if page.next_before else None,
    )


@router.get("/calls/stats", response_model=CallStatsResponse)
async def call_stats(request: Request) -> CallStatsResponse:
    deps: ApiDeps = request.app.state.deps
    not_emergency, answered = await deps.reviews.false_emergency_rate()
    return CallStatsResponse(
        false_emergency=FalseEmergencyRate(not_emergency=not_emergency, answered=answered)
    )


@router.get("/calls/{call_id}", response_model=OwnerCallDetailResponse, responses=_NOT_FOUND)
async def get_call(request: Request, call_id: str) -> OwnerCallDetailResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        if deps.review_sequences is not None:
            await deps.review_sequences.convert_call(CallId(call_id))
        detail = await deps.call_log.owner_call(CallId(call_id))
    except KeyError as error:
        raise ApiError(404, "call_not_found", f"no call with id {call_id}") from error
    return owner_detail_response(detail)
