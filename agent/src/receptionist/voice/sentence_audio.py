"""Synthesize a model sentence ahead of authorization and release only exact approved text."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

import structlog
from livekit import rtc
from livekit.agents.tts import TTS
from livekit.agents.types import APIConnectOptions

_log = structlog.get_logger()


@dataclass
class PreparedSentence:
    text: str
    frames: asyncio.Queue[rtc.AudioFrame | Exception | None]
    task: asyncio.Task[None]

    async def audio(self) -> AsyncGenerator[rtc.AudioFrame]:
        while (item := await self.frames.get()) is not None:
            if isinstance(item, Exception):
                raise item
            yield item


class SentenceAudio:
    def __init__(self, tts: TTS[Any]) -> None:
        self._tts = tts
        self._pending: PreparedSentence | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def prepare(self, sentence: str) -> None:
        if not sentence or len(sentence) > 500:
            return
        self.discard()
        frames: asyncio.Queue[rtc.AudioFrame | Exception | None] = asyncio.Queue()
        task = asyncio.create_task(self._synthesize(sentence, frames))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self._pending = PreparedSentence(sentence, frames, task)

    def discard(self) -> None:
        pending, self._pending = self._pending, None
        if pending is not None:
            pending.task.cancel()

    def claim(self, sentence: str) -> PreparedSentence | None:
        pending = self._pending
        if pending is None:
            return None
        if pending.text != sentence:
            self.discard()
            return None
        self._pending = None
        return pending

    async def aclose(self) -> None:
        self.discard()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _synthesize(
        self, sentence: str, frames: asyncio.Queue[rtc.AudioFrame | Exception | None]
    ) -> None:
        try:
            async with self._tts.stream(conn_options=APIConnectOptions(max_retry=0)) as stream:
                stream.push_text(sentence)
                stream.end_input()
                async for packet in stream:
                    frames.put_nowait(packet.frame)
        except Exception as error:
            _log.info("sentence_prefetch_failed", error_type=type(error).__name__)
            frames.put_nowait(error)
        finally:
            frames.put_nowait(None)
