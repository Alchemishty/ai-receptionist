"""Language-model port. Spoken text streams; everything else is schema-validated output."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel

from receptionist.brain.ports.storage import LlmCallRecord
from receptionist.core.ids import CallId


class ModelRole(StrEnum):
    RESPONDER = "responder"
    SCREENER = "screener"
    POST_CALL = "post_call"
    RULE_PARSER = "rule_parser"
    TRANSLITERATION = "transliteration"
    ALIAS_SUGGESTER = "alias_suggester"
    SIMULATED_CALLER = "simulated_caller"  # evals only: plays the caller, never the brain
    EVAL_JUDGE = "eval_judge"  # scores a finished call's transcript


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["user", "assistant"]
    text: str


@dataclass(frozen=True)
class TextRequest:
    role: ModelRole
    system_prefix: str
    messages: tuple[ChatMessage, ...]
    directive_note: str
    max_output_tokens: int
    prompt_version: str


@dataclass(frozen=True)
class StructuredRequest[T: BaseModel]:
    role: ModelRole
    system: str
    user: str
    schema: type[T]
    timeout_seconds: float
    prompt_version: str
    max_output_tokens: int = 2048


class ModelFailure(Exception):
    result = "error"


class ModelTimeout(ModelFailure):
    result = "timeout"


class ModelRefusal(ModelFailure):
    result = "refusal"


class InvalidModelOutput(ModelFailure):
    result = "invalid_output"


class ModelError(ModelFailure):
    result = "error"


class ModelUnavailable(ModelError):
    """The configured model is inaccessible to this account (HTTP 403). No fallback route."""


FIRST_TOKEN_DEADLINE = "first_token_deadline"
"""The cancel message a consumer uses when it stops a stream for a missed first-token deadline
(`task.cancel(FIRST_TOKEN_DEADLINE)`). The adapter then records the call as `timeout`, not
`cancelled` (runtime design §7.6)."""


class ChatModel(Protocol):
    def stream_text(self, request: TextRequest) -> AsyncGenerator[str]:
        """Raises ModelFailure on failure. Closing or cancelling the stream records the call
        as `cancelled` with the tokens used so far, or `timeout` for FIRST_TOKEN_DEADLINE."""
        ...

    async def structured[T: BaseModel](self, request: StructuredRequest[T]) -> T: ...
    async def flush(self) -> None:
        """Wait for background trace writes (call before the process exits)."""
        ...


class LlmCallRecorder(Protocol):
    async def append_llm_call(self, call_id: CallId | None, record: LlmCallRecord) -> None: ...
