"""The trace routes: list, detail and labels over the read model and label store ports."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from receptionist.adapters.fakes.storage import InMemoryCallStore, InMemoryTraceLabels
from receptionist.api.app import create_app
from receptionist.brain.ports.read_model import CallListFilter, CallListPage, CallTrace
from receptionist.brain.ports.storage import (
    CheckVerdict,
    EntryPoint,
    EvalScore,
    LabelStep,
    NewCall,
    Speaker,
    StepKind,
    TurnRecord,
    Verdict,
)
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import EndedBy, Resolution
from receptionist.evals.dataset import load_dataset
from tests.api.conftest import client_for, deps_with
from tests.api.read_model_double import StaticCallReadModel, call_trace, trace_label
from tests.contracts.storage_contract import llm_call_record

T0 = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


def _three_calls() -> StaticCallReadModel:
    return StaticCallReadModel(
        [
            call_trace("call-a", T0, resolution=Resolution.MESSAGE_SAVED, category="delivery"),
            call_trace(
                "call-b",
                T0 + timedelta(minutes=1),
                resolution=Resolution.MESSAGE_SAVED,
                category="delivery",
                labels=[trace_label("call-b", Verdict.FAIL, T0)],
            ),
            call_trace(
                "call-c",
                T0 + timedelta(minutes=2),
                resolution=Resolution.MESSAGE_SAVED,
                category="delivery",
            ),
            call_trace("call-other", T0 + timedelta(minutes=3), category="sales"),
        ]
    )


async def test_list_filters_and_cursor_round_trip() -> None:
    """Fails if filters aren't passed to the read model or the `before` cursor doesn't
    return exactly the next page."""
    app = create_app(deps_with(read_model=_three_calls()))
    params = {"resolution": "message_saved", "category": "delivery", "limit": "2"}
    async with client_for(app) as http:
        first = await http.get("/api/traces", params=params)
        assert first.status_code == 200
        first_body = first.json()
        second = await http.get(
            "/api/traces", params={**params, "before": first_body["next_before"]}
        )
    assert [row["call_id"] for row in first_body["rows"]] == ["call-c", "call-b"]
    expected_cursor = f"{(T0 + timedelta(minutes=1)).isoformat()}|call-b"
    assert first_body["next_before"] == expected_cursor
    second_body = second.json()
    assert [row["call_id"] for row in second_body["rows"]] == ["call-a"]
    assert second_body["next_before"] is None
    labelled = first_body["rows"][1]
    assert labelled["latest_label"]["verdict"] == "fail"
    assert labelled["ended_at"] is None  # unfinished call lists without error


async def test_list_label_and_time_filters_reach_the_read_model() -> None:
    """Fails if label, config_version or the time window filters are dropped on the way in."""
    seen: list[CallListFilter] = []

    class RecordingReadModel(StaticCallReadModel):
        async def list_calls(self, filters: CallListFilter) -> CallListPage:
            seen.append(filters)
            return await super().list_calls(filters)

    app = create_app(deps_with(read_model=RecordingReadModel()))
    async with client_for(app) as http:
        response = await http.get(
            "/api/traces",
            params={
                "label": "unlabelled",
                "config_version": "triage-1+responder-haiku-4-5+voice-1",
                "started_from": "2026-11-13T00:00:00Z",
                "started_to": "2026-11-14T00:00:00+05:30",
            },
        )
    assert response.status_code == 200
    assert response.json() == {"rows": [], "next_before": None}
    (filters,) = seen
    assert filters.label is not None and filters.label.value == "unlabelled"
    assert filters.config_version == "triage-1+responder-haiku-4-5+voice-1"
    assert filters.started_from == datetime(2026, 11, 13, tzinfo=UTC)
    assert filters.started_to == datetime(2026, 11, 13, 18, 30, tzinfo=UTC)
    assert (filters.limit, filters.before) == (50, None)


async def test_unknown_call_returns_404_json() -> None:
    """Fails if a missing call id leaks as 500 or as FastAPI's default 404 body."""
    app = create_app(deps_with(read_model=StaticCallReadModel()))
    async with client_for(app) as http:
        response = await http.get("/api/traces/call-missing")
    assert response.status_code == 404
    assert response.json() == {"error": "call_not_found", "detail": "no call with id call-missing"}


async def test_detail_returns_trace_detail() -> None:
    """Fails if the detail route doesn't serve the trace view for the stored call."""
    trace = replace(call_trace("call-a", T0), llm_calls=(llm_call_record(output=None),))
    app = create_app(deps_with(read_model=StaticCallReadModel([trace])))
    async with client_for(app) as http:
        response = await http.get("/api/traces/call-a")
    assert response.status_code == 200
    body = response.json()
    assert body["call"]["call_id"] == "call-a"
    assert [(c["llm_call_id"], c["output"]) for c in body["llm_calls"]] == [("llm-0", None)]
    assert body["timeline"] == []


async def test_corrupt_call_record_returns_500_json_naming_the_column() -> None:
    """Fails if the adapter's corrupt-JSON ValueError leaks as a bare 500 or is mistaken for a
    bad request (422)."""

    class CorruptReadModel(StaticCallReadModel):
        async def call_trace(self, call_id: CallId) -> CallTrace:
            raise ValueError("call_events.payload must be a JSON object for ev-1, got list")

    app = create_app(deps_with(read_model=CorruptReadModel()))
    async with client_for(app) as http:
        response = await http.get("/api/traces/call-a")
    assert response.status_code == 500
    assert response.json() == {
        "error": "corrupt_call_record",
        "detail": "call_events.payload must be a JSON object for ev-1, got list",
    }


async def test_bad_label_filter_returns_422_naming_field() -> None:
    """Fails if label=maybe is accepted or rejected without naming `label`."""
    app = create_app(deps_with(read_model=StaticCallReadModel()))
    async with client_for(app) as http:
        response = await http.get("/api/traces", params={"label": "maybe"})
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid_request"
    assert body["detail"].startswith("query.label: ")


async def test_limit_over_200_returns_422() -> None:
    """Fails if a page bigger than the reader's 200-row cap is accepted or not named."""
    app = create_app(deps_with(read_model=StaticCallReadModel()))
    async with client_for(app) as http:
        response = await http.get("/api/traces", params={"limit": "201"})
    assert response.status_code == 422
    assert response.json() == {
        "error": "invalid_request",
        "detail": "query.limit: Input should be less than or equal to 200",
    }


async def test_naive_started_from_returns_422_from_the_filter() -> None:
    """Fails if CallListFilter's ValueError (a time without a zone) leaks as 500."""
    app = create_app(deps_with(read_model=StaticCallReadModel()))
    async with client_for(app) as http:
        response = await http.get("/api/traces", params={"started_from": "2026-11-13T10:00:00"})
    assert response.status_code == 422
    assert response.json() == {
        "error": "invalid_request",
        "detail": "started_from must be timezone-aware (UTC), got naive 2026-11-13 10:00:00",
    }


async def test_malformed_before_cursor_returns_422() -> None:
    """Fails if a cursor without `|`, with a bad time, a naive time or no call id is accepted
    or rejected without naming `before`."""
    app = create_app(deps_with(read_model=StaticCallReadModel()))
    async with client_for(app) as http:
        for cursor in ("call-a", "yesterday|call-a", "2026-11-13T10:00:00+00:00|"):
            response = await http.get("/api/traces", params={"before": cursor})
            assert response.status_code == 422, cursor
            assert response.json() == {
                "error": "invalid_request",
                "detail": f"before: expected '<started_at ISO>|<call_id>', got {cursor!r}",
            }
        naive = await http.get("/api/traces", params={"before": "2026-11-13T10:00:00|call-a"})
    assert naive.status_code == 422
    assert naive.json()["detail"].startswith("before must be timezone-aware")


async def _labels_with_call(call_id: str) -> InMemoryTraceLabels:
    calls = InMemoryCallStore()
    await calls.create(
        NewCall(
            CallId(call_id),
            NumberE164("+919800000001"),
            "+919800000001",
            None,
            "triage-1+responder-haiku-4-5",
            T0,
            entry_point=EntryPoint.TEXT,
        )
    )
    return InMemoryTraceLabels(calls)


async def test_post_label_writes_history() -> None:
    """Fails if a label isn't stored or the latest label doesn't win."""
    labels = await _labels_with_call("call-a")
    app = create_app(deps_with(labels=labels))
    async with client_for(app) as http:
        first = await http.post(
            "/api/traces/call-a/labels",
            json={"verdict": "fail", "note": "too slow", "labeller": "  asha  "},
        )
        second = await http.post(
            "/api/traces/call-a/labels",
            json={"verdict": "pass", "note": "fine on rerun", "labeller": "ravi"},
        )
    assert (first.status_code, second.status_code) == (201, 201)
    history = await labels.history(CallId("call-a"))
    assert [(lab.label_id, lab.verdict, lab.note, lab.labeller) for lab in history] == [
        (first.json()["label_id"], Verdict.FAIL, "too slow", "asha"),
        (second.json()["label_id"], Verdict.PASS, "fine on rerun", "ravi"),
    ]
    latest = await labels.latest([CallId("call-a")])
    assert latest[CallId("call-a")].verdict == Verdict.PASS


async def test_blank_labeller_rejected() -> None:
    """Fails if a whitespace-only labeller is stored instead of rejected naming `labeller`."""
    labels = await _labels_with_call("call-a")
    app = create_app(deps_with(labels=labels))
    async with client_for(app) as http:
        response = await http.post(
            "/api/traces/call-a/labels",
            json={"verdict": "pass", "note": "", "labeller": "   "},
        )
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid_request"
    assert body["detail"].startswith("body.labeller: ")
    assert await labels.history(CallId("call-a")) == []


async def test_label_body_limits_and_verdict_validated() -> None:
    """Fails if an over-long note or labeller, or an unknown verdict, is stored."""
    labels = await _labels_with_call("call-a")
    app = create_app(deps_with(labels=labels))
    bad_bodies = {
        "body.note": {"verdict": "pass", "note": "x" * 2001, "labeller": "asha"},
        "body.labeller": {"verdict": "pass", "note": "", "labeller": "a" * 81},
        "body.verdict": {"verdict": "maybe", "note": "", "labeller": "asha"},
    }
    async with client_for(app) as http:
        for field_path, body in bad_bodies.items():
            response = await http.post("/api/traces/call-a/labels", json=body)
            assert response.status_code == 422, field_path
            assert response.json()["detail"].startswith(f"{field_path}: "), field_path
    assert await labels.history(CallId("call-a")) == []


async def test_label_unknown_call_returns_404() -> None:
    """Fails if TraceLabelStore's KeyError leaks as 500."""
    app = create_app(deps_with(labels=InMemoryTraceLabels(InMemoryCallStore())))
    async with client_for(app) as http:
        response = await http.post(
            "/api/traces/call-missing/labels",
            json={"verdict": "pass", "note": "", "labeller": "asha"},
        )
    assert response.status_code == 404
    assert response.json() == {"error": "call_not_found", "detail": "no call with id call-missing"}


async def test_openapi_declares_error_response_on_trace_routes() -> None:
    """Fails if the exported schema hides the real `{error, detail}` shape of 404/422."""
    schema = create_app(deps_with()).openapi()
    error_ref = {"$ref": "#/components/schemas/ErrorResponse"}
    for path, method in (
        ("/api/traces", "get"),
        ("/api/traces/{call_id}", "get"),
        ("/api/traces/{call_id}/labels", "post"),
    ):
        responses = schema["paths"][path][method]["responses"]
        for status in ("422",) if path == "/api/traces" else ("404", "422"):
            content = responses[status]["content"]["application/json"]["schema"]
            assert content == error_ref, (path, status)


async def test_detail_with_unpriced_model_still_loads() -> None:
    """Fails if one LLM call on an unpriced model turns the whole trace into a 500."""
    trace = replace(call_trace("call-a", T0), llm_calls=(llm_call_record(model="mystery-1"),))
    app = create_app(deps_with(read_model=StaticCallReadModel([trace])))
    async with client_for(app) as http:
        response = await http.get("/api/traces/call-a")
    assert response.status_code == 200
    body = response.json()
    assert (body["llm_calls"][0]["cost_usd"], body["total_llm_cost_usd"]) == (None, 0.0)
    assert body["unpriced_models"] == ["mystery-1"]


def test_openapi_describes_the_two_costs() -> None:
    """Fails if the schema doesn't tell the web app which cost is post-call's saved report and
    which is the sum of this trace's priced LLM calls (they differ by post-call's own call)."""
    schemas = create_app(deps_with()).openapi()["components"]["schemas"]
    assert schemas["TraceListItem"]["properties"]["cost_usd"]["description"] == (
        "cost saved by post-call (excludes post-call's own model call; null until post-call runs)"
    )
    assert schemas["TraceDetailResponse"]["properties"]["total_llm_cost_usd"]["description"] == (
        "sum of priced LLM calls in this trace"
    )


async def test_trace_list_filters_by_entry_point() -> None:
    """Fails if the API drops the entry point filter or omits the recorded entry point."""
    reader = StaticCallReadModel(
        [
            call_trace("text", T0, entry_point=EntryPoint.TEXT_WEB),
            call_trace("voice", T0, entry_point=EntryPoint.VOICE_ROOM),
        ]
    )
    async with client_for(create_app(deps_with(read_model=reader))) as http:
        response = await http.get("/api/traces", params={"entry_point": "voice_room"})
        invalid = await http.get("/api/traces", params={"entry_point": "unknown"})
    assert response.status_code == 200
    assert [(r["call_id"], r["entry_point"]) for r in response.json()["rows"]] == [
        ("voice", "voice_room")
    ]
    assert invalid.status_code == 422
    assert invalid.json()["detail"].startswith("query.entry_point:")


async def test_step_label_is_stored_with_its_target() -> None:
    """Fails if a pass/fail on one step (redesign spec §9) is stored as the call's verdict."""
    labels = await _labels_with_call("call-a")
    async with client_for(create_app(deps_with(labels=labels))) as http:
        response = await http.post(
            "/api/traces/call-a/labels",
            json={
                "verdict": "fail",
                "note": "over-escalated",
                "labeller": "asha",
                "step_kind": "screening",
                "step_ref": "ev-2",
            },
        )
    assert response.status_code == 201
    [stored] = await labels.history(CallId("call-a"))
    assert stored.step == LabelStep(StepKind.SCREENING, "ev-2")
    assert await labels.latest([CallId("call-a")]) == {}  # no call verdict yet


async def test_label_request_with_only_step_kind_is_422() -> None:
    """Fails if a half-named step (kind without ref, or ref without kind) is stored, which
    would read as a call verdict or an untargeted step."""
    labels = await _labels_with_call("call-a")
    async with client_for(create_app(deps_with(labels=labels))) as http:
        for extra in ({"step_kind": "turn"}, {"step_ref": "4"}):
            body = {"verdict": "pass", "note": "", "labeller": "asha", **extra}
            response = await http.post("/api/traces/call-a/labels", json=body)
            assert response.status_code == 422, extra
            assert "step" in response.json()["detail"], extra
    assert await labels.history(CallId("call-a")) == []


async def test_detail_includes_eval_scores() -> None:
    """Fails if eval scores on the CallTrace don't appear in the detail response."""
    score = EvalScore(
        "score-1",
        CallId("call-a"),
        "outcome_and_summary",
        CheckVerdict.PASS,
        "resolution present",
        T0,
    )
    trace = replace(call_trace("call-a", T0), eval_scores=(score,))
    app = create_app(deps_with(read_model=StaticCallReadModel([trace])))
    async with client_for(app) as http:
        response = await http.get("/api/traces/call-a")
    assert response.status_code == 200
    body = response.json()
    assert len(body["eval_scores"]) == 1
    assert body["eval_scores"][0]["check_name"] == "outcome_and_summary"
    assert body["eval_scores"][0]["verdict"] == "pass"
    assert body["eval_scores"][0]["detail"] == "resolution present"


async def test_promote_builds_dataset_item(tmp_path: Path) -> None:
    """Fails if promoting a passed trace doesn't write a dataset item, tagged as promoted, whose
    expected outcome is what the call actually did."""
    dataset_file = tmp_path / "golden.json"
    caller_turn = TurnRecord(0, 0, Speaker.CALLER, "Hi, is Meera there?", "en", False, {})
    agent_turn = TurnRecord(1, 0, Speaker.AGENT, "Hello, AI assistant.", "en", False, {})
    trace = replace(
        call_trace(
            "call-promote",
            T0,
            resolution=Resolution.MESSAGE_SAVED,
        ),
        turns=(caller_turn, agent_turn),
        labels=(trace_label("call-promote", Verdict.PASS, T0),),
    )
    trace = replace(trace, call=replace(trace.call, ended_by=EndedBy.CALLER_HUNG_UP))
    app = create_app(
        deps_with(
            read_model=StaticCallReadModel([trace]),
            dataset_path=dataset_file,
        )
    )
    async with client_for(app) as http:
        response = await http.post(
            "/api/traces/call-promote/promote",
            json={"tags": ["promoted"]},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["case_id"] == "prod-call-promote"
    items = load_dataset(dataset_file)
    assert len(items) == 1
    assert items[0].case_id == "prod-call-promote"
    assert items[0].persona.language == "en"
    # Replayed on the demo owner's data it ran with (review I3).
    assert set(items[0].tags) == {"promoted", "regression", "demo-owner"}
    expected = items[0].expected
    assert expected is not None and expected.resolution is Resolution.MESSAGE_SAVED
    assert expected.owner_rung is False
    assert expected.ended_by is None  # who hung up first varies between replays


async def test_promote_refuses_a_call_not_labelled_pass(tmp_path: Path) -> None:
    """Fails if a call with no verdict, or whose latest verdict is Fail, becomes a golden case:
    its actual outcome would be enshrined as the expected one (the owner's rule: Pass only)."""
    unlabelled = call_trace("call-new", T0, resolution=Resolution.DECLINED)
    relabelled = replace(
        call_trace("call-flip", T0, resolution=Resolution.DECLINED),
        labels=(
            trace_label("call-flip", Verdict.PASS, T0),
            trace_label("call-flip", Verdict.FAIL, T0 + timedelta(minutes=1)),
        ),
    )
    dataset_file = tmp_path / "golden.json"
    app = create_app(
        deps_with(
            read_model=StaticCallReadModel([unlabelled, relabelled]), dataset_path=dataset_file
        )
    )
    async with client_for(app) as http:
        for call_id in ("call-new", "call-flip"):
            response = await http.post(f"/api/traces/{call_id}/promote", json={})
            assert response.status_code == 409
            assert response.json()["error"] == "not_passed"
    assert not dataset_file.exists()


async def test_promote_without_dataset_path_returns_501() -> None:
    """Fails if the endpoint doesn't error when dataset_path is unconfigured."""
    trace = call_trace("call-x", T0, resolution=Resolution.MESSAGE_SAVED)
    app = create_app(deps_with(read_model=StaticCallReadModel([trace]), dataset_path=None))
    async with client_for(app) as http:
        response = await http.post("/api/traces/call-x/promote", json={})
    assert response.status_code == 501


async def test_promote_unknown_call_returns_404() -> None:
    """Fails if promote doesn't return 404 for a non-existent call."""
    dataset_file = Path("/tmp/not-used.json")
    app = create_app(
        deps_with(
            read_model=StaticCallReadModel(),
            dataset_path=dataset_file,
        )
    )
    async with client_for(app) as http:
        response = await http.post("/api/traces/no-such-call/promote", json={})
    assert response.status_code == 404
