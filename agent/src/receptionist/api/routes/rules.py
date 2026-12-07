"""Rules (web design §5.7): list, plain-text rules, edits as proposed replacements, confirm,
delete, and the owner's lifecycle actions. Every action is the owner's (`Actor.OWNER`): a
rule becomes active only through an explicit click (A7)."""

from __future__ import annotations

from collections.abc import Awaitable
from enum import StrEnum
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.learning import LearningUnavailable
from receptionist.api.owner_views import rule_response, rule_view_response
from receptionist.api.rate_limits import RateGroup, rate_group
from receptionist.api.routes.reviews import RULE_PARSER_FAILED
from receptionist.api.schemas import (
    ErrorResponse,
    ReplacementConfirmedResponse,
    RuleInstructionRequest,
    RuleListResponse,
    RuleResponse,
)
from receptionist.brain.ports.models import ModelFailure
from receptionist.core.ids import RuleId
from receptionist.core.lifecycles import Actor, IllegalLifecycleTransition, RuleLifecycleAction
from receptionist.core.models import Rule

router = APIRouter()
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_PARSE_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (404, 422, 503)
}
_EDIT_ERRORS: dict[int | str, dict[str, Any]] = {**_PARSE_ERRORS, 409: {"model": ErrorResponse}}
_LIFECYCLE_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (404, 409, 422)
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


class OwnerRuleAction(StrEnum):
    """The lifecycle actions the owner pages offer. "Discard" is `disable` of a proposed rule."""

    ACTIVATE = "activate"
    DISABLE = "disable"
    REENABLE = "reenable"


@router.get("/rules", response_model=RuleListResponse)
async def list_rules(request: Request) -> RuleListResponse:
    deps: ApiDeps = request.app.state.deps
    return RuleListResponse(rules=[rule_view_response(rule) for rule in await deps.memory.rules()])


@router.post(
    "/rules",
    status_code=201,
    response_model=RuleResponse,
    responses=_PARSE_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.RULE_PARSING))],
)
async def propose_rule(request: Request, body: RuleInstructionRequest) -> RuleResponse:
    deps: ApiDeps = request.app.state.deps
    rule = await _parsed(deps.learning.propose_from_text(body.instruction))
    return rule_response(rule)


# The routes under /rules/{rule_id}/ with fixed names come before the lifecycle route, whose
# `{action}` would otherwise match "edit" and refuse it as an unknown action (422).
@router.post(
    "/rules/{rule_id}/edit",
    status_code=201,
    response_model=RuleResponse,
    responses=_EDIT_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.RULE_PARSING))],
)
async def edit_rule(request: Request, rule_id: str, body: RuleInstructionRequest) -> RuleResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        replacement = await _parsed(
            deps.learning.propose_replacement(RuleId(rule_id), body.instruction)
        )
    except KeyError as error:
        raise _rule_not_found(rule_id) from error
    except IllegalLifecycleTransition as error:
        raise ApiError(409, "rule_transition_invalid", str(error)) from error
    return rule_response(replacement, replaces=RuleId(rule_id))


@router.post(
    "/rules/{rule_id}/confirm-replacement",
    response_model=ReplacementConfirmedResponse,
    responses=_LIFECYCLE_ERRORS,
)
async def confirm_replacement(request: Request, rule_id: str) -> ReplacementConfirmedResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        new, old = await deps.rules.confirm_replacement(RuleId(rule_id))
    except KeyError as error:
        raise ApiError(404, "replacement_not_found", str(error.args[0])) from error
    except IllegalLifecycleTransition as error:
        raise ApiError(409, "rule_transition_invalid", str(error)) from error
    return ReplacementConfirmedResponse(
        rule=rule_response(new), replaced=rule_response(old, replaced_by=new.rule_id)
    )


@router.delete("/rules/{rule_id}", status_code=204, responses=_NOT_FOUND)
async def delete_rule(request: Request, rule_id: str) -> Response:
    """Hard delete, recorded in a `rules.delete` span with the rule's snapshot (the trace of
    what it was; past calls keep its id as text in `decisions.rules_fired`)."""
    deps: ApiDeps = request.app.state.deps
    async with deps.tracer.span("rules.delete", rule_id=rule_id) as span:
        try:
            deleted = await deps.rules.delete(RuleId(rule_id))
        except KeyError as error:
            span.error(str(error.args[0]))
            raise _rule_not_found(rule_id) from error
        span.set(
            scope=deleted.scope.value,
            target=deleted.target,
            action=deleted.action.value,
            instruction=deleted.instruction,
            status=deleted.status.value,
            origin_call_id=deleted.origin_call_id,
        )
    return Response(status_code=204)


@router.post("/rules/{rule_id}/{action}", response_model=RuleResponse, responses=_LIFECYCLE_ERRORS)
async def change_rule_status(
    request: Request, rule_id: str, action: OwnerRuleAction
) -> RuleResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        rule = await deps.rules.change_status(
            RuleId(rule_id), RuleLifecycleAction(action.value), Actor.OWNER
        )
    except KeyError as error:
        raise _rule_not_found(rule_id) from error
    except IllegalLifecycleTransition as error:
        raise ApiError(409, "rule_transition_invalid", str(error)) from error
    return rule_response(rule)


async def _parsed(parsing: Awaitable[Rule]) -> Rule:
    """A rule from the owner's words. A KeyError (an unknown rule to edit) passes through."""
    try:
        return await parsing
    except LearningUnavailable as error:
        raise ApiError(503, "learning_unavailable", str(error)) from error
    except ModelFailure as error:  # the rule parser timed out, refused or failed; nothing saved
        raise ApiError(
            503, "rule_parser_failed", f"{RULE_PARSER_FAILED} (the parser's result: {error.result})"
        ) from error
    except ValueError as error:  # the parsed target names nothing the owner has
        raise ApiError(422, "invalid_rule", str(error)) from error


def _rule_not_found(rule_id: str) -> ApiError:
    return ApiError(404, "rule_not_found", f"no rule with id {rule_id}")
