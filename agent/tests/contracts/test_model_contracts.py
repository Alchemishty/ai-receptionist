"""ChatModel behaviour shared by the fake and the Anthropic adapter (real SDK, mock HTTP)."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest
from pydantic import BaseModel

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.brain.ports.models import (
    ChatMessage,
    ChatModel,
    InvalidModelOutput,
    ModelRole,
    ModelUnavailable,
    StructuredRequest,
    TextRequest,
)

MODELS = {r: "claude-haiku-5-5" for r in ModelRole}


class Verdict(BaseModel):
    label: str


def _sse(chunks: list[str]) -> str:
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "m1",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        *(
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": c}}
            for c in chunks
        ),
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 5},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _anthropic(scenario: str) -> ChatModel:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if scenario == "unavailable":
            return httpx2.Response(
                403,
                json={
                    "error": {
                        "type": "permission_error",
                        "message": "not available for this account",
                    }
                },
            )
        if scenario == "stream":
            return httpx2.Response(
                200, text=_sse(["Hello", " there."]), headers={"content-type": "text/event-stream"}
            )
        text = '{"label":"x"}' if scenario == "valid" else '{"label":'
        stop = "end_turn" if scenario == "valid" else "max_tokens"
        return httpx2.Response(
            200,
            json={
                "id": "m1",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": text}],
                "stop_reason": stop,
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    client = anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicChatModel(client, MODELS, InMemoryCallStore())


def _fake(scenario: str) -> ChatModel:
    return FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                Verdict(label="x") if scenario == "valid" else InvalidModelOutput("bad")
            ]
        },
        text=[
            ModelUnavailable("model unavailable")
            if scenario == "unavailable"
            else ["Hello", " there."]
        ],
    )


BACKENDS: list[Callable[[str], ChatModel]] = [_fake, _anthropic]
REQUEST = StructuredRequest(ModelRole.SCREENER, "sys", "user", Verdict, 4, "p_v1")


@pytest.mark.parametrize("make", BACKENDS, ids=["fake", "anthropic"])
async def test_valid_structured_output_returned(make: Callable[[str], ChatModel]) -> None:
    """Fails if a backend returns anything but a validated schema instance."""
    assert await make("valid").structured(REQUEST) == Verdict(label="x")


@pytest.mark.parametrize("make", BACKENDS, ids=["fake", "anthropic"])
async def test_invalid_structured_output_raises(make: Callable[[str], ChatModel]) -> None:
    """Fails if fake and real models disagree on how bad output surfaces."""
    with pytest.raises(InvalidModelOutput):
        await make("invalid").structured(REQUEST)


@pytest.mark.parametrize("make", BACKENDS, ids=["fake", "anthropic"])
async def test_stream_yields_text_in_order(make: Callable[[str], ChatModel]) -> None:
    """Fails if streamed text arrives out of order or incomplete."""
    request = TextRequest(ModelRole.RESPONDER, "p", (ChatMessage("user", "hi"),), "note", 50, "v1")
    assert "".join([c async for c in make("stream").stream_text(request)]) == "Hello there."


@pytest.mark.parametrize("make", BACKENDS, ids=["fake", "anthropic"])
async def test_unavailable_model_preserves_port_failure(make):
    """Fails if fake and adapter disagree on inaccessible models, breaking benchmark
    classification."""
    request = TextRequest(ModelRole.RESPONDER, "p", (ChatMessage("user", "hi"),), "note", 50, "v1")
    with pytest.raises(ModelUnavailable):
        async for _ in make("unavailable").stream_text(request):
            pass
