"""The receptionist-api command line."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from receptionist.api import cli


def test_export_openapi_writes_sorted_schema_without_a_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if export-openapi needs DATABASE_URL or writes a schema the web app can't diff
    stably (unsorted, unindented or missing the trailing newline)."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    output_path = tmp_path / "openapi.json"
    monkeypatch.setattr("sys.argv", ["receptionist-api", "export-openapi", str(output_path)])
    cli.main()
    text = output_path.read_text(encoding="utf-8")
    schema = json.loads(text)
    assert "/api/health" in schema["paths"]
    assert text == json.dumps(schema, indent=2, sort_keys=True) + "\n"


def test_serve_bounds_graceful_shutdown() -> None:
    """Fails if Ctrl-C with an owner or simulator tab open waits forever: the tab's SSE stream
    only ends when the lifespan stops the feed, after uvicorn's drain."""
    from receptionist.api.app import create_app
    from receptionist.api.cli import GRACEFUL_SHUTDOWN_SECONDS, server_config
    from receptionist.api.composition import null_deps

    config = server_config(create_app(null_deps()), "127.0.0.1", 8000)
    assert config.timeout_graceful_shutdown == GRACEFUL_SHUTDOWN_SECONDS == 5


def test_serve_runs_exactly_one_process_even_with_web_concurrency(monkeypatch) -> None:
    """Fails if the API could start several worker processes (WEB_CONCURRENCY or a config
    change): request-limit windows live in one process's memory, so two processes would each
    allow the full budget (Plan 3d Task 5)."""
    from fastapi import FastAPI

    from receptionist.api.cli import server_config

    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    assert server_config(FastAPI(), "0.0.0.0", 8000).workers == 1
