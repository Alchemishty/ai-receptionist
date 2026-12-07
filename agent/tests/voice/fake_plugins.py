"""Fake LiveKit plugins and audio I/O for offline voice tests (voice design §7.1).

Every fake is built on LiveKit's own base classes (`vad.VAD`, `stt.STT`, `tts.TTS`,
`AudioInput`, `AudioOutput`) so the real `AgentSession` runs on top of them. The caller side is
driven by one `CallerScript` of timed steps, shared by the VAD, the STT and the caller's audio
input, so they agree on when the caller is speaking. Timing is real (`asyncio` sleeps), kept
short by the tests.

Fault modes follow `adapters/fakes/call_runtime.py`: `mode="ok" | "hang" | "fail"`. `hang` keeps
the plugin alive but it never produces its output (no VAD events, no transcript, no audio, no
prediction); `fail` raises `FakeAdapterError` (or a non-retryable `APIConnectionError`, the error
LiveKit's retry loops expect from a vendor) at the first use.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import get_args

from livekit import rtc
from livekit.agents import APIConnectionError, llm, stt, tts, utils, vad
from livekit.agents.language import LanguageCode
from livekit.agents.types import (
    DEFAULT_API_CONNECT_OPTIONS,
    NOT_GIVEN,
    APIConnectOptions,
    NotGivenOr,
)
from livekit.agents.utils.audio import AudioBuffer
from livekit.agents.voice.io import AudioInput, AudioOutput, AudioOutputCapabilities

from receptionist.adapters.fakes.call_runtime import FakeAdapterError, FakeMode

SAMPLE_RATE_HZ = 16_000
FRAME_MS = 20
_TONE_AMPLITUDE = 1_000  # any non-zero sample marks "the caller's voice" in a frame
_MODES: tuple[str, ...] = get_args(FakeMode.__value__)


def _check_mode(owner: str, mode: str) -> None:
    if mode not in _MODES:
        raise ValueError(f"{owner}: unknown mode {mode!r}; expected one of {_MODES}")


def _pcm(samples: int, amplitude: int) -> bytes:
    return amplitude.to_bytes(2, "little", signed=True) * samples


def is_silent(frame: rtc.AudioFrame) -> bool:
    """True if every sample in the frame is zero (silence, or LiveKit's discarded audio)."""
    return not any(frame.data)


# ── The caller's script ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SpeechStart:
    """The caller starts speaking `at_seconds` after the script begins."""

    at_seconds: float


@dataclass(frozen=True)
class FinalTranscript:
    """The STT delivers a final transcript `at_seconds` after the script begins."""

    at_seconds: float
    text: str
    language: str


@dataclass(frozen=True)
class SpeechEnd:
    """The caller stops speaking `at_seconds` after the script begins."""

    at_seconds: float


type CallerStep = SpeechStart | FinalTranscript | SpeechEnd


class CallerScript:
    """Timed caller steps. Nothing is due until the test calls `begin()`, so a test can start
    the caller at a chosen moment (for example once the receptionist is speaking)."""

    def __init__(self, steps: Sequence[CallerStep]) -> None:
        last_at = 0.0
        speaking = False
        for step in steps:
            if not isinstance(step, SpeechStart | FinalTranscript | SpeechEnd):
                raise ValueError(f"CallerScript: unknown step {step!r}")
            if step.at_seconds < last_at:
                raise ValueError(
                    f"CallerScript: steps must be in time order; {step!r} comes before {last_at} s"
                )
            last_at = step.at_seconds
            if isinstance(step, SpeechStart):
                if speaking:
                    raise ValueError(f"CallerScript: {step!r} while already speaking")
                speaking = True
            elif isinstance(step, SpeechEnd):
                if not speaking:
                    raise ValueError(f"CallerScript: {step!r} without a SpeechStart")
                speaking = False
        self.steps: tuple[CallerStep, ...] = tuple(steps)
        self._began_at: float | None = None

    def begin(self) -> None:
        if self._began_at is not None:
            raise RuntimeError("CallerScript.begin() called twice")
        self._began_at = time.monotonic()

    def elapsed_seconds(self) -> float | None:
        """Seconds since `begin()`, or None before it."""
        if self._began_at is None:
            return None
        return time.monotonic() - self._began_at

    def is_due(self, step: CallerStep) -> bool:
        elapsed = self.elapsed_seconds()
        return elapsed is not None and elapsed >= step.at_seconds

    def caller_speaking(self) -> bool:
        """True while the script is inside a SpeechStart … SpeechEnd window."""
        elapsed = self.elapsed_seconds()
        if elapsed is None:
            return False
        speaking = False
        for step in self.steps:
            if step.at_seconds > elapsed:
                break
            if isinstance(step, SpeechStart):
                speaking = True
            elif isinstance(step, SpeechEnd):
                speaking = False
        return speaking


class _Cursor[StepT: CallerStep]:
    """One plugin's position in the script, over the step kind it consumes."""

    def __init__(self, script: CallerScript, kind: type[StepT] | tuple[type[StepT], ...]) -> None:
        self._script = script
        self._pending: deque[StepT] = deque(s for s in script.steps if isinstance(s, kind))

    def take_due(self) -> list[StepT]:
        due: list[StepT] = []
        while self._pending and self._script.is_due(self._pending[0]):
            due.append(self._pending.popleft())
        return due


# ── VAD ──────────────────────────────────────────────────────────────────────────────────────


class FakeVAD(vad.VAD):
    """Reports speech exactly where the script says, checked on every audio frame it receives
    (one `INFERENCE_DONE` per frame, like Silero's per-window inference)."""

    def __init__(self, script: CallerScript, *, mode: FakeMode = "ok") -> None:
        _check_mode("FakeVAD", mode)
        super().__init__(capabilities=vad.VADCapabilities(update_interval=FRAME_MS / 1000))
        self.mode = mode
        self.frames_received = 0
        self.events: list[vad.VADEventType] = []
        self._cursor = _Cursor(script, (SpeechStart, SpeechEnd))

    def stream(self) -> vad.VADStream:
        return _FakeVADStream(self)


class _FakeVADStream(vad.VADStream):
    def __init__(self, fake: FakeVAD) -> None:
        self._fake = fake
        self._speaking = False
        self._speech_seconds = 0.0
        self._silence_seconds = 0.0
        self._samples_index = 0
        super().__init__(fake)

    def _emit(self, kind: vad.VADEventType, frame: rtc.AudioFrame) -> None:
        self._fake.events.append(kind)
        self._event_ch.send_nowait(
            vad.VADEvent(
                type=kind,
                samples_index=self._samples_index,
                timestamp=time.time(),
                speech_duration=self._speech_seconds if self._speaking else 0.0,
                silence_duration=0.0 if self._speaking else self._silence_seconds,
                frames=[frame],
                probability=1.0 if self._speaking else 0.0,
                speaking=self._speaking,
                raw_accumulated_speech=self._speech_seconds if self._speaking else 0.0,
                raw_accumulated_silence=0.0 if self._speaking else self._silence_seconds,
            )
        )

    async def _main_task(self) -> None:
        async for item in self._input_ch:
            if not isinstance(item, rtc.AudioFrame):
                continue
            self._fake.frames_received += 1
            if self._fake.mode == "fail":
                raise FakeAdapterError("FakeVAD.stream failed: fail mode")
            if self._fake.mode == "hang":
                continue
            for step in self._fake._cursor.take_due():
                if isinstance(step, SpeechStart):
                    self._speaking, self._speech_seconds = True, 0.0
                    self._emit(vad.VADEventType.START_OF_SPEECH, item)
                else:
                    self._emit(vad.VADEventType.END_OF_SPEECH, item)
                    self._speaking, self._silence_seconds = False, 0.0
            self._samples_index += item.samples_per_channel
            if self._speaking:
                self._speech_seconds += item.duration
            else:
                self._silence_seconds += item.duration
            self._emit(vad.VADEventType.INFERENCE_DONE, item)


# ── STT ──────────────────────────────────────────────────────────────────────────────────────


class FakeSTT(stt.STT):
    """A streaming STT that delivers the script's final transcripts at their times. It counts
    the audio it receives, and how much of it carried the caller's voice (non-silent frames;
    LiveKit replaces discarded audio with silence).

    A scripted transcript is only heard if the caller's voice reached the STT since the previous
    final: if all it received was silence, it sends an empty final instead (and records the
    text in `transcripts_unheard`), as a real STT would.

    Like Deepgram, it also sends an empty final transcript after every `silence_final_seconds`
    of unbroken silent audio. LiveKit ignores empty finals except as "the STT has caught up",
    which its session close waits for (up to 2 s) after pushing silence."""

    def __init__(
        self, script: CallerScript, *, mode: FakeMode = "ok", silence_final_seconds: float = 0.5
    ) -> None:
        _check_mode("FakeSTT", mode)
        if silence_final_seconds <= 0:
            raise ValueError(
                f"FakeSTT: silence_final_seconds must be > 0, got {silence_final_seconds}"
            )
        self.silence_final_seconds = silence_final_seconds
        super().__init__(
            capabilities=stt.STTCapabilities(
                streaming=True, interim_results=False, offline_recognize=False
            )
        )
        self.mode = mode
        self.frames_received = 0
        self.voiced_frames_received = 0
        self.transcripts_sent: list[str] = []
        self.transcripts_unheard: list[str] = []
        self._cursor = _Cursor(script, FinalTranscript)

    async def _recognize_impl(
        self,
        buffer: AudioBuffer,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions,
    ) -> stt.SpeechEvent:
        raise NotImplementedError("FakeSTT is streaming only")

    def stream(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> stt.RecognizeStream:
        return _FakeRecognizeStream(self, conn_options)


class _FakeRecognizeStream(stt.RecognizeStream):
    def __init__(self, fake: FakeSTT, conn_options: APIConnectOptions) -> None:
        self._fake = fake
        super().__init__(stt=fake, conn_options=conn_options)

    def _send_final(self, text: str, language: str) -> None:
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=stt.SpeechEventType.FINAL_TRANSCRIPT,
                alternatives=[stt.SpeechData(language=LanguageCode(language), text=text)],
            )
        )

    async def _run(self) -> None:
        silent_seconds = 0.0
        voiced_since_final = False
        async for item in self._input_ch:
            if not isinstance(item, rtc.AudioFrame):
                continue
            self._fake.frames_received += 1
            if is_silent(item):
                silent_seconds += item.duration
            else:
                silent_seconds = 0.0
                voiced_since_final = True
                self._fake.voiced_frames_received += 1
            if self._fake.mode == "fail":
                raise APIConnectionError("FakeSTT.stream failed: fail mode", retryable=False)
            if self._fake.mode == "hang":
                continue
            for step in self._fake._cursor.take_due():
                if voiced_since_final:
                    self._fake.transcripts_sent.append(step.text)
                    self._send_final(step.text, step.language)
                else:
                    self._fake.transcripts_unheard.append(step.text)
                    self._send_final("", "")
                voiced_since_final = False
            if silent_seconds >= self._fake.silence_final_seconds:
                silent_seconds = 0.0
                self._send_final("", "")


# ── TTS ──────────────────────────────────────────────────────────────────────────────────────


class FakeTTS(tts.TTS):
    """Synthesizes `seconds_per_char` of audio per character of text and records every text it
    was asked for in `synthesized`."""

    def __init__(self, *, seconds_per_char: float = 0.02, mode: FakeMode = "ok") -> None:
        _check_mode("FakeTTS", mode)
        if seconds_per_char <= 0:
            raise ValueError(f"FakeTTS: seconds_per_char must be > 0, got {seconds_per_char}")
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=False),
            sample_rate=SAMPLE_RATE_HZ,
            num_channels=1,
        )
        self.mode = mode
        self.seconds_per_char = seconds_per_char
        self.synthesized: list[str] = []

    def audio_seconds(self, text: str) -> float:
        return len(text) * self.seconds_per_char

    def synthesize(
        self, text: str, *, conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS
    ) -> tts.ChunkedStream:
        self.synthesized.append(text)
        return _FakeChunkedStream(self, text, conn_options)


class _FakeChunkedStream(tts.ChunkedStream):
    def __init__(self, fake: FakeTTS, text: str, conn_options: APIConnectOptions) -> None:
        self._fake = fake
        super().__init__(tts=fake, input_text=text, conn_options=conn_options)

    async def _run(self, output_emitter: tts.AudioEmitter) -> None:
        if self._fake.mode == "hang":
            await asyncio.get_running_loop().create_future()  # never resolved; cancel ends it
        if self._fake.mode == "fail":
            raise APIConnectionError("FakeTTS.synthesize failed: fail mode", retryable=False)
        output_emitter.initialize(
            request_id=utils.shortuuid("fake_tts_"),
            sample_rate=SAMPLE_RATE_HZ,
            num_channels=1,
            mime_type="audio/pcm",
            frame_size_ms=FRAME_MS,
        )
        samples = round(self._fake.audio_seconds(self.input_text) * SAMPLE_RATE_HZ)
        output_emitter.push(_pcm(samples, _TONE_AMPLITUDE))


# ── Turn detector ────────────────────────────────────────────────────────────────────────────


class FakeTurnDetector:
    """A transcript-based turn detector (LiveKit's `_TurnDetector` protocol) that answers
    `end_of_turn_probability` for every turn and records the user text it was asked about."""

    def __init__(
        self,
        *,
        end_of_turn_probability: float = 1.0,
        unlikely_threshold_value: float = 0.5,
        mode: FakeMode = "ok",
    ) -> None:
        _check_mode("FakeTurnDetector", mode)
        self.mode = mode
        self.end_of_turn_probability = end_of_turn_probability
        self.unlikely_threshold_value = unlikely_threshold_value
        self.predictions: list[str] = []

    @property
    def model(self) -> str:
        return "fake-turn-detector"

    @property
    def provider(self) -> str:
        return "fake"

    async def unlikely_threshold(self, language: LanguageCode | None) -> float | None:
        return self.unlikely_threshold_value

    async def supports_language(self, language: LanguageCode | None) -> bool:
        return True

    async def predict_end_of_turn(
        self, chat_ctx: llm.ChatContext, *, timeout: float | None = None
    ) -> float:
        messages = [m for m in chat_ctx.messages() if m.role == "user"]
        self.predictions.append(messages[-1].text_content or "" if messages else "")
        if self.mode == "hang":
            await asyncio.get_running_loop().create_future()  # never resolved; cancel ends it
        if self.mode == "fail":
            raise FakeAdapterError("FakeTurnDetector.predict_end_of_turn failed: fail mode")
        return self.end_of_turn_probability


# ── Audio I/O ────────────────────────────────────────────────────────────────────────────────


class NullAudioInput(AudioInput):
    """A microphone that delivers silent 20 ms frames in real time, forever."""

    def __init__(self, *, label: str = "null-audio-input") -> None:
        super().__init__(label=label)
        self.frames_sent = 0
        self._started_at: float | None = None
        self._samples_per_frame = SAMPLE_RATE_HZ * FRAME_MS // 1000

    def _amplitude(self) -> int:
        return 0

    async def __anext__(self) -> rtc.AudioFrame:
        now = time.monotonic()
        if self._started_at is None:
            self._started_at = now
        due_at = self._started_at + self.frames_sent * FRAME_MS / 1000
        if due_at > now:
            await asyncio.sleep(due_at - now)
        self.frames_sent += 1
        return rtc.AudioFrame(
            data=_pcm(self._samples_per_frame, self._amplitude()),
            sample_rate=SAMPLE_RATE_HZ,
            num_channels=1,
            samples_per_channel=self._samples_per_frame,
        )


class CallerAudioInput(NullAudioInput):
    """The caller's line: silence, except a tone while the script says the caller speaks, so a
    downstream consumer can tell the caller's real audio from silence."""

    def __init__(self, script: CallerScript) -> None:
        super().__init__(label="caller-audio-input")
        self._script = script

    def _amplitude(self) -> int:
        return _TONE_AMPLITUDE if self._script.caller_speaking() else 0


@dataclass(frozen=True)
class PlayedSegment:
    """One finished playback segment: how much of it played, and whether it was cut."""

    position_seconds: float
    interrupted: bool


@dataclass
class _SegmentEnd:
    interrupted: bool = False


class CollectingAudioOutput(AudioOutput):
    """A speaker that plays captured frames in real time and keeps what it played.

    `playback_started` fires when a segment's first frame starts playing and
    `playback_finished` when its last frame has played (or when `clear_buffer` cut it), so
    `wait_for_playout` reflects audio actually played. Call `aclose()` when done."""

    def __init__(self) -> None:
        super().__init__(
            label="collecting-audio-output",
            capabilities=AudioOutputCapabilities(pause=False),
            sample_rate=None,
        )
        self.frames: list[rtc.AudioFrame] = []
        self.segments: list[PlayedSegment] = []
        self.playback_starts = 0
        self._queue: deque[rtc.AudioFrame | _SegmentEnd] = deque()
        self._wake = asyncio.Event()
        self._capturing = False
        self._open_segment_cleared = False
        self._segment_started = False
        self._segment_played_seconds = 0.0
        self._player: asyncio.Task[None] | None = None

    @property
    def played_seconds(self) -> float:
        return sum(f.duration for f in self.frames)

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)
        if not self._capturing:
            self._capturing = True
            self._open_segment_cleared = False
        self._queue.append(frame)
        self._wake.set()
        if self._player is None:
            self._player = asyncio.create_task(self._play(), name="CollectingAudioOutput._play")

    def flush(self) -> None:
        super().flush()
        if not self._capturing:
            return
        self._capturing = False
        self._queue.append(_SegmentEnd(interrupted=self._open_segment_cleared))
        self._wake.set()

    def clear_buffer(self) -> None:
        kept: deque[rtc.AudioFrame | _SegmentEnd] = deque()
        for item in self._queue:
            if isinstance(item, _SegmentEnd):
                item.interrupted = True
                kept.append(item)
        self._queue = kept
        if self._capturing:
            self._open_segment_cleared = True
        self._wake.set()

    async def aclose(self) -> None:
        if self._player is not None:
            await utils.aio.cancel_and_wait(self._player)

    async def _play(self) -> None:
        while True:
            while not self._queue:
                self._wake.clear()
                await self._wake.wait()
            item = self._queue.popleft()
            if isinstance(item, _SegmentEnd):
                position = self._segment_played_seconds
                self._segment_played_seconds, self._segment_started = 0.0, False
                self.segments.append(PlayedSegment(position, item.interrupted))
                self.on_playback_finished(playback_position=position, interrupted=item.interrupted)
                continue
            if not self._segment_started:
                self._segment_started = True
                self.playback_starts += 1
                self.on_playback_started(created_at=time.time())
            await asyncio.sleep(item.duration)
            self.frames.append(item)
            self._segment_played_seconds += item.duration
