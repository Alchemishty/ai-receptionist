"""The API app: health, error rendering and CORS."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import structlog.testing
from fastapi import HTTPException

from receptionist.adapters.fakes.storage import InMemoryOwnerStore
from receptionist.api.app import ApiError, create_app
from tests.api.conftest import TEST_WEB_ORIGIN, client_for, deps_with
from tests.api.read_model_double import StaticCallReadModel
from tests.core.factories import OWNER

NO_WORKER = {"last_seen_at": None, "is_alive": False}


async def test_health_reports_missing_owner_profile() -> None:
    """Fails if health hides that onboarding hasn't happened (L14): the web app needs it."""
    app = create_app(deps_with(owner=InMemoryOwnerStore()))  # no profile saved
    async with client_for(app) as http:
        response = await http.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "owner_profile": False,
        "setup_complete": False,
        "voice_worker": NO_WORKER,
    }


async def test_health_reports_saved_owner_profile() -> None:
    """Fails if health reports onboarding missing after the owner profile was saved."""
    owner = InMemoryOwnerStore()
    await owner.save_profile(OWNER)
    async with client_for(create_app(deps_with(owner=owner))) as http:
        response = await http.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "owner_profile": True,
        "setup_complete": False,
        "voice_worker": NO_WORKER,
    }


async def test_health_reports_setup_complete_once_marked() -> None:
    """Fails if health can't tell Try it that onboarding finished (a saved profile alone is
    step 1, redesign spec §6), so a reload mid-onboarding would skip the remaining steps."""
    owner = InMemoryOwnerStore()
    await owner.save_profile(OWNER)
    await owner.mark_setup_complete()
    async with client_for(create_app(deps_with(owner=owner))) as http:
        response = await http.get("/api/health")
    assert response.json()["setup_complete"] is True


async def test_health_reports_voice_worker_staleness() -> None:
    """Fails if health calls a voice worker alive after its heartbeat went stale (over 45 s), or
    dead while it beats, so the simulator would hide or wrongly blame a missing worker."""
    now = datetime.now(UTC)

    async def voice_worker(last_seen_at: datetime) -> dict[str, object]:
        read_model = StaticCallReadModel(
            worker_heartbeats=[("receptionist-one-model", last_seen_at)]
        )
        async with client_for(create_app(deps_with(read_model=read_model))) as http:
            body: dict[str, object] = (await http.get("/api/health")).json()["voice_worker"]
        return body

    fresh = await voice_worker(now - timedelta(seconds=10))
    stale = await voice_worker(now - timedelta(seconds=46))
    assert fresh["is_alive"] is True
    assert stale["is_alive"] is False
    assert datetime.fromisoformat(str(stale["last_seen_at"])) == now - timedelta(seconds=46)


async def test_api_error_renders_json_error_and_detail() -> None:
    """Fails if a route's ApiError leaks as HTML/500 instead of a named JSON error."""
    app = create_app(deps_with())

    @app.get("/api/throwaway")
    async def throwaway() -> None:
        raise ApiError(404, "call_not_found", "no call with id x")

    async with client_for(app) as http:
        response = await http.get("/api/throwaway")
    assert response.status_code == 404
    assert response.json() == {"error": "call_not_found", "detail": "no call with id x"}


async def test_validation_error_renders_invalid_request_naming_the_field() -> None:
    """Fails if a bad query value returns FastAPI's default body instead of the named JSON error."""
    app = create_app(deps_with())

    @app.get("/api/throwaway")
    async def throwaway(limit: int) -> None:
        return None

    async with client_for(app) as http:
        response = await http.get("/api/throwaway", params={"limit": "many"})
    assert response.status_code == 422
    assert response.json() == {
        "error": "invalid_request",
        "detail": (
            "query.limit: Input should be a valid integer, unable to parse string as an integer"
        ),
    }


async def test_cors_allows_only_configured_web_origin() -> None:
    """Fails if any origin can read the API from a browser."""
    app = create_app(deps_with(web_origin=TEST_WEB_ORIGIN))
    preflight_headers = {"access-control-request-method": "GET"}
    async with client_for(app) as http:
        allowed = await http.options(
            "/api/health", headers={"origin": TEST_WEB_ORIGIN, **preflight_headers}
        )
        refused = await http.options(
            "/api/health", headers={"origin": "https://evil.example", **preflight_headers}
        )
    assert allowed.headers["access-control-allow-origin"] == TEST_WEB_ORIGIN
    assert "access-control-allow-origin" not in refused.headers


async def test_unknown_route_renders_not_found_json() -> None:
    """Fails if an unknown path returns Starlette's `{"detail": ...}` body, not
    `{error, detail}`."""
    async with client_for(create_app(deps_with())) as http:
        response = await http.get("/api/nowhere")
    assert response.status_code == 404
    assert response.json() == {"error": "not_found", "detail": "Not Found"}


async def test_wrong_method_renders_method_not_allowed_json() -> None:
    """Fails if a wrong method returns Starlette's default body or drops the Allow header."""
    async with client_for(create_app(deps_with())) as http:
        response = await http.delete("/api/health")
    assert response.status_code == 405
    assert response.json() == {"error": "method_not_allowed", "detail": "Method Not Allowed"}
    assert response.headers["allow"] == "GET"


async def test_other_http_exception_renders_http_code_json() -> None:
    """Fails if an HTTP error other than 404/405 loses the `{error, detail}` shape."""
    app = create_app(deps_with())

    @app.get("/api/throwaway")
    async def throwaway() -> None:
        raise HTTPException(status_code=418, detail="short and stout")

    async with client_for(app) as http:
        response = await http.get("/api/throwaway")
    assert response.status_code == 418
    assert response.json() == {"error": "http_418", "detail": "short and stout"}


async def test_unhandled_exception_renders_internal_error_and_logs() -> None:
    """Fails if a crash returns a plain-text 500, leaks the exception's text (row data) into the
    body, loses the CORS header the browser needs to read it, or isn't logged."""
    app = create_app(deps_with(web_origin=TEST_WEB_ORIGIN))

    @app.get("/api/throwaway")
    async def throwaway() -> None:
        raise RuntimeError("secret row data: +919800000001")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    with structlog.testing.capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.get("/api/throwaway", headers={"origin": TEST_WEB_ORIGIN})
    assert response.status_code == 500
    assert response.json() == {
        "error": "internal_error",
        "detail": "RuntimeError: see server logs",
    }
    assert response.headers["access-control-allow-origin"] == TEST_WEB_ORIGIN
    (record,) = [log for log in logs if log["event"] == "api_unhandled_error"]
    assert (record["log_level"], record["path"], record["method"]) == (
        "error",
        "/api/throwaway",
        "GET",
    )
    assert record["error_type"] == "RuntimeError"
