"""Rules & Memory (web design §5.7): companies, number memory, contacts and name tokens.
Routes call a reader, a store, `OrgService` or `edit_contact`; they hold no SQL or rules."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.orgs import OrgsUnavailable
from receptionist.api.rate_limits import RateGroup, rate_group
from receptionist.api.schemas import (
    AliasRequest,
    AliasSuggestionsResponse,
    BlockedNumberListResponse,
    BlockedNumberResponse,
    ContactEditRequest,
    ContactListResponse,
    ContactResponse,
    ErrorResponse,
    NameTokenEditRequest,
    NameTokenListResponse,
    NameTokenResponse,
    NumberMemoryListResponse,
    NumberMemoryResponse,
    OrgCreatedResponse,
    OrgCreateRequest,
    OrgListResponse,
    OrgResponse,
)
from receptionist.brain.contact_import import edit_contact
from receptionist.brain.ports.read_model import MAX_LIST_LIMIT
from receptionist.brain.ports.storage import ContactEdit
from receptionist.core.ids import ContactId, NumberE164, OrgId
from receptionist.core.orgs import AliasRejectedError
from receptionist.core.phone import Parsed, normalize_number

router = APIRouter(prefix="/memory")
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_INVALID: dict[int | str, dict[str, Any]] = {422: {"model": ErrorResponse}}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
_NOT_FOUND_OR_INVALID: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (404, 422)
}
_ALIAS_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (404, 422, 503)
}


# --- companies ----------------------------------------------------------------------------


@router.get("/orgs", response_model=OrgListResponse)
async def list_orgs(request: Request) -> OrgListResponse:
    deps: ApiDeps = request.app.state.deps
    return OrgListResponse(
        orgs=[
            OrgResponse(
                org_id=org.org_id,
                name=org.name,
                aliases=list(org.aliases),
                rejected_aliases=list(org.rejected_aliases),
                linked_numbers=list(org.linked_numbers),
                alias_questions_enabled=org.alias_questions_enabled,
            )
            for org in await deps.memory.orgs()
        ]
    )


@router.post("/orgs", status_code=201, response_model=OrgCreatedResponse, responses=_INVALID)
async def create_org(request: Request, body: OrgCreateRequest) -> OrgCreatedResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        org = await deps.org_store.get_or_create(body.name)
    except ValueError as error:  # the name has no key once normalised ("Pvt Ltd")
        raise ApiError(422, "invalid_company_name", str(error)) from error
    return OrgCreatedResponse(org_id=org.org_id, name=org.name, aliases=list(org.aliases))


@router.get(
    "/orgs/suggest",
    response_model=AliasSuggestionsResponse,
    responses=_ALIAS_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.RULE_PARSING))],
)
async def suggest_aliases(
    request: Request,
    name: Annotated[str, Query(min_length=1, max_length=200)],
) -> AliasSuggestionsResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        suggestions = await deps.orgs.suggest(name)
    except OrgsUnavailable as error:
        raise ApiError(503, "orgs_unavailable", str(error)) from error
    except ValueError as error:
        raise ApiError(422, "invalid_company_name", str(error)) from error
    return AliasSuggestionsResponse(suggestions=list(suggestions))


@router.post("/orgs/{org_id}/aliases", status_code=204, responses=_ALIAS_ERRORS)
async def confirm_alias(request: Request, org_id: str, body: AliasRequest) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        await deps.orgs.confirm_alias(OrgId(org_id), body.alias)
    except OrgsUnavailable as error:
        raise ApiError(503, "orgs_unavailable", str(error)) from error
    except KeyError as error:
        raise _org_not_found(org_id) from error
    except AliasRejectedError as error:
        raise ApiError(422, "alias_rejected", str(error)) from error
    return Response(status_code=204)


@router.post("/orgs/{org_id}/rejected-aliases", status_code=204, responses=_NOT_FOUND_OR_INVALID)
async def reject_alias(request: Request, org_id: str, body: AliasRequest) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        await deps.org_store.reject_alias(OrgId(org_id), body.alias)
    except KeyError as error:
        raise _org_not_found(org_id) from error
    return Response(status_code=204)


@router.post("/orgs/{org_id}/alias-questions/disable", status_code=204, responses=_NOT_FOUND)
async def disable_alias_questions(request: Request, org_id: str) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        await deps.org_store.disable_alias_questions(OrgId(org_id))
    except KeyError as error:
        raise _org_not_found(org_id) from error
    return Response(status_code=204)


# --- number memory ------------------------------------------------------------------------


@router.get("/numbers", response_model=NumberMemoryListResponse, responses=_INVALID)
async def list_numbers(
    request: Request, limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 100
) -> NumberMemoryListResponse:
    deps: ApiDeps = request.app.state.deps
    return NumberMemoryListResponse(
        numbers=[
            NumberMemoryResponse(
                number_e164=number.number_e164,
                call_count=number.call_count,
                first_seen_at=number.first_seen_at,
                last_seen_at=number.last_seen_at,
                identity_claims=list(number.identity_claims),
                org_name=number.org_name,
                last_resolution=number.last_resolution,
                forward_grant_expires_at=number.forward_grant_expires_at,
                decline_hold_expires_at=number.decline_hold_expires_at,
            )
            for number in await deps.memory.number_memories(limit)
        ]
    )


@router.delete("/numbers/{number_e164}", status_code=204, responses=_NOT_FOUND)
async def forget_number(request: Request, number_e164: str) -> Response:
    deps: ApiDeps = request.app.state.deps
    if not await deps.number_memory.forget(NumberE164(number_e164)):
        raise ApiError(404, "number_not_found", f"no memory of {number_e164}")
    return Response(status_code=204)


# --- manual blocks ----------------------------------------------------------------------------


@router.get("/blocked", response_model=BlockedNumberListResponse)
async def list_blocked(request: Request) -> BlockedNumberListResponse:
    deps: ApiDeps = request.app.state.deps
    return BlockedNumberListResponse(
        numbers=[
            BlockedNumberResponse(
                number_e164=blocked.number_e164,
                blocked_at=blocked.blocked_at,
                origin_call_id=blocked.origin_call_id,
            )
            for blocked in await deps.blocks.all()
        ]
    )


def _number_or_422(raw: str) -> NumberE164:
    parsed = normalize_number(raw)
    if not isinstance(parsed, Parsed):
        raise ApiError(422, "invalid_number", f"{raw!r} isn't a phone number")
    return NumberE164(parsed.number_e164)


@router.put("/blocked/{number}", status_code=204, responses=_INVALID)
async def block_number(request: Request, number: str) -> Response:
    """Block a number: never answered, above every rule (owner, 2026-11-18)."""
    deps: ApiDeps = request.app.state.deps
    await deps.blocks.block(_number_or_422(number), None)
    return Response(status_code=204)


@router.delete("/blocked/{number}", status_code=204, responses=_NOT_FOUND_OR_INVALID)
async def unblock_number(request: Request, number: str) -> Response:
    deps: ApiDeps = request.app.state.deps
    number_e164 = _number_or_422(number)
    if not await deps.blocks.unblock(number_e164):
        raise ApiError(404, "number_not_blocked", f"{number_e164} isn't blocked")
    return Response(status_code=204)


# --- contacts and names -------------------------------------------------------------------


@router.get("/contacts", response_model=ContactListResponse)
async def list_contacts(request: Request) -> ContactListResponse:
    deps: ApiDeps = request.app.state.deps
    return ContactListResponse(
        contacts=[
            ContactResponse(
                contact_id=contact.contact_id,
                display_name=contact.display_name,
                aliases=list(contact.aliases),
                numbers_e164=list(contact.numbers_e164),
                relationship=contact.relationship,
                tags=list(contact.tags),
                is_vip=contact.is_vip,
                notes=contact.notes,
                spoken_form_override=contact.spoken_form_override,
                spoken_name=contact.spoken_name,
            )
            for contact in await deps.memory.contacts()
        ]
    )


@router.put(
    "/contacts/{contact_id}",
    status_code=204,
    responses=_NOT_FOUND_OR_INVALID,
    dependencies=[Depends(rate_group(RateGroup.CONTACT_WORK))],
)
async def update_contact(request: Request, contact_id: str, body: ContactEditRequest) -> Response:
    deps: ApiDeps = request.app.state.deps
    edit = ContactEdit(
        display_name=body.display_name,
        relationship=body.relationship or None,
        tags=tuple(tag.strip() for tag in body.tags if tag.strip()),
        is_vip=body.is_vip,
        notes=body.notes or None,
        spoken_form_override=body.spoken_form_override,
    )
    try:
        await edit_contact(ContactId(contact_id), edit, deps.contact_writer, deps.tokens, deps.jobs)
    except KeyError as error:
        raise ApiError(404, "contact_not_found", f"no contact with id {contact_id}") from error
    except ValueError as error:
        raise ApiError(422, "invalid_contact", str(error)) from error
    return Response(status_code=204)


@router.get("/name-tokens", response_model=NameTokenListResponse)
async def list_name_tokens(request: Request) -> NameTokenListResponse:
    deps: ApiDeps = request.app.state.deps
    return NameTokenListResponse(
        tokens=[
            NameTokenResponse(
                token=token.token,
                is_name=token.is_name,
                devanagari=token.devanagari,
                spoken_form=token.spoken_form,
                source=token.source,
                contact_count=token.contact_count,
            )
            for token in await deps.memory.name_tokens()
        ]
    )


@router.put("/name-tokens/{token}", status_code=204, responses=_NOT_FOUND_OR_INVALID)
async def update_name_token(request: Request, token: str, body: NameTokenEditRequest) -> Response:
    deps: ApiDeps = request.app.state.deps
    try:
        await deps.tokens.update_forms(token, body.devanagari, body.spoken_form)
    except KeyError as error:
        raise ApiError(404, "name_token_not_found", f"no name token {token!r}") from error
    except ValueError as error:
        raise ApiError(422, "invalid_name_token", str(error)) from error
    return Response(status_code=204)


def _org_not_found(org_id: str) -> ApiError:
    return ApiError(404, "org_not_found", f"no company with id {org_id}")
