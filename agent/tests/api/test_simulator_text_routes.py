"""The simulator's typed-call, contact picker and transcript routes over fakes."""

from __future__ import annotations

from datetime import UTC, datetime

from receptionist.api.app import create_app
from receptionist.api.text_calls import TextCallStarted
from receptionist.brain.ports.read_model import CallTranscript, PickerContact
from receptionist.brain.ports.storage import Speaker, TurnRecord
from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, Resolution
from tests.api.conftest import client_for, deps_with
from tests.api.read_model_double import StaticCallReadModel

PROFILE_MISSING = {
    "error": "owner_profile_missing",
    "detail": "no owner profile saved; complete onboarding or load the demo owner",
}


class RecordingTextCalls:
    """Records what the routes ask of the registry; raises what a test scripts."""

    def __init__(self, *, start_error: Exception | None = None, answered: bool = True) -> None:
        self.start_error = start_error
        self.answered = answered
        self.started: list[str] = []
        self.lines: list[tuple[CallId, str]] = []
        self.hangups: list[CallId] = []
        self.live = {CallId("live-1")}

    async def start(self, raw_number: str) -> TextCallStarted:
        if self.start_error is not None:
            raise self.start_error
        self.started.append(raw_number)
        return TextCallStarted(CallId("live-1"), self.answered)

    def submit_line(self, call_id: CallId, text: str) -> None:
        if not text.strip():
            raise ValueError("text: a typed line must not be blank")
        if call_id not in self.live:
            raise KeyError(f"call {call_id} is not live")
        self.lines.append((call_id, text))

    def hang_up(self, call_id: CallId) -> None:
        if call_id not in self.live:
            raise KeyError(f"call {call_id} is not live")
        self.hangups.append(call_id)


async def test_start_strips_number_and_returns_201() -> None:
    """Fails if the typed number reaches the brain padded, or the call id isn't returned."""
    calls = RecordingTextCalls()
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        response = await http.post("/api/simulator/text-calls", json={"caller_number": " 98200 "})
    assert response.status_code == 201
    assert response.json() == {"call_id": "live-1", "answered": True}
    assert calls.started == ["98200"]


async def test_start_rejects_blank_and_overlong_numbers() -> None:
    """Fails if an empty or huge caller number starts a call instead of a 422 naming it."""
    calls = RecordingTextCalls()
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        blank = await http.post("/api/simulator/text-calls", json={"caller_number": "   "})
        long = await http.post("/api/simulator/text-calls", json={"caller_number": "9" * 33})
    assert blank.status_code == long.status_code == 422
    assert blank.json()["detail"].startswith("body.caller_number:")
    assert calls.started == []


async def test_no_owner_profile_409() -> None:
    """Fails if a typed call before onboarding crashes as a 500 instead of naming the fix."""
    calls = RecordingTextCalls(start_error=LookupError("no owner profile saved"))
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        response = await http.post("/api/simulator/text-calls", json={"caller_number": "98200"})
    assert (response.status_code, response.json()) == (409, PROFILE_MISSING)


async def test_lines_and_hangup_are_202() -> None:
    """Fails if a typed line or hang-up isn't handed to the live call."""
    calls = RecordingTextCalls()
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        line = await http.post("/api/simulator/text-calls/live-1/lines", json={"text": "Hello"})
        hangup = await http.post("/api/simulator/text-calls/live-1/hangup")
    assert (line.status_code, hangup.status_code) == (202, 202)
    assert calls.lines == [(CallId("live-1"), "Hello")]
    assert calls.hangups == [CallId("live-1")]


async def test_line_for_unknown_call_404() -> None:
    """Fails if a line for a finished or unknown call looks delivered."""
    calls = RecordingTextCalls()
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        line = await http.post("/api/simulator/text-calls/gone/lines", json={"text": "Hello"})
        hangup = await http.post("/api/simulator/text-calls/gone/hangup")
    assert line.status_code == hangup.status_code == 404
    assert line.json() == {"error": "call_not_live", "detail": "call gone is not live"}


async def test_blank_or_overlong_line_is_422() -> None:
    """Fails if an empty or oversized typed line becomes a caller turn."""
    calls = RecordingTextCalls()
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        blank = await http.post("/api/simulator/text-calls/live-1/lines", json={"text": "  "})
        long = await http.post("/api/simulator/text-calls/live-1/lines", json={"text": "x" * 501})
    assert blank.status_code == long.status_code == 422
    assert blank.json()["error"] == "invalid_line"
    assert long.json()["detail"].startswith("body.text:")
    assert calls.lines == []


async def test_contacts_for_picker() -> None:
    """Fails if the picker loses a contact's name or any of its numbers."""
    read_model = StaticCallReadModel(
        contacts=(PickerContact("c1", "Rahul Sharma", ("+919990000101", "+919990000102")),)
    )
    async with client_for(create_app(deps_with(read_model=read_model))) as http:
        response = await http.get("/api/simulator/contacts")
    assert response.json() == {
        "contacts": [
            {
                "contact_id": "c1",
                "display_name": "Rahul Sharma",
                "numbers_e164": ["+919990000101", "+919990000102"],
            }
        ]
    }


async def test_transcript_returns_turns_and_call_status() -> None:
    """Fails if the simulator can't show the stored turns or whether the call has ended."""
    ended_at = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
    transcript = CallTranscript(
        CallId("c1"),
        (
            TurnRecord(1, 0, Speaker.AGENT, "Hello, Asha's assistant.", "en", False, {}),
            TurnRecord(2, 1, Speaker.CALLER, "Hi", "en", False, {}),
        ),
        Resolution.MESSAGE_SAVED,
        EndedBy.AGENT,
        ended_at,
    )
    read_model = StaticCallReadModel(transcripts=(transcript,))
    async with client_for(create_app(deps_with(read_model=read_model))) as http:
        found = await http.get("/api/calls/c1/transcript")
        missing = await http.get("/api/calls/nope/transcript")
    body = found.json()
    assert [(t["speaker"], t["text"]) for t in body["turns"]] == [
        ("agent", "Hello, Asha's assistant."),
        ("caller", "Hi"),
    ]
    assert body["turns"][0] == {
        "turn_seq": 1,
        "turn_index": 0,
        "speaker": "agent",
        "text": "Hello, Asha's assistant.",
        "language": "en",
        "was_interrupted": False,
    }
    assert (body["call_id"], body["resolution"], body["ended_by"]) == (
        "c1",
        "message_saved",
        "agent",
    )
    assert datetime.fromisoformat(body["ended_at"]) == ended_at
    assert missing.status_code == 404
    assert missing.json() == {"error": "call_not_found", "detail": "no call with id nope"}


async def test_capacity_refusal_is_429_with_retry_after() -> None:
    """Fails if a typed start refused for capacity isn't 429 `call_capacity_exceeded` with a
    positive Retry-After (the browser shows the wait; retry is manual)."""
    from receptionist.brain.ports.call_admission import CallCapacityExceeded

    calls = RecordingTextCalls(start_error=CallCapacityExceeded(17))
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        response = await http.post("/api/simulator/text-calls", json={"caller_number": "98200"})
    assert response.status_code == 429
    assert response.json() == {
        "error": "call_capacity_exceeded",
        "detail": "every call slot is in use; try again in 17 seconds",
    }
    assert response.headers["retry-after"] == "17"


async def test_capacity_store_outage_is_503() -> None:
    """Fails if an admission outage reads as a generic 500 instead of the named 503."""
    from receptionist.brain.ports.call_admission import AdmissionUnavailable

    calls = RecordingTextCalls(
        start_error=AdmissionUnavailable("call admission reserve unavailable (TimeoutError)")
    )
    async with client_for(create_app(deps_with(text_calls=calls))) as http:
        response = await http.post("/api/simulator/text-calls", json={"caller_number": "98200"})
    assert response.status_code == 503
    assert response.json() == {
        "error": "admission_unavailable",
        "detail": "call admission reserve unavailable (TimeoutError)",
    }


async def test_transcript_carries_latest_decision_per_turn() -> None:
    """Fails if the Behind the scenes line would show a superseded decision for a turn, or a
    turn with no decision gets one invented."""
    from tests.contracts.simulator_reader_contract import stored_transcript

    read_model = StaticCallReadModel(transcripts=(stored_transcript(),))
    async with client_for(create_app(deps_with(read_model=read_model))) as http:
        body = (await http.get("/api/calls/call-1/transcript")).json()
    assert [(d["turn_index"], d["goal"]) for d in body["decisions"]] == [
        (0, "greet"),
        (1, "hold_for_owner"),
    ]
    assert body["decisions"][1] == {
        "turn_index": 1,
        "goal": "hold_for_owner",
        "relationship": "contact",
        "need": "routine",
        "importance": 0.6,
        "mode": "normal",
        "verification": "none",
        "purpose": None,
        "actions": ["ring_owner"],
    }
