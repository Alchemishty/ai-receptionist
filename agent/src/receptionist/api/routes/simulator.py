"""The call simulator: typed calls run in this process, the contact picker, and a call's
stored transcript (web design §5.4, §5.4a)."""

import contextlib
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.rate_limits import RateGroup, rate_group
from receptionist.api.routes.owner import PROFILE_MISSING_DETAIL
from receptionist.api.schemas import (
    ErrorResponse,
    PickerContactResponse,
    PickerContactsResponse,
    TextCallRequest,
    TextCallResponse,
    TextLineRequest,
    TranscriptDecision,
    TranscriptResponse,
    TranscriptTurn,
    VoiceCallResponse,
    VoiceTicketCancelResponse,
)
from receptionist.brain.ports.call_admission import AdmissionUnavailable, CallCapacityExceeded
from receptionist.brain.ports.live import CallRoomsUnavailable
from receptionist.core.call_admission import CallTransport, PermitId
from receptionist.core.ids import CallId

router = APIRouter()
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_START_ERRORS: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    429: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}
_LIVE_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
_VOICE_ERRORS: dict[int | str, dict[str, Any]] = {
    422: {"model": ErrorResponse},
    429: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


def _capacity_error(error: CallCapacityExceeded | AdmissionUnavailable) -> ApiError:
    """429 with Retry-After when every slot is held; 503 when the capacity store is down."""
    if isinstance(error, CallCapacityExceeded):
        return ApiError(
            429,
            "call_capacity_exceeded",
            str(error),
            {"Retry-After": str(error.retry_after_seconds)},
        )
    return ApiError(503, "admission_unavailable", str(error))


@router.post(
    "/simulator/text-calls",
    status_code=201,
    response_model=TextCallResponse,
    responses=_START_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.CALL_STARTS))],
)
async def start_text_call(request: Request, body: TextCallRequest) -> TextCallResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        started = await deps.text_calls.start(body.caller_number)
    except LookupError as error:
        raise ApiError(409, "owner_profile_missing", PROFILE_MISSING_DETAIL) from error
    except (CallCapacityExceeded, AdmissionUnavailable) as error:
        raise _capacity_error(error) from error
    return TextCallResponse(call_id=started.call_id, answered=started.answered)


@router.post(
    "/simulator/voice-calls",
    status_code=201,
    response_model=VoiceCallResponse,
    responses=_VOICE_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.CALL_STARTS))],
)
async def start_voice_call(request: Request, body: TextCallRequest) -> VoiceCallResponse:
    """A LiveKit room for one browser voice call; the worker's agent joins by dispatch. With
    guardrails on, a pending capacity slot is reserved first (the room counts before any job
    exists) and its permit rides in the server-set dispatch metadata."""
    deps: ApiDeps = request.app.state.deps
    permit_id: PermitId | None = None
    if deps.admission is not None:
        try:
            permit_id = (await deps.admission.reserve(CallTransport.VOICE_ROOM)).permit_id
        except (CallCapacityExceeded, AdmissionUnavailable) as error:
            raise _capacity_error(error) from error
    try:
        ticket = await deps.rooms.start(body.caller_number, permit_id)
    except BaseException as error:
        if deps.admission is not None and permit_id is not None:
            # On an outage the reservation lapses unclaimed at its deadline.
            with contextlib.suppress(AdmissionUnavailable):
                await deps.admission.cancel_pending(permit_id)
        if isinstance(error, CallRoomsUnavailable):
            raise ApiError(503, "voice_unavailable", str(error)) from error
        raise
    return VoiceCallResponse(
        room_name=ticket.room_name,
        participant_token=ticket.participant_token,
        livekit_url=ticket.livekit_url,
        permit_id=permit_id,
        agent_wait_seconds=deps.voice_agent_wait_seconds,
    )


@router.post(
    "/simulator/voice-calls/{permit_id}/cancel",
    response_model=VoiceTicketCancelResponse,
    responses={503: {"model": ErrorResponse}},
)
async def cancel_voice_ticket(request: Request, permit_id: str) -> VoiceTicketCancelResponse:
    """Free the pending slot of a ticket the browser gave up on (setup cancelled or timed
    out). It never frees a call a voice job has claimed. The unguessable permit is the
    capability; with guardrails off there is nothing to cancel."""
    deps: ApiDeps = request.app.state.deps
    if deps.admission is None:
        return VoiceTicketCancelResponse(cancelled=False)
    try:
        cancelled = await deps.admission.cancel_pending(PermitId(permit_id))
    except AdmissionUnavailable as error:
        raise ApiError(503, "admission_unavailable", str(error)) from error
    return VoiceTicketCancelResponse(cancelled=cancelled)


@router.post(
    "/simulator/text-calls/{call_id}/lines",
    status_code=202,
    responses=_LIVE_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.TYPED_TURNS))],
)
async def send_line(request: Request, call_id: str, body: TextLineRequest) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        deps.text_calls.submit_line(CallId(call_id), body.text)
    except ValueError as error:
        raise ApiError(422, "invalid_line", str(error)) from error
    except KeyError as error:
        raise ApiError(404, "call_not_live", f"call {call_id} is not live") from error
    return Response(status_code=202)


@router.post("/simulator/text-calls/{call_id}/hangup", status_code=202, responses=_NOT_FOUND)
async def hang_up(request: Request, call_id: str) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        deps.text_calls.hang_up(CallId(call_id))
    except KeyError as error:
        raise ApiError(404, "call_not_live", f"call {call_id} is not live") from error
    return Response(status_code=202)


@router.get("/simulator/contacts", response_model=PickerContactsResponse)
async def picker_contacts(request: Request) -> PickerContactsResponse:
    deps: ApiDeps = request.app.state.deps
    contacts = await deps.read_model.contacts_for_picker()
    return PickerContactsResponse(
        contacts=[
            PickerContactResponse(
                contact_id=contact.contact_id,
                display_name=contact.display_name,
                numbers_e164=list(contact.numbers_e164),
            )
            for contact in contacts
        ]
    )


@router.get("/calls/{call_id}/transcript", response_model=TranscriptResponse, responses=_NOT_FOUND)
async def call_transcript(request: Request, call_id: str) -> TranscriptResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        transcript = await deps.read_model.call_transcript(CallId(call_id))
    except KeyError as error:
        raise ApiError(404, "call_not_found", f"no call with id {call_id}") from error
    return TranscriptResponse(
        call_id=transcript.call_id,
        turns=[
            TranscriptTurn(
                turn_seq=turn.turn_seq,
                turn_index=turn.turn_index,
                speaker=turn.speaker,
                text=turn.text,
                language=turn.language,
                was_interrupted=turn.was_interrupted,
            )
            for turn in transcript.turns
        ],
        decisions=[
            TranscriptDecision(
                turn_index=d.turn_index,
                goal=d.goal,
                relationship=d.relationship,
                need=d.need,
                importance=d.importance,
                mode=d.mode,
                verification=d.verification,
                purpose=d.purpose,
                actions=list(d.actions),
            )
            for d in transcript.decisions
        ],
        resolution=transcript.resolution,
        ended_by=transcript.ended_by,
        ended_at=transcript.ended_at,
    )
