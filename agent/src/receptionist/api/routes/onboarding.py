"""Onboarding (web design §5.8): the owner profile, the greeting preview, contact import and
Reset to demo."""

from __future__ import annotations

from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response

from receptionist.api.deps import ApiDeps
from receptionist.api.errors import ApiError
from receptionist.api.rate_limits import RateGroup, rate_group
from receptionist.api.routes.owner import PROFILE_MISSING_DETAIL
from receptionist.api.schemas import (
    ContactImportResponse,
    DemoResetResponse,
    ErrorResponse,
    GreetingPreviewRequest,
    GreetingPreviewResponse,
    OwnerProfileResponse,
    ProfileRequest,
    SkippedRow,
)
from receptionist.brain.contact_import import import_contacts, parse_contacts_csv, parse_vcards
from receptionist.brain.onboarding import (
    apply_demo_owner,
    demo_seed,
    greeting_preview,
    reset_to_demo,
)
from receptionist.brain.ports.demo_reset import CallLive
from receptionist.core.models import OwnerMode, OwnerProfile

router = APIRouter(prefix="/onboarding")
MAX_IMPORT_BYTES = 1024 * 1024  # 1 MB: thousands of contacts
# FastAPI's `responses` parameter is typed `dict[int | str, dict[str, Any]]`.
_MISSING: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
_INVALID: dict[int | str, dict[str, Any]] = {422: {"model": ErrorResponse}}
_IMPORT_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (413, 422)
}


@router.get("/profile", response_model=OwnerProfileResponse, responses=_MISSING)
async def get_profile(request: Request) -> OwnerProfileResponse:
    deps: ApiDeps = request.app.state.deps
    try:
        return _profile_response(await deps.owner.get_profile())
    except LookupError as error:
        raise ApiError(409, "owner_profile_missing", PROFILE_MISSING_DETAIL) from error


@router.put("/profile", response_model=OwnerProfileResponse, responses=_INVALID)
async def put_profile(request: Request, body: ProfileRequest) -> OwnerProfileResponse:
    """Save the owner's answers. An existing profile keeps its mode (with source and expiry)
    and the precedence answer; a new profile starts normal."""
    deps: ApiDeps = request.app.state.deps
    profile = await deps.owner.save_answers(_with_answers(None, body))
    return _profile_response(profile)


@router.post("/greeting-preview", response_model=GreetingPreviewResponse, responses=_INVALID)
async def preview_greeting(body: GreetingPreviewRequest) -> GreetingPreviewResponse:
    """The greeting for these (unsaved) answers, from the call's own greeting function."""
    owner = _with_answers(None, body)
    return GreetingPreviewResponse(text=greeting_preview(owner, body.caller_name))


@router.post(
    "/contacts",
    response_model=ContactImportResponse,
    responses=_IMPORT_ERRORS,
    dependencies=[Depends(rate_group(RateGroup.CONTACT_WORK))],
)
async def import_contact_file(
    request: Request, filename: Annotated[str, Query(min_length=1, max_length=200)]
) -> ContactImportResponse:
    """The file's text is the request body (`.csv` or `.vcf`, at most 1 MB)."""
    deps: ApiDeps = request.app.state.deps
    extension = filename.rsplit(".", 1)[-1].casefold() if "." in filename else ""
    if extension not in ("csv", "vcf"):
        raise ApiError(
            422,
            "unsupported_file",
            f"filename: '.{extension}' isn't a contacts file; use a .csv or .vcf export"
            if extension
            else f"filename: {filename!r} has no extension; use a .csv or .vcf export",
        )
    body = await _bounded_body(request)
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ApiError(422, "invalid_file", f"{filename}: not UTF-8 text") from error
    try:
        parsed = parse_contacts_csv(text) if extension == "csv" else parse_vcards(text)
    except ValueError as error:  # a CSV without the name and phones columns
        raise ApiError(422, "invalid_file", f"{filename}: {error}") from error
    report = await import_contacts(parsed, deps.contact_writer, deps.tokens, deps.jobs)
    return ContactImportResponse(
        imported=report.imported,
        skipped=[SkippedRow(row=e.row_number, reason=e.message) for e in report.errors],
        duplicate_numbers=list(report.duplicate_numbers),
        queued_tokens=list(report.new_tokens),
    )


@router.post(
    "/reset-demo",
    response_model=DemoResetResponse,
    responses=_MISSING,
    dependencies=[Depends(rate_group(RateGroup.CONTACT_WORK))],
)
async def reset_demo(request: Request) -> DemoResetResponse:
    deps: ApiDeps = request.app.state.deps
    if deps.text_calls.live_call_count > 0:
        raise ApiError(409, "call_live", "a typed call is in progress; hang it up first")
    try:
        report = await reset_to_demo(deps.demo_reset, deps.tokens, deps.jobs)
    except CallLive as error:
        raise ApiError(409, "call_live", str(error)) from error
    return DemoResetResponse(imported=report.imported)


@router.post("/complete", status_code=204, responses=_MISSING)
async def complete_setup(request: Request) -> Response:
    """The last onboarding step: Try it shows the call screen from now on."""
    deps: ApiDeps = request.app.state.deps
    try:
        await deps.owner.mark_setup_complete()
    except LookupError as error:
        raise ApiError(409, "owner_profile_missing", PROFILE_MISSING_DETAIL) from error
    return Response(status_code=204)


@router.post(
    "/demo-owner",
    status_code=204,
    responses=_MISSING,
    dependencies=[Depends(rate_group(RateGroup.CONTACT_WORK))],
)
async def use_demo_owner(request: Request) -> Response:
    """Use the demo owner: Aditya's whole setup (profile, VIPs, rules), then setup complete."""
    deps: ApiDeps = request.app.state.deps
    try:
        await apply_demo_owner(
            demo_seed(), deps.owner, deps.directory, deps.contact_writer, deps.rules
        )
    except LookupError as error:
        raise ApiError(
            409, "demo_contacts_missing", f"{error}. Use Reset to demo to load the sample contacts."
        ) from error
    return Response(status_code=204)


async def _bounded_body(request: Request) -> bytes:
    """The body, refused as 413 once it passes MAX_IMPORT_BYTES (read in chunks)."""
    chunks: list[bytes] = []
    size_bytes = 0
    async for chunk in request.stream():
        size_bytes += len(chunk)
        if size_bytes > MAX_IMPORT_BYTES:
            raise ApiError(
                413, "file_too_large", f"contacts file over {MAX_IMPORT_BYTES // 1024} KB"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _with_answers(current: OwnerProfile | None, body: ProfileRequest) -> OwnerProfile:
    """The owner's answers over `current` (its mode and precedence kept), or a new profile in
    Normal mode."""
    base = current or OwnerProfile("", "", "", "", "", OwnerMode.NORMAL, "")
    return replace(
        base,
        display_name=body.display_name,
        spoken_name=body.spoken_name,
        pronoun_subject=body.pronoun_subject,
        pronoun_object=body.pronoun_object,
        delivery_instructions=body.delivery_instructions,
        delivery_faq=body.delivery_faq,
    )


def _profile_response(profile: OwnerProfile) -> OwnerProfileResponse:
    return OwnerProfileResponse(
        display_name=profile.display_name,
        spoken_name=profile.spoken_name,
        pronoun_subject=profile.pronoun_subject,
        pronoun_object=profile.pronoun_object,
        assistant_name=profile.assistant_name,
        delivery_instructions=profile.delivery_instructions,
        delivery_faq=profile.delivery_faq,
        mode=profile.mode,
        mode_source=profile.mode_source,
        mode_expires_at=profile.mode_expires_at,
    )
