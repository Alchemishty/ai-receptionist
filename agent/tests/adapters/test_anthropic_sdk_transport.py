"""The adapter against the real anthropic SDK, with a mock HTTP transport (no network)."""

import json
from typing import Any

import anthropic
import httpx2
import pytest
import structlog
from pydantic import BaseModel

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.brain.ports.models import (
    InvalidModelOutput,
    ModelRefusal,
    ModelRole,
    StructuredRequest,
)

MODELS = {r: "claude-haiku-5-5" for r in ModelRole} | {
    ModelRole.POST_CALL: "claude-sonnet-5-5",
    ModelRole.RULE_PARSER: "claude-sonnet-5-5",
}


class Verdict(BaseModel):
    label: str


def _client(body: dict[str, Any]) -> anthropic.AsyncAnthropic:
    def handler(request: httpx2.Request) -> httpx2.Response:
        json.loads(request.content)
        return httpx2.Response(200, json=body)

    return anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )


def _message(text: str | None, stop_reason: str) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}] if text is not None else [],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


async def _structured(body: dict[str, Any]) -> tuple[object, list[dict[str, Any]]]:
    model = AnthropicChatModel(_client(body), MODELS, InMemoryCallStore())
    request = StructuredRequest(ModelRole.SCREENER, "sys", "user", Verdict, 4, "p_v1")
    with structlog.testing.capture_logs() as logs:
        try:
            result: object = await model.structured(request)
        except Exception as error:
            result = error
    return result, [r for r in logs if r["event"] == "llm_call"]


async def test_valid_output_parses_through_real_sdk() -> None:
    """Fails if the request shape or parsing breaks against the installed SDK."""
    result, records = await _structured(_message('{"label":"x"}', "end_turn"))
    assert result == Verdict(label="x") and [r["result"] for r in records] == ["ok"]


@pytest.mark.parametrize(
    "body",
    [_message('{"label":"x', "max_tokens"), _message('{"other":1}', "end_turn")],
    ids=["truncated", "schema_mismatch"],
)
async def test_invalid_output_maps_and_logs(body: dict[str, Any]) -> None:
    """Fails if bad JSON from the real SDK escapes as ValidationError with no log record (I1)."""
    result, records = await _structured(body)
    assert isinstance(result, InvalidModelOutput)
    assert [r["result"] for r in records] == ["invalid_output"]


async def test_refusal_with_no_content_maps_to_refusal() -> None:
    """Fails if a refusal through the real SDK isn't surfaced as ModelRefusal."""
    result, records = await _structured(_message(None, "refusal"))
    assert isinstance(result, ModelRefusal) and [r["result"] for r in records] == ["refusal"]
