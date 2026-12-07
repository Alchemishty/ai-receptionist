"""The owner's phone: recent durable rings and atomic first-answer wins."""

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from pydantic import ValidationError

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.ring_view import RING_LABELS, ring_display
from receptionist.api.schemas import (
    ErrorResponse,
    RingAnswerRequest,
    RingAnswerResponse,
    RingCardFields,
    RingCardResponse,
    RingListResponse,
)
from receptionist.brain.ports.live import RingNotRinging

router = APIRouter()
# FastAPI's responses argument explicitly contains Any in the vendor annotation.
_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (404, 409, 422)
}


@router.get("/rings/active", response_model=RingListResponse)
async def active_rings(request: Request) -> RingListResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        rings = await deps.read_model.active_rings(datetime.now(UTC) - timedelta(minutes=10))
    except ValueError as error:
        raise ApiError(500, "corrupt_ring_record", str(error)) from error
    cards: list[RingCardResponse] = []
    for ring in rings:
        try:
            fields = RingCardFields.model_validate(dict(ring.card))
        except ValidationError as error:
            raise ApiError(
                500, "corrupt_ring_record", f"owner_rings.card for ring {ring.ring_id}: {error}"
            ) from error
        display = ring_display(ring)
        cards.append(
            RingCardResponse(
                **fields.model_dump(),
                ring_id=ring.ring_id,
                call_id=ring.call_id,
                attempt=ring.attempt,
                display=display,
                label=RING_LABELS[display],
                created_at=ring.created_at,
                answered_at=ring.answered_at,
            )
        )
    return RingListResponse(rings=cards)


@router.post("/rings/{ring_id}/answer", response_model=RingAnswerResponse, responses=_ERRORS)
async def answer_ring(
    request: Request, ring_id: str, body: RingAnswerRequest
) -> RingAnswerResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        status = await deps.rings.answer(ring_id, body.answer)
    except KeyError as error:
        raise ApiError(404, "ring_not_found", f"no ring with id {ring_id}") from error
    except RingNotRinging as error:
        raise ApiError(409, "ring_not_ringing", str(error)) from error
    return RingAnswerResponse(ring_id=ring_id, status=status)
