"""The name preview (web design §5.7, §5.8): the call voice saying a name, streamed once as
WAV with `Cache-Control: no-store`; never written to disk or the database (spec §2)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.rate_limits import RateGroup, rate_group
from receptionist.api.schemas import ErrorResponse, SpeechPreviewRequest
from receptionist.brain.ports.speech_preview import SpeechPreviewFailed, SpeechPreviewUnavailable

router = APIRouter()
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_PREVIEW_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"content": {"audio/wav": {}}, "description": "WAV audio; not cacheable"},
    422: {"model": ErrorResponse},
    502: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


@router.post(
    "/speech/preview",
    response_class=Response,
    responses=_PREVIEW_RESPONSES,
    dependencies=[Depends(rate_group(RateGroup.SPEECH_PREVIEWS))],
)
async def preview_speech(request: Request, body: SpeechPreviewRequest) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        audio = await deps.speech.render(body.text)
    except SpeechPreviewUnavailable as error:
        raise ApiError(503, "speech_unavailable", str(error)) from error
    except SpeechPreviewFailed as error:
        raise ApiError(502, "speech_failed", str(error)) from error
    return Response(content=audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})
