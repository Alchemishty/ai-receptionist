"""A stand-in for anthropic.AsyncAnthropic with just the surface the adapter uses."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from pydantic import BaseModel


@dataclass
class Usage:
    input_tokens: int = 100
    output_tokens: int = 20
    cache_read_input_tokens: int = 80


@dataclass
class ParsedResponse:
    parsed_output: BaseModel | None
    stop_reason: str = "end_turn"
    model: str = "claude-haiku-5-5"
    usage: Usage = field(default_factory=Usage)


@dataclass
class FinalMessage:
    stop_reason: str = "end_turn"
    model: str = "claude-haiku-5-5"
    usage: Usage = field(default_factory=Usage)


class _Stream:
    def __init__(
        self, owner: "SdkDouble", chunks: list[str], delay_seconds: float, final: FinalMessage
    ) -> None:
        self._owner = owner
        self._chunks = chunks
        self._delay = delay_seconds
        self._final = final
        self._yielded = 0

    async def __aenter__(self) -> "_Stream":
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._owner.streams_closed += 1

    @property
    def current_message_snapshot(self) -> FinalMessage:
        """Like the SDK: input tokens are known from message_start; output grows per chunk."""
        usage = Usage(self._final.usage.input_tokens, self._yielded, 0)
        return FinalMessage(stop_reason="", usage=usage)

    @property
    def text_stream(self) -> AsyncIterator[str]:
        async def generate() -> AsyncIterator[str]:
            await asyncio.sleep(self._delay)
            for chunk in self._chunks:
                self._yielded += 1
                yield chunk
                await asyncio.sleep(self._owner.chunk_gap_seconds)

        return generate()

    async def get_final_message(self) -> FinalMessage:
        return self._final


class _Messages:
    def __init__(self, owner: "SdkDouble") -> None:
        self._owner = owner

    async def parse(self, **kwargs: object) -> ParsedResponse:
        self._owner.calls.append(kwargs)
        await asyncio.sleep(self._owner.delay_seconds)
        if self._owner.parse_error is not None:
            raise self._owner.parse_error
        return self._owner.parse_response

    def stream(self, **kwargs: object) -> _Stream:
        self._owner.calls.append(kwargs)
        return _Stream(
            self._owner,
            self._owner.stream_chunks,
            self._owner.delay_seconds,
            self._owner.stream_final,
        )


class _Beta:
    def __init__(self, owner: "SdkDouble") -> None:
        self.messages = _Messages(owner)


class SdkDouble:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.delay_seconds = 0.0
        self.parse_error: BaseException | None = None
        self.parse_response = ParsedResponse(None)
        self.stream_chunks: list[str] = ["Hello", " there."]
        self.stream_final = FinalMessage()
        self.chunk_gap_seconds = 0.0
        self.streams_closed = 0
        self.messages = _Messages(self)
        self.beta = _Beta(self)
