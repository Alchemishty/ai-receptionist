import json

import httpx
import pytest

from receptionist.brain.one_model import OneModel
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.turn_plan import ConversationState, TurnAction
from tests.core.factories import caller_file


@pytest.mark.parametrize("blocked", [False, True])
async def test_courier_role_reversal_never_asks_caller_where_to_leave_order(
    monkeypatch: pytest.MonkeyPatch, blocked: bool
) -> None:
    def complete(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "Delivery-specific rules" in body["messages"][0]["content"]
        assert '"reply_language": "en"' in body["messages"][0]["content"]
        answer = {
            "speech": "Where should I leave it?",
            "action": "continue",
            "purpose": "delivery",
            "evidence": "Delivery for Mira.",
            "reason": "legitimate",
            "reason_quote": "Delivery for Mira.",
            "request": "none",
            "request_quote": "",
            "location": "unchanged",
            "location_quote": "",
            "needs_owner_now": False,
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(complete))
    )
    file = caller_file()
    assert file.owner.delivery_instructions
    plan, _ = await OneModel().propose(
        [TranscriptLine(Speaker.CALLER, "Delivery for Mira.", "en")],
        file,
        None,
        1,
        conversation=ConversationState(location_blocked=blocked),
    )
    assert plan.speech == ""
    assert plan.action is (TurnAction.CONTINUE if blocked else TurnAction.DROPOFF)
