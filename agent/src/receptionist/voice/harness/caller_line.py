"""The scripted caller's microphone: plays each line's PCM in real time, silence between.

Frames are 10 ms and paced to the wall clock, so VAD, STT and the turn detector see a person
speaking. Waiting is done by emitting silence and re-checking the ear on every frame:
- `Say` starts once the receptionist has been heard since the previous caller line, has
  stopped (no audio playing, nothing left on its floor) and `pause_ms` has passed.
- `SayOver` starts once the ear has played `after_agent_audio_ms` of receptionist audio
  since the step began: a barge-in at a set moment.
Each line records when its speech (not padding) was on the line, on the ear's clock.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator, Mapping, Sequence

from livekit import rtc
from livekit.agents.voice.io import AudioInput

from receptionist.voice.harness.checks import CallerLine, TimeInterval
from receptionist.voice.harness.ear import SPEECH_RMS_THRESHOLD, RecordingEar, pcm_rms
from receptionist.voice.harness.script import HangUp, Owner, Say, SayOver, StaySilent, Step

FRAME_MS = 10
DEFAULT_REPLY_WAIT_SECONDS = 20.0  # longer than the 20 s handoff timeout's hold reminders


class ScriptedCallerLine(AudioInput):
    def __init__(
        self,
        steps: Sequence[Step],
        pcm_by_line: Mapping[tuple[str, str], bytes],
        ear: RecordingEar,
        *,
        sample_rate_hz: int,
        receptionist_busy: Callable[[], bool] | None = None,
        reply_wait_seconds: float = DEFAULT_REPLY_WAIT_SECONDS,
    ) -> None:
        super().__init__(label="scripted caller line")
        if sample_rate_hz <= 0 or sample_rate_hz * FRAME_MS % 1000:
            raise ValueError(f"sample_rate_hz {sample_rate_hz}: must give whole 10 ms frames")
        if reply_wait_seconds <= 0:
            raise ValueError("reply_wait_seconds: must be > 0")
        for step in steps:
            if isinstance(step, Say | SayOver) and (step.text, step.language) not in pcm_by_line:
                raise ValueError(f"caller line {step.text!r} ({step.language}): no PCM supplied")
        self.lines: list[CallerLine] = []
        self.wait_timeouts: list[str] = []
        self.frames_sent = 0
        self.hang_up_requested = asyncio.Event()
        self._steps = tuple(steps)
        self._pcm = pcm_by_line
        self._ear = ear
        self._busy = receptionist_busy or (lambda: False)
        self._reply_wait_seconds = reply_wait_seconds
        self._sample_rate_hz = sample_rate_hz
        self._samples_per_frame = sample_rate_hz * FRAME_MS // 1000
        self._silence = bytes(2 * self._samples_per_frame)
        self._frames: Iterator[bytes] = self._script()
        self._next_due_seconds: float | None = None
        self._last_line_end_seconds: float | None = None

    @property
    def frame_seconds(self) -> float:
        return FRAME_MS / 1000

    def on_attached(self) -> None:
        if self._next_due_seconds is None:
            self._next_due_seconds = time.monotonic()

    async def __anext__(self) -> rtc.AudioFrame:
        if self._next_due_seconds is None:
            self._next_due_seconds = time.monotonic()
        delay_seconds = self._next_due_seconds - time.monotonic()
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        pcm = next(self._frames)
        self._next_due_seconds += self.frame_seconds
        self.frames_sent += 1
        return rtc.AudioFrame(pcm, self._sample_rate_hz, 1, self._samples_per_frame)

    def _now_seconds(self) -> float:
        """Timestamp frame delivery, including scheduler delay rather than its planned due time."""
        return time.monotonic()

    def _script(self) -> Iterator[bytes]:
        for step in self._steps:
            if isinstance(step, Say):
                yield from self._wait_for_reply(step)
                yield from self._speak(step.text, step.language)
            elif isinstance(step, SayOver):
                yield from self._wait_for_agent_audio(step)
                yield from self._speak(step.text, step.language)
            elif isinstance(step, StaySilent):
                for _ in range(round(step.seconds * 1000 / FRAME_MS)):
                    yield self._silence
            elif isinstance(step, HangUp):
                self.hang_up_requested.set()
            elif isinstance(step, Owner):
                continue  # the scripted owner's phone, not the caller's line
        while True:
            yield self._silence

    def _wait_for_reply(self, step: Say) -> Iterator[bytes]:
        heard_after = self._last_line_end_seconds
        waited_ms = idle_ms = 0
        while idle_ms < step.pause_ms:
            last_heard = self._ear.last_played_at_seconds
            heard = last_heard is not None and (heard_after is None or last_heard > heard_after)
            idle = heard and not self._ear.is_playing and not self._busy()
            idle_ms = idle_ms + FRAME_MS if idle else 0
            if waited_ms >= self._reply_wait_seconds * 1000:
                self.wait_timeouts.append(step.text)  # the report shows the caller gave up
                return
            waited_ms += FRAME_MS
            yield self._silence

    def _wait_for_agent_audio(self, step: SayOver) -> Iterator[bytes]:
        began_at = self._now_seconds()
        waited_ms = 0
        while self._ear.played_seconds_since(began_at) * 1000 < step.after_agent_audio_ms:
            if waited_ms >= self._reply_wait_seconds * 1000:
                self.wait_timeouts.append(step.text)
                return
            waited_ms += FRAME_MS
            yield self._silence

    def _speak(self, text: str, language: str) -> Iterator[bytes]:
        pcm = self._pcm[(text, language)]
        frame_bytes = 2 * self._samples_per_frame
        speech_start: float | None = None
        speech_end: float | None = None
        for offset in range(0, len(pcm), frame_bytes):
            chunk = pcm[offset : offset + frame_bytes].ljust(frame_bytes, b"\0")
            at_seconds = self._now_seconds()
            if pcm_rms(chunk) >= SPEECH_RMS_THRESHOLD:
                speech_start = at_seconds if speech_start is None else speech_start
                speech_end = at_seconds + self.frame_seconds
            yield chunk
        if speech_start is None or speech_end is None:
            raise ValueError(f"caller line {text!r}: synthesized audio has no speech")
        self.lines.append(CallerLine(text, language, TimeInterval(speech_start, speech_end)))
        self._last_line_end_seconds = speech_end
