"""Benchmark measurements must distinguish performance, failures and unavailable models."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast

import anthropic
import httpx2
import pytest

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.brain.ports.models import ChatMessage, ModelRole, TextRequest
from receptionist.brain.ports.storage import LlmCallRecord
from receptionist.core.config import TimeoutConfig
from receptionist.voice.harness.responder_benchmark import (
    BenchmarkSample,
    BenchmarkTarget,
    run_benchmark,
    summarize,
)
from tests.adapters.sdk_double import SdkDouble

MODELS = {role: "claude-haiku-4-5" for role in ModelRole}
REQUEST = TextRequest(
    ModelRole.RESPONDER,
    "production prefix",
    (ChatMessage("user", "Hi"),),
    "note",
    150,
    "responder_v2",
)


def sample(first_token_ms, *, warmup=False, cache_read_tokens=0):
    return BenchmarkSample(
        warmup=warmup,
        outcome="ok",
        record=LlmCallRecord(
            str(first_token_ms),
            "responder",
            "claude-haiku-4-5",
            "responder_v2",
            "benchmark",
            "prefix",
            (),
            "Hello",
            "ok",
            "end_turn",
            1000,
            first_token_ms,
            700,
            20,
            cache_read_tokens,
            False,
            datetime.now(UTC),
        ),
    )


def target(client=None, *, cache_prefix=True):
    sdk = client or SdkDouble()
    store = InMemoryCallStore()
    # SdkDouble implements the SDK surface used by the adapter, not its full generated type.
    model = AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, sdk), MODELS, store, cache_prefix=cache_prefix
    )
    return BenchmarkTarget(
        "anthropic", "claude-haiku-4-5", "production", model, store, REQUEST, cache_prefix
    ), sdk


def test_benchmark_reports_p50_p95_against_budget():
    """Fails if warmups affect percentiles, the 800 ms budget is lost, or cache requests are
    mistaken for actual hits."""
    rows = [
        sample(9999, warmup=True),
        sample(200),
        sample(400),
        sample(600, cache_read_tokens=4096),
        sample(900, cache_read_tokens=4096),
    ]
    result = summarize("anthropic", "claude-haiku-4-5", "production", True, rows, REQUEST)
    assert (result.p50_ms, result.p95_ms, result.over_budget) == (400, 900, True)
    assert result.cache_read_samples == 2
    assert result.successful_samples == 4
    assert (result.cached_p50_ms, result.cached_p95_ms) == (600, 900)
    assert result.samples == tuple(rows)


async def test_benchmark_warmup_and_exactly_one_record_per_call():
    """Fails if measurements bypass the adapter, miss usage rows or include the warmup as a
    measured call."""
    chosen, sdk = target()
    report = await run_benchmark([chosen], calls=3)
    [result] = report.results
    assert len(sdk.calls) == 4
    assert [row.warmup for row in result.samples] == [True, False, False, False]
    assert len({row.record.llm_call_id for row in result.samples}) == 4
    assert all(row.record.tokens_in == 100 for row in result.samples)
    assert result.status == "ok" and not report.has_errors


async def test_unavailable_model_reported_not_failed():
    """Fails if an account's forbidden model is called repeatedly or represented as a code
    failure."""

    def denied(request):
        return httpx2.Response(
            403,
            json={
                "error": {"type": "permission_error", "message": "not available for this account"}
            },
        )

    async with anthropic.AsyncAnthropicBedrock(
        api_key="test",
        aws_region="ap-south-1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(denied)),
    ) as client:
        chosen, _ = target(client)
        report = await run_benchmark([replace(chosen, route="bedrock")], calls=3)
    [result] = report.results
    assert result.status == "unavailable"
    assert result.p50_ms is None and result.p95_ms is None
    assert len(result.samples) == 1 and result.samples[0].record.result == "error"
    assert "403" in result.samples[0].detail
    assert not report.has_errors


async def test_hung_first_token_is_bounded_and_recorded_as_timeout():
    """Fails if a hung benchmark exceeds the Responder's configured first-token deadline or leaks
    its stream."""
    chosen, sdk = target()
    sdk.delay_seconds = 5
    timeouts = replace(TimeoutConfig(), responder_first_token_deadline_ms=10)
    report = await asyncio.wait_for(run_benchmark([chosen], calls=1, timeouts=timeouts), 1)
    [result] = report.results
    assert result.status == "error"
    assert all(row.record.result == "timeout" for row in result.samples)
    assert sdk.streams_closed == 2
    assert report.has_errors


async def test_cache_disabled_omits_cache_control_without_changing_text():
    """Fails if the uncached comparison merely changes the production prompt, or still requests
    caching."""
    chosen, sdk = target(cache_prefix=False)
    await run_benchmark([chosen], calls=1)
    for request in sdk.calls:
        assert request["system"][0] == {"type": "text", "text": REQUEST.system_prefix}
        assert request["system"][1] == {"type": "text", "text": REQUEST.directive_note}
        assert request["max_tokens"] == 150


async def test_unexpected_model_error_is_reported_as_error():
    """Fails if authentication and server errors masquerade as model unavailability or a
    successful timing."""

    def broken(request):
        return httpx2.Response(500, json={"error": {"type": "api_error", "message": "down"}})

    async with anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(broken)),
    ) as client:
        chosen, _ = target(client)
        report = await run_benchmark([chosen], calls=1)
    assert report.has_errors
    assert report.results[0].status == "error"
    assert report.results[0].p50_ms is None


@pytest.mark.parametrize("calls", [0, -1])
async def test_benchmark_rejects_invalid_call_count(calls):
    """Fails if invalid sample counts produce a successful empty report."""
    with pytest.raises(ValueError, match="calls"):
        await run_benchmark([], calls=calls)


async def test_stream_timeout_preserves_partial_usage_and_closes_stream():
    """Fails if a stream hanging after its first token leaks or loses consumed tokens."""
    chosen, sdk = target()
    sdk.chunk_gap_seconds = 5
    timeouts = replace(TimeoutConfig(), responder_stream_seconds=0.01)
    report = await asyncio.wait_for(run_benchmark([chosen], calls=1, timeouts=timeouts), 1)
    assert report.has_errors
    assert [row.record.result for row in report.results[0].samples] == ["cancelled", "cancelled"]
    assert [row.record.tokens_out for row in report.results[0].samples] == [1, 1]
    assert sdk.streams_closed == 2


async def test_cancelling_benchmark_flushes_the_cancelled_model_record():
    """Fails if cancelling the whole experiment skips stream closure or usage-record draining."""
    chosen, sdk = target()
    sdk.delay_seconds = 5
    task = asyncio.create_task(run_benchmark([chosen], calls=1))
    while not sdk.calls:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    records = await chosen.records.unattached_llm_calls(10)
    assert [row.result for row in records] == ["cancelled"]
    assert sdk.streams_closed == 1


async def test_empty_response_cannot_look_like_a_successful_measurement():
    """Fails if an empty model stream is reported as a valid zero-latency reply."""
    chosen, sdk = target()
    sdk.stream_chunks = []
    report = await run_benchmark([chosen], calls=1)
    assert report.has_errors
    assert report.results[0].p50_ms is None
    assert all(row.outcome == "error" for row in report.results[0].samples)


async def test_target_composition_defaults_and_owned_client_shutdown(monkeypatch):
    """Fails if benchmark defaults drift, unrelated vendor keys are needed, or owned clients
    leak."""
    from receptionist.brain.responder import MAX_OUTPUT_TOKENS, system_prefix
    from receptionist.textmode.composition import demo_owner
    from receptionist.voice.benchmark import composition

    real_client = anthropic.AsyncAnthropic
    clients = []

    def make(**kwargs):
        client = real_client(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(composition.anthropic, "AsyncAnthropic", make)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    async with composition.benchmark_targets("anthropic") as targets:
        assert len(targets) == 4
        assert [row.model_id for row in targets] == ["claude-haiku-4-5"] * 2 + [
            "claude-haiku-5-5"
        ] * 2
        assert [row.cache_prefix for row in targets] == [False, True, False, True]
        assert all(row.request.max_output_tokens == MAX_OUTPUT_TOKENS for row in targets)
        assert all(row.request.system_prefix == system_prefix(demo_owner()) for row in targets)
        assert not any(client.is_closed() for client in clients)
    assert all(client.is_closed() for client in clients)
    experimental = composition.benchmark_request(40, 10)
    assert experimental.max_output_tokens == 40
    assert experimental.system_prefix == "\n\n".join([system_prefix(demo_owner())] * 10)


async def test_both_routes_validate_all_keys_before_opening_clients(monkeypatch):
    """Fails if missing Bedrock credentials leak already opened direct clients or silently skip a
    route."""
    from unittest.mock import Mock

    from receptionist.voice.benchmark import composition

    make = Mock()
    monkeypatch.setattr(composition.anthropic, "AsyncAnthropic", make)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    with pytest.raises(ValueError, match="AWS_BEARER_TOKEN_BEDROCK"):
        async with composition.benchmark_targets("both"):
            pytest.fail("missing credentials must prevent entry")
    make.assert_not_called()


async def test_report_rejects_missing_usage_record():
    """Fails if successful text without its accounting row produces a valid benchmark report."""
    from receptionist.adapters.fakes.models import FakeChatModel

    chosen, _ = target()
    chosen = replace(chosen, model=FakeChatModel(text=[["Hi."]]))
    with pytest.raises(ValueError, match="expected one LLM record, got 0"):
        await run_benchmark([chosen], calls=1)


async def test_cli_writes_measured_report_and_usage_rows(monkeypatch, tmp_path, capsys):
    """Fails if CLI measurements never reach a JSON artifact or lose their trace rows/settings."""
    import json
    from contextlib import asynccontextmanager

    from receptionist.voice import cli

    chosen, _ = target()

    @asynccontextmanager
    async def injected(*args, **kwargs):
        yield (chosen,)

    monkeypatch.setattr(cli, "benchmark_targets", injected)
    monkeypatch.setattr(cli, "RUN_REPORT_DIRECTORY", tmp_path)
    assert await cli.benchmark_responder("anthropic", 2, 150, 1) == 0
    [path] = list(tmp_path.glob("responder-*.json"))
    report = json.loads(path.read_text())
    assert report["has_errors"] is False
    assert len(report["results"][0]["samples"]) == 3
    assert report["results"][0]["request"]["max_output_tokens"] == 150
    assert "budget 300-800" in capsys.readouterr().out


def test_unavailability_cannot_hide_an_earlier_error():
    """Fails if access revocation late in a run masks an earlier failed measurement."""
    rows = [sample(400, warmup=True), sample(500), sample(600)]
    rows[1] = rows[1].model_copy(update={"outcome": "error", "detail": "ModelError"})
    rows[2] = rows[2].model_copy(update={"outcome": "unavailable", "detail": "access denied"})
    result = summarize("anthropic", "claude-haiku-4-5", "production", True, rows, REQUEST)
    assert result.status == "error"
    assert result.p50_ms is None
    assert result.successful_samples == 0


async def test_failed_report_write_leaves_no_published_or_partial_artifact(monkeypatch, tmp_path):
    """Fails if a disk write error leaves truncated JSON under a final report name or
    leaks a temp file."""
    from contextlib import asynccontextmanager
    from pathlib import Path

    from receptionist.voice import cli

    chosen, _ = target()

    @asynccontextmanager
    async def injected(*args, **kwargs):
        yield (chosen,)

    original = Path.write_text

    def broken(path, text, *args, **kwargs):
        original(path, text[:30], *args, **kwargs)
        raise OSError("simulated report write failure")

    monkeypatch.setattr(cli, "benchmark_targets", injected)
    monkeypatch.setattr(cli, "RUN_REPORT_DIRECTORY", tmp_path)
    monkeypatch.setattr(Path, "write_text", broken)
    with pytest.raises(OSError, match="simulated report write failure"):
        await cli.benchmark_responder("anthropic", 1, 150, 1)
    assert list(tmp_path.iterdir()) == []
