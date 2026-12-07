from dataclasses import replace
from typing import cast

import anthropic
import pytest
import structlog

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.alias_suggester import AliasSuggester
from receptionist.brain.llm_schemas import AliasSuggestions
from receptionist.brain.orgs import OrgService
from receptionist.brain.ports.models import ModelRole
from receptionist.core.config import TimeoutConfig
from receptionist.textmode.composition import DEFAULT_MODELS
from tests.adapters.sdk_double import ParsedResponse, SdkDouble
from tests.core.factories import CONFIG


@pytest.mark.parametrize("result", ["ok", "timeout", "refusal", "invalid_output", "error"])
async def test_suggester_results_logged_once_and_failure_falls_back(result: str) -> None:
    """Fails if timeout/refusal/invalid output/error prevents adding a company, loses code
    suggestions, leaks error text, or emits anything but one llm_call record and row."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(AliasSuggestions(aliases=["Acme"]))
    if result == "timeout":
        sdk.delay_seconds = 1
    elif result == "refusal":
        sdk.parse_response = ParsedResponse(None, stop_reason="refusal")
    elif result == "invalid_output":
        sdk.parse_response = ParsedResponse(None)
    elif result == "error":
        sdk.parse_error = RuntimeError("caller-derived secret")
    stores = in_memory_stores()
    recorded = []

    async def record(call_id, row):
        recorded.append((call_id, row))

    # Exercise the adapter's real logging and persistence path, with an SDK test double.
    stores.calls.append_llm_call = record
    model = AnthropicChatModel(cast(anthropic.AsyncAnthropic, sdk), DEFAULT_MODELS, stores.calls)
    timeouts = replace(TimeoutConfig(), alias_suggester_seconds=0.01)
    tracer = RecordingTracer()
    service = OrgService(
        stores.orgs, stores.contacts, AliasSuggester(model, timeouts, tracer), CONFIG
    )
    with structlog.testing.capture_logs() as logs:
        org = await service.add("Acme Global Finance")
        suggestions = await service.suggest(org.name)
        await model.flush()
    assert org.name == "Acme Global Finance"
    assert suggestions == (("agf", "Acme") if result == "ok" else ("agf",))
    [entry] = [r for r in logs if r["event"] == "llm_call"]
    assert entry["role"] == ModelRole.ALIAS_SUGGESTER.value
    assert entry["model"] == "claude-haiku-5-5" and entry["result"] == result
    assert len(recorded) == 1 and recorded[0][0] is None
    assert recorded[0][1].result == result
    failures = [r for r in logs if r["event"] == "alias_suggester_failed"]
    assert len(failures) == (0 if result == "ok" else 1)
    assert "caller-derived secret" not in str(logs)
    if failures:
        assert failures[0]["error_type"]
        assert tracer.named("alias_suggester.suggest")[0].errors
    assert sdk.calls[0]["output_format"] is AliasSuggestions
    assert "fallbacks" not in sdk.calls[0]


def test_alias_suggestions_schema_caps_model_output() -> None:
    """Fails if a sixth suggestion is accepted instead of rejecting invalid model output."""
    with pytest.raises(ValueError):
        AliasSuggestions(aliases=["a"] * 6)
