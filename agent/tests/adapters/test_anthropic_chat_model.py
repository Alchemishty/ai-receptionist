import asyncio
import contextlib
from datetime import UTC, datetime
from typing import cast

import anthropic
import pytest
import structlog
from anthropic import Omit, omit
from pydantic import BaseModel

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel, capabilities_of
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.brain.ports.call_context import bind_call, current_write_sink
from receptionist.brain.ports.call_runtime import LlmCallRecorded, WriteItem
from receptionist.brain.ports.models import (
    FIRST_TOKEN_DEADLINE,
    ChatMessage,
    InvalidModelOutput,
    ModelError,
    ModelRefusal,
    ModelRole,
    ModelTimeout,
    StructuredRequest,
    TextRequest,
)
from receptionist.brain.ports.storage import EntryPoint, LlmCallRecord, NewCall
from receptionist.core.ids import CallId
from tests.adapters.sdk_double import ParsedResponse, SdkDouble
from tests.core.factories import caller_file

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
REQUIRED_LOG_FIELDS = {
    "role",
    "model",
    "prompt_version",
    "latency_ms",
    "tokens_in",
    "tokens_out",
    "cache_read_tokens",
    "stop_reason",
    "result",
    "fallback_used",
}
_ = caller_file


class Verdict(BaseModel):
    label: str


def _model(sdk: SdkDouble, calls: InMemoryCallStore | None = None) -> AnthropicChatModel:
    return AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, sdk), MODELS, calls or InMemoryCallStore()
    )


def _structured(
    role: ModelRole = ModelRole.SCREENER, timeout: float = 4
) -> StructuredRequest[Verdict]:
    return StructuredRequest(role, "system", "user text", Verdict, timeout, "extract_claims_v1")


def _text() -> TextRequest:
    return TextRequest(
        ModelRole.RESPONDER,
        "persona",
        (ChatMessage("user", "hello"),),
        "Goal: learn_purpose",
        150,
        "responder_v1",
    )


async def test_structured_call_returns_validated_model_and_logs_once() -> None:
    """Fails if a structured call returns unvalidated output or logs anything but one record."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="delivery"))
    with structlog.testing.capture_logs() as logs:
        result = await _model(sdk).structured(_structured())
    assert result == Verdict(label="delivery")
    records = [r for r in logs if r["event"] == "llm_call"]
    assert len(records) == 1
    assert records[0].keys() >= REQUIRED_LOG_FIELDS
    assert records[0]["result"] == "ok" and records[0]["model"] == "claude-haiku-5-5"
    assert "user text" not in str(records[0])


async def test_haiku_structured_call_disables_thinking_at_low_effort() -> None:
    """Fails if screener calls think (slow) or send unsupported sampling parameters."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    await _model(sdk).structured(_structured())
    call = sdk.calls[0]
    assert call["thinking"] == {"type": "disabled"}
    assert call["output_config"] == {"effort": "low"}
    assert call["output_format"] is Verdict
    assert "temperature" not in call


async def test_sonnet_calls_use_server_side_fallback() -> None:
    """Fails if Sonnet roles can be stopped by a refusal with no fallback model."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"), model="claude-sonnet-5-5")
    await _model(sdk).structured(_structured(ModelRole.POST_CALL, 60))
    call = sdk.calls[0]
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"


async def test_responder_stream_sends_directive_as_system_message_after_user() -> None:
    """Fails if the per-turn directive is put in the cached prefix (breaking the cache)."""
    sdk = SdkDouble()
    chunks = [c async for c in _model(sdk).stream_text(_text())]
    assert chunks == ["Hello", " there."]
    call = sdk.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["system"] == [
        {"type": "text", "text": "persona", "cache_control": {"type": "ephemeral"}}
    ]
    assert call["messages"] == [
        {"role": "user", "content": "hello"},
        {"role": "system", "content": "Goal: learn_purpose"},
    ]
    assert call["thinking"] == {"type": "disabled"}


def _haiku_45_model(sdk: SdkDouble) -> AnthropicChatModel:
    return AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, sdk),
        {**MODELS, ModelRole.RESPONDER: "claude-haiku-4-5", ModelRole.SCREENER: "claude-haiku-4-5"},
        InMemoryCallStore(),
    )


async def test_haiku_45_request_has_no_effort_and_no_system_message() -> None:
    """Fails if a Haiku 4.5 Responder request sends output_config.effort or a mid-conversation
    system message (the live API rejects both with HTTP 400), or if the directive leaves
    system[1] or system[0] loses its cache_control."""
    sdk = SdkDouble()
    _ = [c async for c in _haiku_45_model(sdk).stream_text(_text())]
    call = sdk.calls[0]
    assert call["model"] == "claude-haiku-4-5"
    assert isinstance(call.get("output_config", omit), Omit)  # the SDK drops Omit
    assert call["thinking"] == {"type": "disabled"}
    assert call["messages"] == [{"role": "user", "content": "hello"}]
    assert call["system"] == [
        {"type": "text", "text": "persona", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "Goal: learn_purpose"},
    ]


async def test_haiku_45_structured_call_has_no_effort() -> None:
    """Fails if the structured Haiku path sends effort to a model that rejects it."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    await _haiku_45_model(sdk).structured(_structured())
    call = sdk.calls[0]
    assert isinstance(call.get("output_config", omit), Omit)  # the SDK drops Omit
    assert call["thinking"] == {"type": "disabled"}


async def test_haiku_45_trace_still_records_the_directive() -> None:
    """Fails if moving the directive out of messages drops it from the stored call record."""
    calls = InMemoryCallStore()
    call_id = CallId("call-b")
    await calls.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    model = AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, SdkDouble()),
        {**MODELS, ModelRole.RESPONDER: "claude-haiku-4-5"},
        calls,
    )
    with bind_call(call_id, "v1"):
        _ = [c async for c in model.stream_text(_text())]
    await model.flush()
    [record] = (await calls.load_for_post_call(call_id)).llm_calls
    assert record.messages[-1] == {"role": "system", "content": "Goal: learn_purpose"}


async def test_haiku_55_request_unchanged() -> None:
    """Fails if the capability branch alters the Haiku 5.5 request: effort low, the directive as
    a trailing system message, a single cached system block."""
    sdk = SdkDouble()
    _ = [c async for c in _model(sdk).stream_text(_text())]
    call = sdk.calls[0]
    assert call["output_config"] == {"effort": "low"}
    assert call["system"] == [
        {"type": "text", "text": "persona", "cache_control": {"type": "ephemeral"}}
    ]
    assert call["messages"][-1] == {"role": "system", "content": "Goal: learn_purpose"}  # type: ignore[index]  # call is a loose kwargs mapping


def test_capabilities_by_model() -> None:
    """Fails if a model's capabilities drift from what the live API accepted on 2026-11-16."""
    assert not capabilities_of("claude-haiku-4-5").supports_effort
    assert not capabilities_of("claude-haiku-4-5-20251001").supports_system_messages
    assert capabilities_of("claude-haiku-5-5").supports_effort
    assert capabilities_of("claude-sonnet-5-5").supports_system_messages


def test_constructor_rejects_unknown_configured_model() -> None:
    """Fails if a misconfigured model id is only discovered mid-call (a bare ValueError on the
    speaking path with no llm_calls row) instead of at startup, naming the model."""
    with pytest.raises(ValueError, match="claude-mystery-9"):
        AnthropicChatModel(
            cast(anthropic.AsyncAnthropic, SdkDouble()),
            {**MODELS, ModelRole.RESPONDER: "claude-mystery-9"},
            InMemoryCallStore(),
        )


def test_unknown_model_capabilities_raise_naming_model() -> None:
    """Fails if an unrecognised model id is guessed at instead of failing loudly."""
    with pytest.raises(ValueError, match="claude-mystery-9"):
        capabilities_of("claude-mystery-9")


async def test_successful_call_recorded_with_input_and_output() -> None:
    """Fails if a structured call's prompt and output aren't stored for the trace reader."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    calls = InMemoryCallStore()
    call_id = CallId("call-a")
    await calls.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    model = _model(sdk, calls)
    with bind_call(call_id, "v1"):
        await model.structured(_structured())
    await model.flush()
    [record] = (await calls.load_for_post_call(call_id)).llm_calls
    assert (record.role, record.result, record.system_text) == ("screener", "ok", "system")
    assert record.messages == ({"role": "user", "content": "user text"},)
    assert record.output == {"label": "x"}
    assert (record.tokens_in, record.cache_read_tokens, record.config_version) == (100, 80, "v1")


async def test_stream_records_spoken_output_and_first_token_ms() -> None:
    """Fails if the Responder's reply and its time to first token aren't traced, both in the
    stored llm_call row and in the log record used for latency analysis."""
    calls = InMemoryCallStore()
    call_id = CallId("call-a")
    await calls.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    model = _model(SdkDouble(), calls)
    with structlog.testing.capture_logs() as logs, bind_call(call_id, "v1"):
        _ = [c async for c in model.stream_text(_text())]
    await model.flush()
    [record] = (await calls.load_for_post_call(call_id)).llm_calls
    assert record.output == "Hello there."
    assert isinstance(record.first_token_ms, int)
    assert record.messages[-1] == {"role": "system", "content": "Goal: learn_purpose"}
    [log_record] = [r for r in logs if r["event"] == "llm_call"]
    assert isinstance(log_record["first_token_ms"], int) and log_record["result"] == "ok"


class _SlowUsage(InMemoryCallStore):
    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail

    async def append_llm_call(self, call_id, record):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
        import asyncio

        await asyncio.sleep(0.5)
        if self.fail:
            raise ConnectionError("db down")


async def test_usage_write_never_delays_end_of_stream() -> None:
    """Fails if a slow usage write sits between the last token and the last sentence (I2)."""
    import time
    from datetime import UTC, datetime

    store = _SlowUsage()
    call_id = CallId("call-a")
    await store.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    started = time.monotonic()
    with bind_call(call_id, "v1"):
        chunks = [c async for c in _model(SdkDouble(), store).stream_text(_text())]
    assert chunks == ["Hello", " there."]
    assert time.monotonic() - started < 0.2


async def test_usage_write_failure_does_not_fail_reply() -> None:
    """Fails if a failed usage write throws away a finished reply (I2)."""
    from datetime import UTC, datetime

    store = _SlowUsage(fail=True)
    call_id = CallId("call-a")
    await store.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    with structlog.testing.capture_logs() as logs, bind_call(call_id, "v1"):
        chunks = [c async for c in _model(SdkDouble(), store).stream_text(_text())]
    assert chunks == ["Hello", " there."]
    assert [r["result"] for r in logs if r["event"] == "llm_call"] == ["ok"]


async def test_response_without_usage_is_an_error() -> None:
    """Fails if a response missing usage is silently counted as zero tokens (null safety)."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"), usage=None)  # type: ignore[arg-type]  # simulates a response missing usage, which the type forbids
    with structlog.testing.capture_logs() as logs, pytest.raises(ModelError, match="usage"):
        await _model(sdk).structured(_structured())
    assert [r["result"] for r in logs if r["event"] == "llm_call"] == ["error"]


async def test_log_record_carries_call_turn_and_config() -> None:
    """Fails if an llm_call record can't be tied to its call, turn and config version."""
    from datetime import UTC, datetime

    from receptionist.brain.ports.call_context import bind_turn

    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    calls = InMemoryCallStore()
    call_id = CallId("call-a")
    await calls.create(
        NewCall(call_id, None, "anon", None, "v7", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    processors = [structlog.contextvars.merge_contextvars]
    with (
        structlog.testing.capture_logs(processors=processors) as logs,
        bind_call(call_id, "v7"),
        bind_turn(3),
    ):
        await _model(sdk, calls).structured(_structured())
    record = next(r for r in logs if r["event"] == "llm_call")
    assert (record["call_id"], record["turn_index"], record["config_version"]) == (call_id, 3, "v7")


async def _rows_and_logs(sdk: SdkDouble, run):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
    calls = InMemoryCallStore()
    call_id = CallId("call-a")
    await calls.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    model = _model(sdk, calls)
    with structlog.testing.capture_logs() as logs, bind_call(call_id, "v1"):
        outcome = await run(model)
    await model.flush()
    rows = (await calls.load_for_post_call(call_id)).llm_calls
    return (
        outcome,
        rows,
        [r["result"] for r in logs if r["event"] == "llm_call"],
    )


def _slow(sdk: SdkDouble) -> None:
    sdk.delay_seconds = 0.2


@pytest.mark.parametrize(
    ("setup", "timeout_seconds", "expected_result", "expected_error"),
    [
        (
            lambda s: setattr(s, "parse_response", ParsedResponse(None, stop_reason="refusal")),
            4,
            "refusal",
            ModelRefusal,
        ),
        (
            lambda s: setattr(s, "parse_response", ParsedResponse(None, stop_reason="max_tokens")),
            4,
            "invalid_output",
            InvalidModelOutput,
        ),
        (lambda s: setattr(s, "parse_error", RuntimeError("sdk bug")), 4, "error", ModelError),
        (_slow, 0.05, "timeout", ModelTimeout),
    ],
    ids=["refusal", "invalid_output", "unexpected_error", "timeout"],
)
async def test_every_failed_structured_call_writes_one_row_and_log(  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
    setup, timeout_seconds, expected_result, expected_error
) -> None:
    """Fails if any failure path loses the record of a billed call or of what was asked
    (I1), stores an output for it, raises the wrong error (a refusal treated as an empty
    answer, an SDK bug escaping as a raw exception), or lets a slow call block past its
    role's budget."""
    sdk = SdkDouble()
    setup(sdk)

    async def run(model: AnthropicChatModel) -> object:
        try:
            return await model.structured(_structured(timeout=timeout_seconds))
        except Exception as error:
            return error

    outcome, rows, logs = await _rows_and_logs(sdk, run)
    assert type(outcome) is expected_error
    assert [(r.result, r.output) for r in rows] == [(expected_result, None)]
    assert rows[0].messages == ({"role": "user", "content": "user text"},)
    assert logs == [expected_result]


async def test_cancelled_structured_call_writes_cancelled_row() -> None:
    """Fails if a screener call cancelled by a hang-up vanishes from the trace (I1)."""
    import asyncio

    sdk = SdkDouble()
    sdk.delay_seconds = 1.0

    async def run(model: AnthropicChatModel) -> object:
        task = asyncio.ensure_future(model.structured(_structured()))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return None

    _, rows, logs = await _rows_and_logs(sdk, run)
    assert [r.result for r in rows] == ["cancelled"] and logs == ["cancelled"]


async def test_record_write_failure_logs_no_call_content() -> None:
    """Fails if a storage error message quoting the prompt leaks transcript text into logs (M7)."""

    class Leaky(InMemoryCallStore):
        async def append_llm_call(self, call_id, record):  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
            raise ValueError("invalid input for query argument $8: 'Caller: my OTP is 4821'")

    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    model = _model(sdk, Leaky())
    with structlog.testing.capture_logs() as logs:
        await model.structured(_structured())
        await model.flush()
    failures = [r for r in logs if r["event"] == "llm_call_write_failed"]
    assert failures and "4821" not in str(failures) and failures[0]["error_type"] == "ValueError"


async def test_each_llm_call_gets_its_own_record_id() -> None:
    """Fails if the adapter reuses one llm_call_id across calls: the store keeps the first row
    per id, so every later call's prompt, output and tokens would silently vanish."""
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    calls = InMemoryCallStore()
    call_id = CallId("call-a")
    await calls.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    model = _model(sdk, calls)
    with bind_call(call_id, "v1"):
        await model.structured(_structured())
        await model.structured(_structured())
    await model.flush()
    records = (await calls.load_for_post_call(call_id)).llm_calls
    assert len(records) == 2
    assert len({r.llm_call_id for r in records}) == 2
    assert all(len(r.llm_call_id) == 32 for r in records)


async def _open_call(calls: InMemoryCallStore) -> CallId:
    call_id = CallId("call-a")
    await calls.create(
        NewCall(call_id, None, "anon", None, "v1", datetime.now(UTC), entry_point=EntryPoint.TEXT)
    )
    return call_id


async def _cancel_before_first_token(message: str | None) -> LlmCallRecord:
    calls = InMemoryCallStore()
    call_id = await _open_call(calls)
    sdk = SdkDouble()
    sdk.delay_seconds = 5
    model = _model(sdk, calls)
    with bind_call(call_id, "v1"):
        stream = model.stream_text(_text())
        first = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0.02)
        first.cancel(message)
        with contextlib.suppress(asyncio.CancelledError):
            await first
        await stream.aclose()
    await model.flush()
    [record] = (await calls.load_for_post_call(call_id)).llm_calls
    return record


async def test_first_token_deadline_logged_as_timeout() -> None:
    """Fails if a stream stopped for a missed first-token deadline is stored as `cancelled`,
    so the trace reader can't tell a slow model from a caller barge-in (design §7.6)."""
    with structlog.testing.capture_logs() as logs:
        record = await _cancel_before_first_token(FIRST_TOKEN_DEADLINE)
    assert (record.result, record.first_token_ms) == ("timeout", None)
    assert [r["result"] for r in logs if r["event"] == "llm_call"] == ["timeout"]


async def test_plain_cancel_before_first_token_is_cancelled() -> None:
    """Fails if every early stop is called a timeout, hiding barge-ins in the latency data."""
    record = await _cancel_before_first_token(None)
    assert record.result == "cancelled"


async def test_stream_closed_mid_reply_is_cancelled_with_tokens_so_far() -> None:
    """Fails if a reply stopped mid-stream is stored as `error`, or with zero tokens, so
    post-call undercounts the cost of interrupted replies (design §7.6, M2 of Plan 1b)."""
    calls = InMemoryCallStore()
    call_id = await _open_call(calls)
    sdk = SdkDouble()
    sdk.chunk_gap_seconds = 5
    model = _model(sdk, calls)
    with bind_call(call_id, "v1"):
        stream = model.stream_text(_text())
        assert await anext(stream) == "Hello"
        await stream.aclose()
    await model.flush()
    [record] = (await calls.load_for_post_call(call_id)).llm_calls
    assert (record.result, record.output) == ("cancelled", "Hello")
    assert (record.tokens_in, record.tokens_out) == (100, 1)
    assert sdk.streams_closed == 1


class _ListSink:
    def __init__(self) -> None:
        self.items: list[WriteItem] = []

    def put(self, item: WriteItem) -> None:
        self.items.append(item)


async def test_records_go_to_the_bound_write_sink() -> None:
    """Fails if an LLM call inside a live call writes its row directly, outside the call's
    ordered write queue, so post-call can run before the row exists (D1)."""
    calls = InMemoryCallStore()
    call_id = await _open_call(calls)
    sink = _ListSink()
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    model = _model(sdk, calls)
    token = current_write_sink.set(sink)
    try:
        with bind_call(call_id, "v1"):
            _ = [c async for c in model.stream_text(_text())]
            await model.structured(_structured())
    finally:
        current_write_sink.reset(token)
    await model.flush()
    assert [type(i) for i in sink.items] == [LlmCallRecorded, LlmCallRecorded]
    recorded = [i.record for i in sink.items if isinstance(i, LlmCallRecorded)]
    assert [(r.role, r.result) for r in recorded] == [("responder", "ok"), ("screener", "ok")]
    assert (await calls.load_for_post_call(call_id)).llm_calls == ()


async def test_records_outside_a_call_keep_the_background_write() -> None:
    """Fails if an LLM call outside a call (imports, post-call) loses its row when no write
    sink is bound."""
    calls = InMemoryCallStore()
    sdk = SdkDouble()
    sdk.parse_response = ParsedResponse(Verdict(label="x"))
    model = _model(sdk, calls)
    await model.structured(_structured())
    await model.flush()
    assert [r.role for r in await calls.unattached_llm_calls(10)] == ["screener"]


def _bedrock_frames() -> bytes:
    """AWS event-stream envelope carrying the same Anthropic events as the port contract."""
    import base64
    import json
    import struct
    import zlib

    from tests.contracts.test_model_contracts import _sse

    def header(name, value):
        key, text = name.encode(), value.encode()
        return bytes([len(key)]) + key + b"\x07" + struct.pack(">H", len(text)) + text

    headers = (
        header(":event-type", "chunk")
        + header(":message-type", "event")
        + header(":content-type", "application/json")
    )
    frames = []
    for event in _sse(["Hello", " there."]).strip().split("\n\n"):
        raw = event.split("\ndata: ", 1)[1].encode()
        payload = json.dumps({"bytes": base64.b64encode(raw).decode()}).encode()
        prelude = struct.pack(">II", 16 + len(headers) + len(payload), len(headers))
        message = prelude + struct.pack(">I", zlib.crc32(prelude)) + headers + payload
        frames.append(message + struct.pack(">I", zlib.crc32(message)))
    return b"".join(frames)


async def test_chat_model_accepts_bedrock_client():
    """Fails if real Bedrock SDK routing/event decoding changes Haiku4.5 semantics or loses
    usage."""
    import json

    import httpx2

    model_id = "in.anthropic.claude-haiku-4-5-20251001-v1:0"
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.path == f"/model/{model_id}/invoke-with-response-stream"
        body = json.loads(request.content)
        assert body["thinking"] == {"type": "disabled"}
        assert "output_config" not in body
        assert all(message["role"] != "system" for message in body["messages"])
        assert body["max_tokens"] == 150
        assert request.headers["Authorization"] == "Bearer test-key"
        return httpx2.Response(
            200,
            content=_bedrock_frames(),
            headers={"content-type": "application/vnd.amazon.eventstream"},
        )

    records = InMemoryCallStore()
    async with anthropic.AsyncAnthropicBedrock(
        api_key="test-key",
        aws_region="ap-south-1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        model = AnthropicChatModel(client, {**MODELS, ModelRole.RESPONDER: model_id}, records)
        request = TextRequest(
            ModelRole.RESPONDER, "prefix", (ChatMessage("user", "Hi"),), "note", 150, "v1"
        )
        assert "".join([chunk async for chunk in model.stream_text(request)]) == "Hello there."
        await model.flush()
    [record] = await records.unattached_llm_calls(10)
    assert len(requests) == 1
    assert (record.model, record.result, record.tokens_in, record.tokens_out) == (
        model_id,
        "ok",
        10,
        5,
    )
    assert record.first_token_ms is not None


@pytest.mark.parametrize(
    "model_id",
    [
        "anthropic.claude-haiku-5-5",
        "global.anthropic.claude-haiku-5-5",
        "in.anthropic.claude-haiku-4-5-20251001-v1:0",
    ],
)
def test_bedrock_model_capabilities(model_id):
    """Fails if Bedrock's provider/profile prefixes hide the configured model family's
    capabilities."""
    assert capabilities_of(model_id).supports_effort == ("4-5" not in model_id)


@pytest.mark.parametrize("model_id", ["in.claude-haiku-4-5", "unknown.anthropic.claude-haiku-4-5"])
def test_unknown_bedrock_prefix_fails_loudly(model_id):
    """Fails if an unrecognised route prefix is guessed into a supported model family."""
    with pytest.raises(ValueError, match=model_id):
        capabilities_of(model_id)


async def test_responder_client_does_not_receive_structured_roles():
    """Fails if the optional streaming client receives screener or post-call requests."""
    direct, bedrock = SdkDouble(), SdkDouble()
    direct.parse_response = ParsedResponse(Verdict(label="direct"))
    records = InMemoryCallStore()
    # Each double implements the used SDK surface, not either complete generated client.
    model = AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, direct),
        {**MODELS, ModelRole.RESPONDER: "in.anthropic.claude-haiku-4-5-20251001-v1:0"},
        records,
        responder_client=cast(anthropic.AsyncAnthropicBedrock, bedrock),
    )
    assert await model.structured(_structured()) == Verdict(label="direct")
    assert await model.structured(_structured(ModelRole.POST_CALL)) == Verdict(label="direct")
    assert "".join([chunk async for chunk in model.stream_text(_text())]) == "Hello there."
    await model.flush()
    assert [call["model"] for call in direct.calls] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert [call["model"] for call in bedrock.calls] == [
        "in.anthropic.claude-haiku-4-5-20251001-v1:0"
    ]
    assert [row.result for row in await records.unattached_llm_calls(10)] == ["ok", "ok", "ok"]


async def test_bedrock_sonnet_structured_fails_before_unsupported_fallback_request():
    """Fails if a Bedrock-only adapter tries to send direct-only Sonnet fallback parameters."""
    async with anthropic.AsyncAnthropicBedrock(api_key="test", aws_region="ap-south-1") as client:
        records = InMemoryCallStore()
        model = AnthropicChatModel(client, MODELS, records)
        with pytest.raises(ModelError, match="Sonnet structured roles require the direct"):
            await model.structured(_structured(ModelRole.POST_CALL))
        await model.flush()
    [record] = await records.unattached_llm_calls(10)
    assert record.result == "error" and record.first_token_ms is None
