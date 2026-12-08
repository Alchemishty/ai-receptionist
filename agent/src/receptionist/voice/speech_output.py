"""Sentence playout on LiveKit; the runtime owns speech decisions and interruption.

Only completed sentences return successfully. Cancellation keeps the handle available for
SpeechSupervisor's stop() cleanup, so buffered audio cannot outlive a stopped utterance.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import structlog
from livekit import rtc
from livekit.agents import AgentSession, CloseEvent, ErrorEvent
from livekit.agents.tts import TTSError
from livekit.agents.voice.io import PlaybackStartedEvent
from livekit.agents.voice.speech_handle import SpeechHandle

from receptionist.voice.sentence_audio import SentenceAudio

_log = structlog.get_logger()


class SpeechPlaybackError(RuntimeError):
    """A sentence could not finish playing; the message identifies its utterance."""


@dataclass
class _Playback:
    handle: SpeechHandle
    stopped: bool = False


class LiveKitSpeechOutput:
    def __init__(
        self,
        session: AgentSession[None],
        *,
        prefetched_audio: SentenceAudio | None = None,
        on_first_audio: Callable[[str, int], None] | None = None,
        monotonic_seconds: Callable[[], float] = time.monotonic,
    ) -> None:
        self._monotonic_seconds = monotonic_seconds
        self._session = session
        self._prefetched_audio = prefetched_audio
        self._on_first_audio = on_first_audio
        self._current: _Playback | None = None

    async def speak(self, utterance_id: str, sentence: str) -> None:
        if self._current is not None:
            raise SpeechPlaybackError(
                f"utterance {utterance_id}: previous playback is still active"
            )
        audio_output = self._session.output.audio
        if audio_output is None:
            raise SpeechPlaybackError(f"utterance {utterance_id}: session audio output is missing")
        rendered = sentence
        error: TTSError | None = None
        closed = False
        first_audio_seen = False
        started_at_seconds = self._monotonic_seconds()

        def on_error(event: ErrorEvent) -> None:
            nonlocal error
            # say() is serialized by the supervisor. STT failures are unrelated to playout.
            if isinstance(event.error, TTSError) and not event.error.recoverable:
                error = event.error

        def on_close(event: CloseEvent) -> None:
            nonlocal closed
            closed = True

        def on_playback_started(event: PlaybackStartedEvent) -> None:
            nonlocal first_audio_seen
            if first_audio_seen:
                return
            first_audio_seen = True
            if self._on_first_audio is not None:
                self._on_first_audio(
                    utterance_id, int((self._monotonic_seconds() - started_at_seconds) * 1000)
                )

        session = self._session
        session.on("error", on_error)
        session.on("close", on_close)
        audio_output.on("playback_started", on_playback_started)
        playback: _Playback | None = None
        cancelled = False
        prepared = None
        try:
            prepared = self._prefetched_audio.claim(sentence) if self._prefetched_audio else None
            if prepared is not None:
                audio = prepared.audio()
                try:
                    first = await anext(audio, None)
                except Exception:
                    first = None
                if first is not None:
                    _log.info("sentence_prefetch_used", utterance_id=utterance_id)

                    async def frames(head: rtc.AudioFrame) -> AsyncIterator[rtc.AudioFrame]:
                        yield head
                        async for frame in audio:
                            yield frame

                    playback = _Playback(
                        session.say(
                            rendered,
                            audio=frames(first),
                            allow_interruptions=False,
                            add_to_chat_ctx=False,
                        )
                    )
            if playback is None:
                playback = _Playback(
                    session.say(rendered, allow_interruptions=False, add_to_chat_ctx=False)
                )
            self._current = playback
            await playback.handle.wait_for_playout()
            if closed:
                raise SpeechPlaybackError(
                    f"utterance {utterance_id}: session closed during playback"
                )
            handle_error = playback.handle.exception()
            if handle_error is not None or error is not None:
                raise SpeechPlaybackError(f"utterance {utterance_id}: TTS playback failed")
            if playback.stopped:
                # A partial sentence must never return successfully, even for a direct stop.
                raise asyncio.CancelledError
            if playback.handle.interrupted:
                raise SpeechPlaybackError(
                    f"utterance {utterance_id}: playback interrupted externally"
                )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except SpeechPlaybackError:
            raise
        except Exception as exc:
            raise SpeechPlaybackError(
                f"utterance {utterance_id}: session.say/playout failed ({type(exc).__name__})"
            ) from exc
        finally:
            if prepared is not None:
                prepared.task.cancel()
            session.off("error", on_error)
            session.off("close", on_close)
            audio_output.off("playback_started", on_playback_started)
            # Supervisor cancels speak(), then awaits stop(). Retain the handle until then.
            if not cancelled and self._current is playback:
                self._current = None

    async def stop(self) -> None:
        playback = self._current
        if playback is None:
            return
        playback.stopped = True
        playback.handle.interrupt(force=True)
        try:
            await playback.handle.wait_for_playout()
        finally:
            # The forced interrupt is already sent. A drain cut short by the caller's
            # timeout must still free the output, or every later line would be refused.
            if self._current is playback:
                self._current = None
