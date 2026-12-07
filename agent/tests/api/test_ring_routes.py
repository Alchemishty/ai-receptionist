"""Owner-phone route statuses and card JSON over fake ports."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from receptionist.adapters.fakes.rings import InMemoryRingAnswerStore
from receptionist.api.app import create_app
from receptionist.brain.ports.live import RingStatus
from receptionist.brain.ports.read_model import ActiveRing
from receptionist.core.ids import CallId
from tests.api.conftest import client_for, deps_with
from tests.api.read_model_double import StaticCallReadModel
from tests.contracts.owner_channel_contract import CARD


async def test_answer_routes_distinguish_success_missing_conflict_and_bad_input() -> None:
    """Fails if owner taps return ambiguous errors or permit repeated/invalid answers."""
    store = InMemoryRingAnswerStore()
    store.statuses["r1"] = RingStatus.RINGING
    async with client_for(create_app(deps_with(rings=store))) as http:
        first = await http.post("/api/rings/r1/answer", json={"answer": "accept"})
        late = await http.post("/api/rings/r1/answer", json={"answer": "decline"})
        missing = await http.post("/api/rings/missing/answer", json={"answer": "accept"})
        invalid = await http.post("/api/rings/r1/answer", json={"answer": "maybe"})
    assert first.status_code == 200
    assert first.json() == {"ring_id": "r1", "status": "accepted"}
    assert late.status_code == 409
    assert late.json() == {"error": "ring_not_ringing", "detail": "ring r1 is accepted"}
    assert missing.status_code == 404
    assert missing.json() == {"error": "ring_not_found", "detail": "no ring with id missing"}
    assert invalid.status_code == 422
    assert invalid.json()["detail"].startswith("body.answer:")


async def test_active_route_returns_card_fields_and_only_last_ten_minutes() -> None:
    """Fails if the owner's phone loses card facts or mixes old rings into its active window."""
    now = datetime.now(UTC)
    card = asdict(CARD)
    card["risk_flags"] = list(CARD.risk_flags)
    recent = ActiveRing(
        "r1", CallId("c1"), 2, card, RingStatus.RINGING, now, None, None, None, None
    )
    old = ActiveRing(
        "old",
        CallId("c1"),
        1,
        card,
        RingStatus.CANCELLED,
        now - timedelta(minutes=11),
        None,
        None,
        None,
        None,
    )
    reader = StaticCallReadModel(rings=[old, recent])
    async with client_for(create_app(deps_with(read_model=reader))) as http:
        response = await http.get("/api/rings/active")
    assert response.status_code == 200
    rows = response.json()["rings"]
    assert len(rows) == 1
    assert rows[0] == {
        **card,
        "ring_id": "r1",
        "call_id": "c1",
        "attempt": 2,
        "display": "ringing",
        "label": "Ringing",
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "answered_at": None,
    }


async def test_corrupt_ring_card_returns_named_json_error() -> None:
    """Fails if corrupt stored cards silently lose required caller information or return HTML."""
    ring = ActiveRing(
        "bad", CallId("c1"), 1, {}, RingStatus.RINGING, datetime.now(UTC), None, None, None, None
    )
    async with client_for(
        create_app(deps_with(read_model=StaticCallReadModel(rings=[ring])))
    ) as http:
        response = await http.get("/api/rings/active")
    assert response.status_code == 500
    assert response.json()["error"] == "corrupt_ring_record"
    assert "owner_rings.card for ring bad" in response.json()["detail"]
