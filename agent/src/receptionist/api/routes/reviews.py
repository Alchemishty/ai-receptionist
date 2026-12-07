"""Review answers (web design §5.6, spec §7.8): open reviews and one-tap or custom answers
through `LearningService.apply_answer`."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.learning import LearningUnavailable
from receptionist.api.owner_views import review_response, rule_response
from receptionist.api.rate_limits import RateGroup, rate_group
from receptionist.api.schemas import (
    ErrorResponse,
    ReviewAnswerRequest,
    ReviewAnswerResponse,
    ReviewListResponse,
)
from receptionist.brain.ports.models import ModelFailure
from receptionist.brain.ports.storage import ReviewAnswer
from receptionist.core.ids import ContactId
from receptionist.core.learning_plan import PreconditionFailed, ReviewOpen
from receptionist.core.lifecycles import IllegalLifecycleTransition

router = APIRouter()
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_ANSWER_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (404, 409, 422, 503)
}
RULE_PARSER_FAILED = "Couldn't understand that rule, please rephrase"


@router.get("/reviews", response_model=ReviewListResponse)
async def list_reviews(request: Request) -> ReviewListResponse:
    deps: ApiDeps = request.app.state.deps
    if deps.review_sequences is not None:
        await deps.review_sequences.convert_open()
    open_reviews = await deps.reviews.list_open()  # oldest first
    callers = await deps.read_model.review_callers([r.call_id for r in open_reviews])
    return ReviewListResponse(
        reviews=[review_response(r, callers.get(r.call_id)) for r in reversed(open_reviews)]
    )


@router.post(
    "/reviews/{review_id}/answer",
    response_model=ReviewAnswerResponse,
    responses=_ANSWER_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.RULE_PARSING))],
)
async def answer_review(
    request: Request, review_id: str, body: ReviewAnswerRequest
) -> ReviewAnswerResponse:
    deps: ApiDeps = request.app.state.deps
    try:  # checked first, so a KeyError from the answer (a contact) can't read as this
        await deps.reviews.get(review_id)
    except KeyError as error:
        raise ApiError(404, "review_not_found", f"no review item with id {review_id}") from error
    if deps.review_sequences is not None:
        item = await deps.reviews.get(review_id)
        await deps.review_sequences.convert_call(item.call_id)
    answer = ReviewAnswer(
        body.choice,
        body.free_text,
        ContactId(body.contact_id) if body.contact_id else None,
    )
    try:
        result = await deps.learning.apply_answer(review_id, answer)
    except LearningUnavailable as error:
        raise ApiError(503, "learning_unavailable", str(error)) from error
    except ModelFailure as error:  # the rule parser timed out, refused or failed; nothing saved
        raise ApiError(
            503, "rule_parser_failed", f"{RULE_PARSER_FAILED} (the parser's result: {error.result})"
        ) from error
    except PreconditionFailed as error:  # a ValueError: caught before the 422 below
        if isinstance(error.precondition, ReviewOpen):  # answered or dismissed meanwhile
            raise ApiError(409, "review_not_open", error.detail) from error
        raise ApiError(409, "precondition_failed", error.detail) from error
    except IllegalLifecycleTransition as error:
        raise ApiError(409, "review_not_open", str(error)) from error
    except KeyError as error:  # a contact, rule or company the answer names doesn't exist
        raise ApiError(422, "invalid_answer", str(error.args[0])) from error
    except ValueError as error:
        raise ApiError(422, "invalid_answer", str(error)) from error
    return ReviewAnswerResponse(
        rules=[rule_response(rule) for rule in result.rules],
        replaced=list(result.replaced),
        already_applied=result.already_applied,
    )
