"""Live checks against the Anthropic API. Run: uv run pytest -m live (needs ANTHROPIC_API_KEY)."""

import os
import time

import anthropic
import pytest
from pydantic import BaseModel

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.brain.ports.models import ChatMessage, ModelRole, StructuredRequest, TextRequest

pytestmark = pytest.mark.live

MODELS = {
    ModelRole.RESPONDER: "claude-haiku-5-5",
    ModelRole.SCREENER: "claude-haiku-5-5",
    ModelRole.POST_CALL: "claude-sonnet-5-5",
    ModelRole.RULE_PARSER: "claude-sonnet-5-5",
    ModelRole.TRANSLITERATION: "claude-haiku-5-5",
    ModelRole.ALIAS_SUGGESTER: "claude-haiku-5-5",
    ModelRole.SIMULATED_CALLER: "claude-sonnet-5-5",
    ModelRole.EVAL_JUDGE: "claude-sonnet-5-5",
}


class Purpose(BaseModel):
    purpose: str


@pytest.fixture
def model() -> AnthropicChatModel:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY is not set; live tests need a real key")
    return AnthropicChatModel(anthropic.AsyncAnthropic(), MODELS, InMemoryCallStore())


async def test_responder_streams_and_reports_first_token_latency(model: AnthropicChatModel) -> None:
    """Fails if Haiku streaming breaks; prints first-token latency for the latency budget."""
    request = TextRequest(
        ModelRole.RESPONDER,
        "You answer phone calls for Asha. Be brief." * 40,
        (ChatMessage("user", "Hello, is Asha there? I have a parcel."),),
        "Goal: give_delivery_instructions. Reply in English.",
        150,
        "responder_v1",
    )
    started = time.monotonic()
    first_token_ms = None
    text = ""
    async for chunk in model.stream_text(request):
        if first_token_ms is None:
            first_token_ms = int((time.monotonic() - started) * 1000)
        text += chunk
    print(f"responder first_token_ms={first_token_ms}")
    assert text.strip() and first_token_ms is not None


@pytest.mark.parametrize("role", [ModelRole.SCREENER, ModelRole.POST_CALL])
async def test_structured_output_parses(model: AnthropicChatModel, role: ModelRole) -> None:
    """Fails if structured output stops validating for Haiku or Sonnet (with fallbacks)."""
    request = StructuredRequest(
        role,
        "Classify the call purpose in one word.",
        "Hi, I'm calling from HDFC about a pre-approved loan.",
        Purpose,
        30,
        "live_v1",
    )
    result = await model.structured(request)
    assert result.purpose
