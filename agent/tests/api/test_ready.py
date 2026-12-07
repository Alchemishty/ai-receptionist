"""Readiness must check the database/schema and fail closed without exposing credentials."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import asyncpg
import pytest

from receptionist.adapters.postgres.migrate import SchemaMismatch
from receptionist.api.app import create_app
from receptionist.api.composition import build_api
from tests.api.conftest import client_for, deps_with
from tests.api.test_composition import _settings, fresh_schema  # noqa: F401


async def test_ready_is_not_configured_for_export_apps() -> None:
    """Guards against reporting readiness when no real database probe is wired."""
    async with client_for(create_app(deps_with())) as http:
        response = await http.get("/api/ready")
    assert response.status_code == 503
    assert response.json()["error"] == "not_ready"


@pytest.mark.parametrize("error", [SchemaMismatch("wrong schema"), OSError("password=secret")])
async def test_ready_failure_is_a_redacted_503(error: Exception) -> None:
    """Guards against schema drift passing readiness or driver errors leaking secrets."""

    async def check() -> None:
        raise error

    async with client_for(create_app(deps_with(readiness_check=check))) as http:
        response = await http.get("/api/ready", headers={"origin": "http://localhost:3000"})
    assert response.status_code == 503
    assert response.json() == {
        "error": "not_ready",
        "detail": "database connectivity or schema check failed",
    }
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"


async def test_ready_times_out_a_hung_database() -> None:
    """Guards against a hung pool acquisition hanging the deployment check forever."""

    async def check() -> None:
        await asyncio.Event().wait()

    timeout = asyncio.timeout
    with patch("receptionist.api.routes.health.asyncio.timeout", lambda _: timeout(0.01)):
        async with client_for(create_app(deps_with(readiness_check=check))) as http:
            response = await http.get("/api/ready")
    assert response.status_code == 503


async def test_ready_checks_real_schema_after_startup(
    database_url: str,
    fresh_schema: str,  # noqa: F811
) -> None:
    """Guards against a startup-only check, or requiring onboarding for readiness."""
    app, close = await build_api(_settings(database_url, fresh_schema))
    connection = await asyncpg.connect(
        database_url, server_settings={"search_path": fresh_schema + ",public"}
    )
    try:
        async with client_for(app) as http:
            response = await http.get("/api/ready")
            assert response.status_code == 200
            assert response.json() == {"status": "ok"}
            await connection.execute(
                "DELETE FROM schema_migrations WHERE name = "
                "(SELECT max(name) FROM schema_migrations)"
            )
            assert (await http.get("/api/ready")).status_code == 503
    finally:
        await connection.close()
        await close()
