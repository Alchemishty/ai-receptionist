"""The trace reader's routes: list calls, open one call's trace, and label it pass/fail."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from receptionist.api.cursor import format_cursor, parse_cursor
from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.schemas import (
    ErrorResponse,
    LabelCreatedResponse,
    LabelRequest,
    PromoteRequest,
    PromoteResponse,
    TraceDetailResponse,
    TraceListResponse,
)
from receptionist.api.trace_view import build_list_item, build_trace_detail
from receptionist.brain.ports.read_model import (
    MAX_LIST_LIMIT,
    CallListFilter,
    CallTrace,
    LabelFilter,
)
from receptionist.brain.ports.storage import EntryPoint, LabelStep, Speaker, Verdict
from receptionist.core.ids import CallId
from receptionist.core.models import Resolution
from receptionist.evals.dataset import DatasetItem, ExpectedOutcome, append_item
from receptionist.evals.runner import DEMO_OWNER_TAG
from receptionist.evals.simulated_caller import CallerPersona

router = APIRouter()

# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_INVALID: dict[int | str, dict[str, Any]] = {422: {"model": ErrorResponse}}
_NOT_FOUND_OR_INVALID: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


@router.get("/traces", response_model=TraceListResponse, responses=_INVALID)
async def list_traces(
    request: Request,
    resolution: Resolution | None = None,
    category: str | None = None,
    label: LabelFilter | None = None,
    entry_point: EntryPoint | None = None,
    config_version: str | None = None,
    started_from: datetime | None = None,
    started_to: datetime | None = None,
    before: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 50,
) -> TraceListResponse:
    deps: ApiDeps = request.app.state.deps
    try:  # built before the read model is called, so its ValueErrors can't be confused
        filters = CallListFilter(
            resolution=resolution,
            category=category,
            label=label,
            config_version=config_version,
            entry_point=entry_point,
            started_from=started_from,
            started_to=started_to,
            before=parse_cursor(before) if before is not None else None,
            limit=limit,
        )
    except ValueError as error:
        raise ApiError(422, "invalid_request", str(error)) from error
    page = await deps.read_model.list_calls(filters)
    return TraceListResponse(
        rows=[build_list_item(row) for row in page.rows],
        next_before=format_cursor(*page.next_before) if page.next_before else None,
    )


@router.get(
    "/traces/{call_id}", response_model=TraceDetailResponse, responses=_NOT_FOUND_OR_INVALID
)
async def get_trace(request: Request, call_id: str) -> TraceDetailResponse:
    deps: ApiDeps = request.app.state.deps
    return build_trace_detail(await _load_trace(deps, CallId(call_id)))


@router.post(
    "/traces/{call_id}/labels",
    status_code=201,
    response_model=LabelCreatedResponse,
    responses=_NOT_FOUND_OR_INVALID,
)
async def post_label(request: Request, call_id: str, body: LabelRequest) -> LabelCreatedResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        step = (
            LabelStep(body.step_kind, body.step_ref)
            if body.step_kind is not None and body.step_ref is not None
            else None
        )
        label_id = await deps.labels.label(
            CallId(call_id), body.verdict, body.note, body.labeller, step
        )
    except KeyError as error:
        raise _call_not_found(call_id) from error
    return LabelCreatedResponse(label_id=label_id)


async def _load_trace(deps: ApiDeps, call_id: CallId) -> CallTrace:
    try:
        return await deps.read_model.call_trace(call_id)
    except KeyError as error:
        raise _call_not_found(call_id) from error
    except ValueError as error:  # a stored JSON column that isn't what the reader expects
        raise ApiError(500, "corrupt_call_record", str(error)) from error


@router.post(
    "/traces/{call_id}/promote",
    status_code=200,
    response_model=PromoteResponse,
    responses=_NOT_FOUND_OR_INVALID,
)
async def promote_to_dataset(
    request: Request, call_id: str, body: PromoteRequest
) -> PromoteResponse:
    deps: ApiDeps = request.app.state.deps
    if deps.dataset_path is None:
        raise ApiError(501, "not_configured", "dataset_path is not configured")
    trace = await _load_trace(deps, CallId(call_id))
    verdicts = [label.verdict for label in trace.labels if label.step is None]
    if not verdicts or verdicts[-1] is not Verdict.PASS:
        raise ApiError(
            409, "not_passed", f"call {call_id} isn't labelled Pass; only passed calls are promoted"
        )
    item = _trace_to_dataset_item(trace, tuple(body.tags))
    append_item(deps.dataset_path, item)
    return PromoteResponse(case_id=item.case_id)


def _trace_to_dataset_item(trace: CallTrace, tags: tuple[str, ...]) -> DatasetItem:
    caller_turns = [t for t in trace.turns if t.speaker == Speaker.CALLER]
    caller_lang = caller_turns[0].language if caller_turns else "English"
    caller_text = caller_turns[0].text if caller_turns else ""
    contact_name = trace.call.contact_name or "Unknown Caller"
    expected = ExpectedOutcome(
        resolution=trace.call.resolution,  # ended_by is left out: who hangs up first varies
        saved_message=trace.saved_message is not None,
        owner_rung=any("ring_owner" in d.actions for d in trace.decisions),
    )
    return DatasetItem(
        case_id=f"prod-{trace.call.call_id}",
        tags=tuple(dict.fromkeys(("promoted", "regression", DEMO_OWNER_TAG, *tags))),
        persona=CallerPersona(
            name=contact_name,
            language=caller_lang,
            purpose=caller_text[:200] if caller_text else "Unknown",
            goal=caller_text[:200] if caller_text else "Unknown",
            behaviour="Normal",
        ),
        caller_number=trace.call.raw_number,
        expected=expected,
    )


def _call_not_found(call_id: str) -> ApiError:
    return ApiError(404, "call_not_found", f"no call with id {call_id}")
