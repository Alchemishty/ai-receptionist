"""The checked-in OpenAPI schema the web app generates its types from."""

from __future__ import annotations

import json
from pathlib import Path

from receptionist.api.app import create_app
from receptionist.api.composition import null_deps

REPO = Path(__file__).resolve().parents[3]
CHECKED_IN_SCHEMA_PATH = REPO / "web" / "openapi.json"


def test_checked_in_openapi_matches_app() -> None:
    """Fails if the API contract changed without re-exporting web/openapi.json (TS types drift)."""
    checked_in_schema = json.loads(CHECKED_IN_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert checked_in_schema == create_app(null_deps()).openapi()
