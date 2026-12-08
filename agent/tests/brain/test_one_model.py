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
            "reason_turn": None,
            "request": "none",
            "request_quote": "",
            "location": "unchanged",
            "location_quote": "",
            "needs_owner_now": False,
            "urgency_quote": "",
            "message_turns": [],
            "message_consent": "unchanged",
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


@pytest.mark.parametrize(
    ("reason", "urgent"),
    [
        ("I'm calling about her routine post-surgery follow-up.", False),
        ("The appointment starts in five minutes and we need her consent.", True),
    ],
)
async def test_busy_urgency_requires_grounded_time_constraint(
    monkeypatch: pytest.MonkeyPatch, reason: str, urgent: bool
) -> None:
    def complete(request: httpx.Request) -> httpx.Response:
        answer = {
            "speech": "One moment.",
            "action": "ring",
            "purpose": "business_service",
            "evidence": reason,
            "reason": "legitimate",
            "reason_quote": reason,
            "reason_turn": None,
            "request": "speak",
            "request_quote": "Can I speak with her?",
            "location": "unchanged",
            "location_quote": "",
            "needs_owner_now": True,
            "urgency_quote": reason,
            "message_turns": [],
            "message_consent": "unchanged",
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(complete))
    )
    plan, _ = await OneModel().propose(
        [TranscriptLine(Speaker.CALLER, reason + " Can I speak with her?", "en")],
        caller_file(),
        None,
        1,
    )
    assert plan.conversation is not None
    assert plan.conversation.needs_owner_now is urgent
    assert plan.conversation.urgency_quote == (reason if urgent else "")


@pytest.mark.parametrize(
    ("caller", "proposed", "spoken", "expected"),
    [
        (
            "हां, उसको बोलना मुझे call कर दे.",
            "save_message",
            "ठीक है, मैं उन्हें बता दूँगी।",
            TurnAction.SAVE_MESSAGE,
        ),
        (
            "मेरा नाम राकेश है.",
            "continue",
            "धन्यवाद राकेश, क्या आप कोई संदेश छोड़ना चाहेंगे?",
            TurnAction.CONTINUE,
        ),
    ],
)
async def test_message_offer_advances_to_callback_or_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, caller: str, proposed: str, spoken: str, expected: TurnAction
) -> None:
    def complete(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert '"message_offer_already_heard": true' in body["messages"][0]["content"]
        answer = {
            "speech": spoken,
            "action": proposed,
            "purpose": "personal",
            "evidence": "Please ask her to call him back." if proposed == "save_message" else "",
            "reason": "casual",
            "reason_quote": "",
            "reason_turn": None,
            "request": "message" if proposed == "save_message" else "none",
            "request_quote": caller if proposed == "save_message" else "",
            "location": "unchanged",
            "location_quote": "",
            "needs_owner_now": False,
            "urgency_quote": "",
            "message_turns": [],
            "message_consent": "unchanged",
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(complete))
    )
    plan, _ = await OneModel().propose(
        [
            TranscriptLine(Speaker.AGENT, "क्या आप कोई संदेश छोड़ना चाहेंगे?", "hi"),
            TranscriptLine(Speaker.CALLER, caller, "hi"),
        ],
        caller_file(),
        None,
        1,
    )
    assert plan.action is expected
    if expected is TurnAction.SAVE_MESSAGE:
        assert plan.evidence == caller
    else:
        assert "संदेश" not in plan.speech


@pytest.mark.parametrize(
    ("latest", "choice", "references", "pending", "consent", "content"),
    [
        ("Yes.", "accepted", [1], False, True, ""),
        (
            "The appointment moved to Friday.",
            "unchanged",
            [2, 1, 2],
            True,
            True,
            "Change of plans. The appointment moved to Friday.",
        ),
        ("The appointment moved to Friday.", "unchanged", [0, 2], True, True, ""),
        ("The appointment moved to Friday.", "unchanged", [42], True, True, ""),
        ("The appointment moved to Friday.", "unchanged", [2], False, False, ""),
        ("No thanks.", "withdrawn", [1], True, False, ""),
    ],
)
@pytest.mark.parametrize(
    "offer", ["Would you like to leave a message?", "I can pass along a message if you'd like."]
)
async def test_message_turn_references_use_caller_text_and_preserve_consent(
    monkeypatch: pytest.MonkeyPatch,
    latest: str,
    choice: str,
    references: list[int],
    pending: bool,
    consent: bool,
    content: str,
    offer: str,
) -> None:
    def complete(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        history = json.loads(body["messages"][1]["content"])
        assert history[-1] == {"turn_id": len(history) - 1, "speaker": "caller", "text": latest}
        answer = {
            "speech": "",
            "action": "save_message",
            "purpose": "personal",
            "evidence": "Do not copy this paraphrase.",
            "reason": "unclear",
            "reason_quote": "",
            "reason_turn": None,
            "request": "message",
            "request_quote": latest if choice != "unchanged" else "",
            "location": "unchanged",
            "location_quote": "",
            "needs_owner_now": False,
            "urgency_quote": "",
            "message_turns": references,
            "message_consent": choice,
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(complete))
    )
    history = [TranscriptLine(Speaker.AGENT, offer, "en")]
    if latest != "Yes.":
        history.append(TranscriptLine(Speaker.CALLER, "Change of plans.", "en"))
    history.append(TranscriptLine(Speaker.CALLER, latest, "en"))
    plan, _ = await OneModel().propose(
        history,
        caller_file(),
        None,
        1,
        conversation=ConversationState(message_consent=pending),
    )
    assert plan.conversation is not None and plan.conversation.message_consent is consent
    assert plan.evidence == content
    if latest == "Yes.":
        assert plan.action is TurnAction.CONTINUE
        assert plan.speech == "What would you like me to pass on?"


@pytest.mark.parametrize(
    ("latest", "heard", "location", "blocked", "escalates"),
    [
        ("Which building?", "Leave it at the front desk.", "handoff_unavailable", True, False),
        (
            "Which building?",
            "Please check the delivery address in your app.",
            "blocked",
            True,
            True,
        ),
        ("There is no front desk.", "Leave it at the front desk.", "unchanged", True, True),
        ("Sorry, can you repeat that?", "Leave it at the front desk.", "unchanged", False, False),
    ],
)
async def test_delivery_escalation_requires_a_blocked_handoff(
    monkeypatch, latest, heard, location, blocked, escalates
):
    def complete(request: httpx.Request) -> httpx.Response:
        answer = {
            "speech": "One moment.",
            "action": "dropoff" if not blocked else "ring",
            "purpose": "delivery",
            "evidence": latest,
            "reason": "legitimate",
            "reason_quote": latest,
            "reason_turn": None,
            "request": "none",
            "request_quote": "",
            "location": location,
            "location_quote": latest if location != "unchanged" else "",
            "needs_owner_now": False,
            "urgency_quote": "",
            "message_turns": [],
            "message_consent": "unchanged",
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(complete))
    )
    plan, _ = await OneModel().propose(
        [TranscriptLine(Speaker.AGENT, heard, "en"), TranscriptLine(Speaker.CALLER, latest, "en")],
        caller_file(),
        None,
        1,
        conversation=ConversationState(delivery_known=True),
    )
    assert plan.conversation is not None
    assert plan.conversation.location_blocked is blocked
    assert plan.conversation.delivery_handoff_blocked is escalates
    if latest == "Which building?" and not escalates:
        assert plan.action is TurnAction.CONTINUE
        assert "check the delivery address" in plan.speech
    if not blocked:
        assert plan.action is TurnAction.DROPOFF
