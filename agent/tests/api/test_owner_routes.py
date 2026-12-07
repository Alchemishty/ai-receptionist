"""The owner's mode over HTTP: read the effective mode, and set it as the owner."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from receptionist.adapters.fakes.storage import InMemoryOwnerStore
from receptionist.api.app import create_app
from receptionist.core.models import OwnerMode
from receptionist.core.triage.types import ModeSource
from tests.api.conftest import TEST_WEB_ORIGIN, client_for, deps_with
from tests.core.factories import OWNER

MISSING = {
    "error": "owner_profile_missing",
    "detail": "no owner profile saved; complete onboarding or load the demo owner",
}


async def test_get_mode_reports_mode_source_and_expiry() -> None:
    """Fails if the console can't show why the owner is Busy and when it reverts."""
    expires_at = datetime.now(UTC) + timedelta(hours=1)
    owner = InMemoryOwnerStore()
    await owner.save_profile(
        replace(OWNER, mode=OwnerMode.BUSY, mode_source=ModeSource.AUTO, mode_expires_at=expires_at)
    )
    async with client_for(create_app(deps_with(owner=owner))) as http:
        response = await http.get("/api/owner/mode")
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "busy"
    assert body["mode_source"] == "auto"
    assert datetime.fromisoformat(body["mode_expires_at"]) == expires_at


async def test_get_mode_reads_an_expired_automatic_mode_as_normal() -> None:
    """Fails if the console shows Busy after the automatic mode lapsed, unlike the call path."""
    owner = InMemoryOwnerStore()
    expired = datetime.now(UTC) - timedelta(minutes=1)
    await owner.save_profile(
        replace(OWNER, mode=OwnerMode.BUSY, mode_source=ModeSource.AUTO, mode_expires_at=expired)
    )
    async with client_for(create_app(deps_with(owner=owner))) as http:
        response = await http.get("/api/owner/mode")
    assert response.json()["mode"] == "normal"


async def test_put_mode_sets_owner_source_without_expiry() -> None:
    """Fails if an owner's switch is stored as automatic or keeps an old expiry (and reverts)."""
    owner = InMemoryOwnerStore()
    await owner.save_profile(
        replace(
            OWNER,
            mode=OwnerMode.BUSY,
            mode_source=ModeSource.AUTO,
            mode_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    async with client_for(create_app(deps_with(owner=owner))) as http:
        response = await http.put("/api/owner/mode", json={"mode": "dnd"})
    assert response.status_code == 200
    assert response.json() == {"mode": "dnd", "mode_source": "owner", "mode_expires_at": None}
    profile = await owner.get_profile()
    assert (profile.mode, profile.mode_source, profile.mode_expires_at) == (
        OwnerMode.DND,
        ModeSource.OWNER,
        None,
    )


async def test_mode_without_profile_is_409_naming_the_fix() -> None:
    """Fails if a missing owner profile crashes as a 500 or reads as a default mode."""
    async with client_for(create_app(deps_with(owner=InMemoryOwnerStore()))) as http:
        got = await http.get("/api/owner/mode")
        put = await http.put("/api/owner/mode", json={"mode": "busy"})
    assert (got.status_code, got.json()) == (409, MISSING)
    assert (put.status_code, put.json()) == (409, MISSING)


async def test_put_unknown_mode_is_422() -> None:
    """Fails if an unknown mode reaches the store instead of a named validation error."""
    owner = InMemoryOwnerStore()
    await owner.save_profile(OWNER)
    async with client_for(create_app(deps_with(owner=owner))) as http:
        response = await http.put("/api/owner/mode", json={"mode": "vacation"})
    assert response.status_code == 422
    assert response.json()["detail"].startswith("body.mode:")
    assert (await owner.get_profile()).mode is OwnerMode.NORMAL


async def test_cors_allows_the_mode_switch_put() -> None:
    """Fails if the browser's preflight blocks the owner console's mode switch."""
    async with client_for(create_app(deps_with())) as http:
        response = await http.options(
            "/api/owner/mode",
            headers={"Origin": TEST_WEB_ORIGIN, "Access-Control-Request-Method": "PUT"},
        )
    assert response.status_code == 200
    assert "PUT" in response.headers["access-control-allow-methods"]
