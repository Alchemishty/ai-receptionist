"""`ReceptionistAgent` never replies on LiveKit's behalf (voice design §6.1)."""

from __future__ import annotations

import pytest
from livekit.agents import StopResponse, UserTurnExceededEvent, llm
from structlog.testing import capture_logs

from receptionist.voice.agent import ReceptionistAgent


async def test_user_turn_exceeded_only_logs() -> None:
    """Fails if a long caller turn makes the agent call LiveKit's default `generate_reply`
    (it needs a running session, so it would raise here) instead of only logging."""
    agent = ReceptionistAgent()
    event = UserTurnExceededEvent(
        transcript="aur ek baat",
        accumulated_transcript="bahut lambi baat aur ek baat",
        accumulated_word_count=6,
        duration=12.5,
    )

    with capture_logs() as logs:
        await agent.on_user_turn_exceeded(event)

    assert logs == [
        {
            "event": "user_turn_exceeded",
            "log_level": "info",
            "accumulated_word_count": 6,
            "duration_ms": 12500,
        }
    ]


async def test_turn_hook_stops_the_reply() -> None:
    """Fails if the turn hook returns normally, letting LiveKit go on to generate a reply."""
    agent = ReceptionistAgent()
    message = llm.ChatMessage(role="user", content=["Main Rahul bol raha hoon"])

    with pytest.raises(StopResponse):
        await agent.on_user_turn_completed(llm.ChatContext.empty(), message)


def test_agent_has_no_instructions() -> None:
    """Fails if the agent carries instructions, a sign it's being used as an LLM agent."""
    assert ReceptionistAgent().instructions == ""
