"""ChatModel over the Anthropic API: timeouts, failure mapping, one log record and one stored
call record (input, output, usage) per call."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import anthropic
import structlog
from anthropic import Omit, omit
from anthropic.types import MessageParam, OutputConfigParam, TextBlockParam, ThinkingConfigParam
from pydantic import BaseModel, ValidationError

from receptionist.brain.ports.call_context import (
    current_call_id,
    current_config_version,
    current_write_sink,
)
from receptionist.brain.ports.call_runtime import LlmCallRecorded
from receptionist.brain.ports.models import (
    FIRST_TOKEN_DEADLINE,
    ChatMessage,
    InvalidModelOutput,
    LlmCallRecorder,
    ModelError,
    ModelFailure,
    ModelRefusal,
    ModelRole,
    ModelTimeout,
    ModelUnavailable,
    StructuredRequest,
    TextRequest,
)
from receptionist.brain.ports.storage import LlmCallRecord
from receptionist.core.ids import CallId

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_log = structlog.get_logger()


@dataclass(frozen=True)
class ModelCapabilities:
    """What a model's API accepts (verified against the live API, 2026-11-16)."""

    supports_effort: bool
    supports_system_messages: bool


def capabilities_of(model: str) -> ModelCapabilities:
    """Fails loudly on an unknown model id: guessing would send a request the API rejects."""
    # Bedrock inference profiles preserve the provider's model family after this prefix.
    family = _model_family(model)
    if family.startswith("claude-haiku-4-5"):
        return ModelCapabilities(supports_effort=False, supports_system_messages=False)
    if family.startswith(("claude-haiku-5-5", "claude-sonnet-5-5")):
        return ModelCapabilities(supports_effort=True, supports_system_messages=True)
    raise ValueError(f"unknown model {model!r}: add its capabilities to capabilities_of")


def _model_family(model: str) -> str:
    for prefix in ("in.anthropic.", "global.anthropic.", "anthropic."):
        if model.startswith(prefix):
            return model.removeprefix(prefix)
    return model


def _effort(model: str, level: Literal["low", "medium"]) -> OutputConfigParam | Omit:
    return {"effort": level} if capabilities_of(model).supports_effort else omit


@dataclass
class _CallLog:
    role: ModelRole
    model: str
    prompt_version: str
    system_text: str
    messages: tuple[Mapping[str, str], ...]
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started: float = field(default_factory=time.monotonic)
    first_token_ms: int | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    stop_reason: str | None = None
    fallback_used: bool = False

    def take_usage(self, response: object) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            raise ModelError(f"{self.role} response had no usage; cannot account for the call")
        self.tokens_in = int(usage.input_tokens)
        self.tokens_out = int(usage.output_tokens)
        # The API reports null when nothing was read from the cache: that is zero, not unknown.
        self.cache_read_tokens = int(getattr(usage, "cache_read_input_tokens", None) or 0)
        self.stop_reason = getattr(response, "stop_reason", None)
        iterations = getattr(usage, "iterations", None) or []
        self.fallback_used = any(getattr(i, "type", "") == "fallback_message" for i in iterations)

    def take_partial_usage(self, stream: object) -> None:
        """Tokens used so far by a stream stopped before its final message. Input tokens are
        known from message_start; before that the SDK has no snapshot and counts stay 0."""
        try:
            snapshot = getattr(stream, "current_message_snapshot", None)
        except AssertionError:  # the SDK asserts when no message_start has arrived yet
            return
        usage = getattr(snapshot, "usage", None)
        if usage is None:
            return
        self.tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
        self.tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
        self.cache_read_tokens = int(getattr(usage, "cache_read_input_tokens", None) or 0)

    def finish(self, result: str, output: Mapping[str, object] | str | None) -> LlmCallRecord:
        latency_ms = int((time.monotonic() - self.started) * 1000)
        _log.info(
            "llm_call",
            role=self.role.value,
            model=self.model,
            prompt_version=self.prompt_version,
            latency_ms=latency_ms,
            first_token_ms=self.first_token_ms,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            cache_read_tokens=self.cache_read_tokens,
            stop_reason=self.stop_reason,
            result=result,
            fallback_used=self.fallback_used,
        )
        return LlmCallRecord(
            uuid.uuid4().hex,  # fixed here, so every retry of the write carries the same id
            self.role.value,
            self.model,
            self.prompt_version,
            current_config_version.get(),
            self.system_text,
            self.messages,
            output,
            result,
            self.stop_reason,
            latency_ms,
            self.first_token_ms,
            self.tokens_in,
            self.tokens_out,
            self.cache_read_tokens,
            self.fallback_used,
            self.started_at,
        )


def _message(message: ChatMessage) -> MessageParam:
    if message.role == "user":
        return {"role": "user", "content": message.text}
    return {"role": "assistant", "content": message.text}


class AnthropicChatModel:
    def __init__(
        self,
        client: anthropic.AsyncAnthropic | anthropic.AsyncAnthropicBedrock,
        models: Mapping[ModelRole, str],
        recorder: LlmCallRecorder,
        *,
        responder_client: anthropic.AsyncAnthropicBedrock | None = None,
        cache_prefix: bool = True,
    ) -> None:
        missing = set(ModelRole) - set(models)
        if missing:
            raise ValueError(f"no model configured for roles {sorted(missing)}")
        for model in models.values():
            capabilities_of(model)  # a bad model id fails at startup, not mid-call
        self._client = client
        self._responder_client = responder_client or client
        self._cache_prefix = cache_prefix
        self._models = dict(models)
        self._recorder = recorder
        self._pending_writes: set[asyncio.Task[None]] = set()

    @staticmethod
    def _is_haiku(model: str) -> bool:
        return _model_family(model).startswith("claude-haiku")

    def _thinking(self, model: str) -> ThinkingConfigParam | Omit:
        # Haiku sits on the call path: no thinking, low effort. Sonnet keeps adaptive thinking.
        return {"type": "disabled"} if self._is_haiku(model) else omit

    def _record(self, record: LlmCallRecord) -> None:
        """Tracing is bookkeeping: it never delays or fails the call it describes. Inside a call
        the row goes into the call's ordered write queue; outside one it's written here."""
        sink = current_write_sink.get()
        if sink is not None:
            sink.put(LlmCallRecorded(record))
            return
        task = asyncio.ensure_future(self._write(current_call_id.get(), record))
        self._pending_writes.add(task)
        task.add_done_callback(self._pending_writes.discard)

    async def _write(self, call_id: CallId | None, record: LlmCallRecord) -> None:
        try:
            await self._recorder.append_llm_call(call_id, record)
        except Exception as error:  # Bookkeeping failure: log and drop.
            # Error type only: storage errors can quote the prompt or transcript.
            _log.warning("llm_call_write_failed", error_type=type(error).__name__)

    async def flush(self) -> None:
        """Wait for pending trace writes (shutdown and tests)."""
        if self._pending_writes:
            await asyncio.gather(*self._pending_writes, return_exceptions=True)

    async def _parse[T: BaseModel](self, model: str, request: StructuredRequest[T]) -> object:
        messages: list[MessageParam] = [{"role": "user", "content": request.user}]
        if self._is_haiku(model):
            return await self._client.messages.parse(
                model=model,
                max_tokens=request.max_output_tokens,
                system=request.system,
                messages=messages,
                output_format=request.schema,
                thinking={"type": "disabled"},
                output_config=_effort(model, "low"),
            )
        if isinstance(self._client, anthropic.AsyncAnthropicBedrock):
            raise ModelError(
                "Sonnet structured roles require the direct Anthropic client for fallback"
            )
        return await self._client.beta.messages.parse(
            model=model,
            max_tokens=request.max_output_tokens,
            system=request.system,
            messages=[{"role": "user", "content": request.user}],
            output_format=request.schema,
            output_config={"effort": "medium"},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )

    async def structured[T: BaseModel](self, request: StructuredRequest[T]) -> T:
        """Every path (success, failure, cancellation) writes one log record and one row."""
        model = self._models[request.role]
        log = _CallLog(
            request.role,
            model,
            request.prompt_version,
            request.system,
            ({"role": "user", "content": request.user},),
        )
        result = "error"
        output: Mapping[str, object] | None = None
        try:
            parsed = await self._structured(model, request, log)
            output = parsed.model_dump(mode="json")
            result = "ok"
            return parsed
        except ModelFailure as failure:
            result = failure.result
            raise
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except Exception as error:  # Anything unexpected from the SDK is a model error.
            raise ModelError(f"{request.role} call failed: {type(error).__name__}") from error
        finally:
            self._record(log.finish(result, output))

    async def _structured[T: BaseModel](
        self, model: str, request: StructuredRequest[T], log: _CallLog
    ) -> T:
        try:
            async with asyncio.timeout(request.timeout_seconds):
                response = await self._parse(model, request)
        except TimeoutError as error:
            raise ModelTimeout(f"{request.role} exceeded {request.timeout_seconds}s") from error
        except ValidationError as error:
            raise InvalidModelOutput(
                f"{request.role} output did not validate as {request.schema.__name__}"
            ) from error
        except anthropic.APIError as error:
            raise ModelError(f"{request.role} call failed: {error}") from error
        log.take_usage(response)
        if log.stop_reason == "refusal":
            raise ModelRefusal(f"{request.role} request was refused")
        parsed = getattr(response, "parsed_output", None)
        if log.stop_reason == "max_tokens" or not isinstance(parsed, request.schema):
            raise InvalidModelOutput(
                f"{request.role} output did not validate as {request.schema.__name__}"
            )
        return parsed

    async def stream_text(self, request: TextRequest) -> AsyncGenerator[str]:
        model = self._models[request.role]
        messages: list[MessageParam] = [_message(m) for m in request.messages]
        prefix: TextBlockParam = {"type": "text", "text": request.system_prefix}
        if self._cache_prefix:
            prefix["cache_control"] = {"type": "ephemeral"}
        system: list[TextBlockParam] = [prefix]
        if capabilities_of(model).supports_system_messages:
            messages.append({"role": "system", "content": request.directive_note})
        else:
            # Not cached: the directive changes every turn, the prefix before it stays valid.
            system.append({"type": "text", "text": request.directive_note})
        log = _CallLog(
            request.role,
            model,
            request.prompt_version,
            request.system_prefix,
            (
                *({"role": m.role, "content": m.text} for m in request.messages),
                {"role": "system", "content": request.directive_note},
            ),
        )
        result = "error"
        spoken: list[str] = []
        stream: object = None
        try:
            async with self._responder_client.messages.stream(
                model=model,
                max_tokens=request.max_output_tokens,
                system=system,
                messages=messages,
                thinking=self._thinking(model),
                output_config=_effort(model, "low" if self._is_haiku(model) else "medium"),
            ) as sdk_stream:
                stream = sdk_stream
                async for text in sdk_stream.text_stream:
                    if log.first_token_ms is None:
                        log.first_token_ms = int((time.monotonic() - log.started) * 1000)
                    spoken.append(text)
                    yield text
                final = await sdk_stream.get_final_message()
            log.take_usage(final)
            if log.stop_reason == "refusal":
                result = "refusal"
                raise ModelRefusal("responder request was refused")
            result = "ok"
        except anthropic.PermissionDeniedError as error:
            raise ModelUnavailable(
                f"model {model} unavailable: access denied (HTTP 403)"
            ) from error
        except anthropic.APIError as error:
            raise ModelError(f"responder call failed: {error}") from error
        except asyncio.CancelledError as cancel:
            missed_deadline = cancel.args == (FIRST_TOKEN_DEADLINE,)
            result = "timeout" if missed_deadline and log.first_token_ms is None else "cancelled"
            log.take_partial_usage(stream)
            raise
        except GeneratorExit:  # the consumer closed the stream early (barge-in, time limit)
            result = "cancelled"
            log.take_partial_usage(stream)
            raise
        finally:
            self._record(log.finish(result, "".join(spoken) or None))
