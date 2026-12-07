"""Owner notices: the console's list, mark seen, and responses through NoticeService."""

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request, Response

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.owner_views import notice_response
from receptionist.api.schemas import (
    ErrorResponse,
    NoticeListResponse,
    NoticeRespondRequest,
    NoticeResponse,
)

router = APIRouter()
SEEN_WINDOW = timedelta(hours=24)  # seen notices stay listed this long
NOTICE_LIST_LIMIT = 200
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
_NOT_FOUND_OR_INVALID: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


@router.get("/notices", response_model=NoticeListResponse)
async def list_notices(request: Request) -> NoticeListResponse:
    deps: ApiDeps = request.app.state.deps
    notices = await deps.read_model.recent_notices(
        datetime.now(UTC) - SEEN_WINDOW, NOTICE_LIST_LIMIT
    )
    return NoticeListResponse(notices=[notice_response(notice) for notice in notices])


@router.post("/notices/{notice_id}/seen", status_code=204, responses=_NOT_FOUND)
async def mark_seen(request: Request, notice_id: str) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        await deps.notices.mark_seen(notice_id)
    except KeyError as error:
        raise ApiError(404, "notice_not_found", f"no owner notice with id {notice_id}") from error
    return Response(status_code=204)


@router.post(
    "/notices/{notice_id}/respond", response_model=NoticeResponse, responses=_NOT_FOUND_OR_INVALID
)
async def respond(request: Request, notice_id: str, body: NoticeRespondRequest) -> NoticeResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        await deps.notice_service.respond(notice_id, body.choice)
    except KeyError as error:
        raise ApiError(404, "notice_not_found", f"no owner notice with id {notice_id}") from error
    except ValueError as error:
        raise ApiError(422, "unsupported_choice", str(error)) from error
    return notice_response(await deps.notices.get(notice_id))
