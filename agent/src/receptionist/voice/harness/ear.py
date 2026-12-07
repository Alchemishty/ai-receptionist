"""The scripted call's speaker: plays receptionist audio in real time and remembers it.

Frames stay in memory with the monotonic time each started playing; nothing is written to
disk (main spec §2). Playout events follow audio actually played, like a real speaker, so
the session's `wait_for_playout` and barge-in clears behave as in console mode.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass

import numpy as np
from livekit import rtc
from livekit.agents import utils
from livekit.agents.voice.io import AudioOutput, AudioOutputCapabilities

from receptionist.voice.harness.checks import TimeInterval

SPEECH_RMS_THRESHOLD = 200.0  # 16-bit RMS; TTS speech is in the thousands, padding near 0
SPEECH_MERGE_GAP_MS = 250  # pauses between words shorter than this are one stretch of speech


@dataclass(frozen=True)
class PlayedFrame:
    started_at_seconds: float
    frame: rtc.AudioFrame


@dataclass(frozen=True)
class PlayedSegment:
    """One say() playout: when it played, and whether a clear cut it short."""

    interval: TimeInterval
    interrupted: bool


@dataclass
class _SegmentEnd:
    interrupted: bool = False


def pcm_rms(pcm: bytes) -> float:
    """Root-mean-square level of 16-bit mono PCM."""
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    return float(np.sqrt(np.mean(samples**2))) if samples.size else 0.0


def _truncated(frame: rtc.AudioFrame, played_seconds: float) -> rtc.AudioFrame | None:
    """The part of `frame` that played in `played_seconds`, or None if nothing did."""
    samples = min(frame.samples_per_channel, int(played_seconds * frame.sample_rate))
    if samples <= 0:
        return None
    if samples == frame.samples_per_channel:
        return frame
    width = 2 * frame.num_channels  # 16-bit samples per channel
    data = bytes(frame.data.cast("B"))[: samples * width]
    return rtc.AudioFrame(data, frame.sample_rate, frame.num_channels, samples)


class RecordingEar(AudioOutput):
    def __init__(self) -> None:
        super().__init__(
            label="recording-ear",
            capabilities=AudioOutputCapabilities(pause=False),
            sample_rate=None,
        )
        self.played: list[PlayedFrame] = []
        self.segments: list[PlayedSegment] = []
        self._queue: deque[rtc.AudioFrame | _SegmentEnd] = deque()
        self._wake = asyncio.Event()
        self._cut = asyncio.Event()  # set by clear_buffer: stop the frame now playing
        self._capturing = False
        self._open_segment_cleared = False
        self._segment_started_at: float | None = None
        self._segment_played_seconds = 0.0
        self._player: asyncio.Task[None] | None = None

    @property
    def played_seconds(self) -> float:
        return sum(played.frame.duration for played in self.played)

    @property
    def is_playing(self) -> bool:
        return self._segment_started_at is not None

    @property
    def last_played_at_seconds(self) -> float | None:
        """When the last played frame finished, or None before any audio."""
        if not self.played:
            return None
        last = self.played[-1]
        return last.started_at_seconds + last.frame.duration

    def played_seconds_since(self, since_seconds: float) -> float:
        return sum(
            played.frame.duration
            for played in self.played
            if played.started_at_seconds >= since_seconds
        )

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)
        if not self._capturing:
            self._capturing = True
            self._open_segment_cleared = False
        self._queue.append(frame)
        self._wake.set()
        if self._player is None:
            self._player = asyncio.create_task(self._play(), name="RecordingEar._play")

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
        if self._capturing:
            # The open segment's end comes now: no flush follows a clear.
            self._capturing = False
            kept.append(_SegmentEnd(interrupted=True))
        self._queue = kept
        self._cut.set()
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
                self._end_segment(item.interrupted)
                continue
            started_at = time.monotonic()
            if self._segment_started_at is None:
                self._segment_started_at = started_at
                self.on_playback_started(created_at=time.time())
            self._cut.clear()
            try:
                async with asyncio.timeout(item.duration):
                    await self._cut.wait()
            except TimeoutError:
                pass  # the frame played to its end
            # A clear stops the frame where it is: keep only what reached the caller.
            played = _truncated(item, time.monotonic() - started_at)
            if played is not None:
                self.played.append(PlayedFrame(started_at, played))
                self._segment_played_seconds += played.duration

    def _end_segment(self, interrupted: bool) -> None:
        position = self._segment_played_seconds
        started_at = self._segment_started_at
        if started_at is not None:
            ended_at = self.last_played_at_seconds or started_at
            self.segments.append(PlayedSegment(TimeInterval(started_at, ended_at), interrupted))
        self._segment_started_at = None
        self._segment_played_seconds = 0.0
        self.on_playback_finished(playback_position=position, interrupted=interrupted)

    def speech_intervals(
        self,
        threshold_rms: float = SPEECH_RMS_THRESHOLD,
        merge_gap_ms: int = SPEECH_MERGE_GAP_MS,
    ) -> tuple[TimeInterval, ...]:
        """Stretches of played audio above the energy threshold, merging short pauses."""
        intervals: list[TimeInterval] = []
        for played in self.played:
            if pcm_rms(bytes(played.frame.data)) < threshold_rms:
                continue
            start = played.started_at_seconds
            end = start + played.frame.duration
            if intervals and (start - intervals[-1].end_seconds) * 1000 <= merge_gap_ms:
                intervals[-1] = TimeInterval(intervals[-1].start_seconds, end)
            else:
                intervals.append(TimeInterval(start, end))
        return tuple(intervals)

    def audio_until_first_completed_segment(
        self, *, skip_completed: int = 0
    ) -> rtc.AudioFrame | None:
        """Audio through the first completed segment, optionally past a pickup segment."""
        completed_segments = (segment for segment in self.segments if not segment.interrupted)
        for _ in range(skip_completed):
            next(completed_segments, None)
        completed = next(completed_segments, None)
        if completed is None:
            return None
        frames = [
            played.frame
            for played in self.played
            if played.started_at_seconds < completed.interval.end_seconds
        ]
        return rtc.combine_audio_frames(frames) if frames else None
