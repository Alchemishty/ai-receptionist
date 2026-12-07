"""The owner's call log routes: list views, detail, 404/422 and the false-emergency rate."""

from __future__ import annotations

from datetime import timedelta

from fastapi import FastAPI

from receptionist.adapters.fakes.storage import InMemoryReviewStore
from receptionist.api.app import create_app
from receptionist.brain.ports.storage import (
    EMERGENCY_NO_BLOCK,
    EMERGENCY_YES,
    NewReviewItem,
    ReviewAnswer,
)
from receptionist.core.ids import CallId
from tests.api.call_log_double import StaticCallLog
from tests.api.conftest import client_for, deps_with
from tests.contracts.call_log_contract import T0, scenario

BLOCKED_ROW = {
    "call_id": "call-blocked",
    "started_at": (T0 + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
    "ended_at": None,
    "number_e164": "+919800000003",
    "raw_number": "+919800000003",
    "contact_name": None,
    "resolution": "blocked",
    "ended_by": None,
    "category": None,
    "summary_line": None,
    "importance_score": None,
    "has_saved_message": False,
    "open_review_count": 0,
    "is_aborted": False,
    "was_answered": False,
}


def _app() -> FastAPI:
    return create_app(deps_with(call_log=StaticCallLog(scenario())))


async def test_blocked_filter_returns_minimal_records() -> None:
    """Fails if a blocked attempt's summary, category or transcript reaches the owner (A6)."""
    async with client_for(_app()) as http:
        listed = await http.get("/api/calls", params={"view": "blocked"})
        detail = await http.get("/api/calls/call-blocked")
    assert listed.status_code == 200
    assert listed.json() == {"rows": [BLOCKED_ROW], "next_before": None}
    body = detail.json()
    assert body["row"] == BLOCKED_ROW
    assert (body["summary"], body["saved_message"], body["cost_usd"]) == (None, None, None)
    assert (body["turns"], body["notices"], body["reviews"]) == ([], [], [])


async def test_answered_is_the_default_view_and_the_cursor_pages() -> None:
    """Fails if the default view isn't answered calls, or `next_before` doesn't fetch the
    next page (the same `started_at|call_id` cursor as /api/traces)."""
    async with client_for(_app()) as http:
        first = (await http.get("/api/calls", params={"limit": "2"})).json()
        second = (
            await http.get("/api/calls", params={"limit": "2", "before": first["next_before"]})
        ).json()
    assert [r["call_id"] for r in first["rows"]] == ["call-tie-b", "call-tie-a"]
    assert first["next_before"] == f"{(T0 + timedelta(minutes=3)).isoformat()}|call-tie-a"
    assert [r["call_id"] for r in second["rows"]] == ["call-aborted", "call-message"]
    assert second["next_before"] is None


async def test_needs_review_and_resolution_filters_reach_the_reader() -> None:
    """Fails if the route drops the needs_review or resolution query parameters."""
    async with client_for(_app()) as http:
        review = (await http.get("/api/calls", params={"needs_review": "true"})).json()
        unresolved = (await http.get("/api/calls", params={"resolution": "unresolved"})).json()
    assert [r["call_id"] for r in review["rows"]] == ["call-message"]
    assert [r["call_id"] for r in unresolved["rows"]] == ["call-aborted"]


async def test_aborted_call_shows_internal_error() -> None:
    """Fails if an aborted call (stored unresolved/error, L32) isn't marked for the owner."""
    async with client_for(_app()) as http:
        body = (await http.get("/api/calls/call-aborted")).json()
    assert body["row"]["is_aborted"] is True
    assert body["row"]["ended_by"] == "error"


async def test_detail_shows_message_transcript_notices_cost_and_reviews() -> None:
    """Fails if the detail drops what the owner reads: summary, message, turns in order,
    notices, cost and the open review first."""
    async with client_for(_app()) as http:
        body = (await http.get("/api/calls/call-message")).json()
    assert body["summary"].startswith("Rahul called")
    assert body["saved_message"]["callback_e164"] == "+919800000002"
    assert [t["speaker"] for t in body["turns"]] == ["agent", "caller"]
    assert [n["notice_id"] for n in body["notices"]] == ["n-1", "n-2"]
    assert body["cost_usd"] == 0.0123
    assert [(r["review_id"], r["status"]) for r in body["reviews"]] == [
        ("r-open", "open"),
        ("r-applied", "applied"),
    ]
    assert body["reviews"][1]["answer_choice"] == "no_change"


async def test_unknown_call_is_404() -> None:
    """Fails if a missing call is a 500 or an empty 200 instead of 404 call_not_found."""
    async with client_for(_app()) as http:
        response = await http.get("/api/calls/call-missing")
    assert response.status_code == 404
    assert response.json() == {"error": "call_not_found", "detail": "no call with id call-missing"}


async def test_bad_view_and_bad_cursor_are_422() -> None:
    """Fails if an unknown view or a malformed cursor is accepted or crashes."""
    async with client_for(_app()) as http:
        view = await http.get("/api/calls", params={"view": "missed"})
        cursor = await http.get("/api/calls", params={"before": "yesterday"})
        naive = await http.get("/api/calls", params={"before": "2026-11-17T10:00:00|call-a"})
    assert view.status_code == 422
    assert view.json()["error"] == "invalid_request"
    assert "view" in view.json()["detail"]
    assert cursor.status_code == 422
    assert "before" in cursor.json()["detail"]
    assert naive.status_code == 422
    assert "before" in naive.json()["detail"]


async def test_stats_report_the_false_emergency_rate() -> None:
    """Fails if the rate isn't (not an emergency, answered either way) from the review store."""
    reviews = InMemoryReviewStore()
    for choice in (EMERGENCY_NO_BLOCK, EMERGENCY_YES, EMERGENCY_NO_BLOCK, "no_change"):
        review_id = await reviews.create(
            NewReviewItem(CallId("c1"), "Was it really an emergency?", (choice,), {})
        )
        assert review_id is not None
        await reviews.answer(review_id, ReviewAnswer(choice, None, None))
    async with client_for(create_app(deps_with(reviews=reviews))) as http:
        response = await http.get("/api/calls/stats")
    assert response.status_code == 200
    assert response.json() == {"false_emergency": {"not_emergency": 2, "answered": 3}}
