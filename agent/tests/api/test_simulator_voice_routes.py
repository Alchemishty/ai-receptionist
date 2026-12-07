"""POST /api/simulator/voice-calls: a room ticket for the browser, never a secret."""

from __future__ import annotations

from datetime import UTC, datetime

from receptionist.adapters.livekit_rooms.rooms import UnavailableCallRooms
from receptionist.api.app import create_app
from receptionist.brain.ports.live import CallRoomsUnavailable, RoomTicket
from tests.api.conftest import client_for, deps_with


class RecordingRooms:
    def __init__(self, fails: bool = False) -> None:
        self.started: list[str] = []
        self.permits: list[str | None] = []
        self.fails = fails

    async def start(self, caller_number: str, permit_id: str | None) -> RoomTicket:
        if self.fails:
            raise CallRoomsUnavailable("LIVEKIT_URL: required for browser voice calls is not set")
        self.started.append(caller_number)
        self.permits.append(permit_id)
        return RoomTicket(
            "sim-abc", "jwt-token", "wss://lk.test", datetime(2026, 11, 16, tzinfo=UTC)
        )


async def test_voice_route_returns_room_ticket_for_stripped_number() -> None:
    """Fails if the browser can't join the call's room, or the number reaches the agent padded."""
    rooms = RecordingRooms()
    async with client_for(create_app(deps_with(rooms=rooms))) as http:
        response = await http.post("/api/simulator/voice-calls", json={"caller_number": " 98200 "})
    assert response.status_code == 201
    assert response.json() == {
        "room_name": "sim-abc",
        "participant_token": "jwt-token",
        "livekit_url": "wss://lk.test",
        "permit_id": None,
        "agent_wait_seconds": 30,
    }
    assert rooms.started == ["98200"]


async def test_voice_route_rejects_blank_number() -> None:
    """Fails if a blank caller number opens a room the agent can't screen."""
    rooms = RecordingRooms()
    async with client_for(create_app(deps_with(rooms=rooms))) as http:
        response = await http.post("/api/simulator/voice-calls", json={"caller_number": "  "})
    assert response.status_code == 422
    assert rooms.started == []


async def test_voice_route_503_names_missing_livekit_variable() -> None:
    """Fails if an API without LiveKit configuration crashes or hides which variable is missing
    (the rest of the API must still work)."""
    rooms = UnavailableCallRooms("LIVEKIT_URL")
    async with client_for(create_app(deps_with(rooms=rooms))) as http:
        response = await http.post("/api/simulator/voice-calls", json={"caller_number": "98200"})
        health = await http.get("/api/health")
    assert response.status_code == 503
    assert response.json() == {
        "error": "voice_unavailable",
        "detail": "LIVEKIT_URL: required for browser voice calls is not set",
    }
    assert health.status_code == 200


# --- Call capacity (Plan 3d Task 4) ------------------------------------------------------

from receptionist.adapters.fakes.call_admission import InMemoryCallAdmission  # noqa: E402
from receptionist.brain.call_admission import AdmissionGate  # noqa: E402
from receptionist.core.call_admission import AdmissionConfig, CallTransport, SlotPhase  # noqa: E402
from receptionist.core.config import TimeoutConfig  # noqa: E402


def _capacity() -> tuple[InMemoryCallAdmission, AdmissionGate]:
    store = InMemoryCallAdmission(AdmissionConfig(2, 60, 30))
    return store, AdmissionGate(store, TimeoutConfig())


async def test_voice_ticket_reserves_a_pending_slot_and_carries_its_permit() -> None:
    """Fails if a voice ticket is signed without reserving capacity (pending rooms must
    count before any job exists), or the permit doesn't reach the dispatch metadata."""
    store, gate = _capacity()
    rooms = RecordingRooms()
    async with client_for(create_app(deps_with(rooms=rooms, admission=gate))) as http:
        response = await http.post("/api/simulator/voice-calls", json={"caller_number": "98200"})
    assert response.status_code == 201
    permit = response.json()["permit_id"]
    assert rooms.permits == [permit] and len(permit) >= 32
    (slot, _) = await store.slots()
    assert (slot.phase, slot.transport) == (SlotPhase.RESERVED, CallTransport.VOICE_ROOM)


async def test_full_capacity_refuses_the_ticket_with_retry_after() -> None:
    """Fails if a third call gets a ticket (and later a paid voice job), or the refusal isn't
    429 call_capacity_exceeded with a positive Retry-After the browser can read."""
    store, gate = _capacity()
    await store.reserve(CallTransport.TEXT_WEB)
    await store.reserve(CallTransport.VOICE_ROOM)
    rooms = RecordingRooms()
    app = create_app(deps_with(rooms=rooms, admission=gate))
    async with client_for(app) as http:
        response = await http.post(
            "/api/simulator/voice-calls",
            json={"caller_number": "98200"},
            headers={"Origin": "http://localhost:3000"},
        )
    assert response.status_code == 429
    assert response.json()["error"] == "call_capacity_exceeded"
    assert 1 <= int(response.headers["retry-after"]) <= 60
    assert "retry-after" in response.headers["access-control-expose-headers"].casefold()
    assert rooms.started == []


async def test_failed_room_setup_cancels_its_reservation() -> None:
    """Fails if a ticket that couldn't be signed (LiveKit unconfigured) keeps its slot."""
    store, gate = _capacity()
    app = create_app(deps_with(rooms=RecordingRooms(fails=True), admission=gate))
    async with client_for(app) as http:
        response = await http.post("/api/simulator/voice-calls", json={"caller_number": "98200"})
    assert response.status_code == 503
    assert [s.phase for s in await store.slots()] == [SlotPhase.FREE, SlotPhase.FREE]


async def test_browser_can_cancel_a_pending_ticket_but_not_an_active_call() -> None:
    """Fails if a tab that gave up waiting can't free its pending slot, or the cancel route
    can free a call a voice job already claimed."""
    store, gate = _capacity()
    pending = await store.reserve(CallTransport.VOICE_ROOM)
    active = await store.reserve(CallTransport.VOICE_ROOM)
    await store.claim(active.permit_id, "job-1")
    async with client_for(create_app(deps_with(admission=gate))) as http:
        cancelled = await http.post(f"/api/simulator/voice-calls/{pending.permit_id}/cancel")
        refused = await http.post(f"/api/simulator/voice-calls/{active.permit_id}/cancel")
        again = await http.post(f"/api/simulator/voice-calls/{pending.permit_id}/cancel")
    assert (cancelled.status_code, cancelled.json()) == (200, {"cancelled": True})
    assert (refused.status_code, refused.json()) == (200, {"cancelled": False})
    assert again.json() == {"cancelled": False}
    assert [s.phase for s in await store.slots()] == [SlotPhase.FREE, SlotPhase.ACTIVE]


async def test_capacity_store_outage_is_503_admission_unavailable() -> None:
    """Fails if a capacity-store outage signs a ticket anyway or isn't the named 503."""

    class Broken(InMemoryCallAdmission):
        async def reserve(self, transport: CallTransport):  # type: ignore[no-untyped-def]  # override for the test
            raise TimeoutError

    gate = AdmissionGate(Broken(AdmissionConfig(2, 60, 30)), TimeoutConfig())
    rooms = RecordingRooms()
    async with client_for(create_app(deps_with(rooms=rooms, admission=gate))) as http:
        response = await http.post("/api/simulator/voice-calls", json={"caller_number": "98200"})
    assert response.status_code == 503
    assert response.json()["error"] == "admission_unavailable"
    assert rooms.started == []


async def test_ticket_tells_the_browser_how_long_to_wait_for_the_agent() -> None:
    """Fails if the browser can't bound its wait for an agent that never joins (worker down,
    L85): the ticket carries the configured wait."""
    rooms = RecordingRooms()
    app = create_app(deps_with(rooms=rooms, voice_agent_wait_seconds=12))
    async with client_for(app) as http:
        response = await http.post("/api/simulator/voice-calls", json={"caller_number": "98200"})
    assert response.json()["agent_wait_seconds"] == 12
