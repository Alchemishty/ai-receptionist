"""Local sounddevice audio. Devices open at construction; capture begins only on attach.

Callbacks run on PortAudio threads. They copy PCM under locks and deliver notifications
through call_soon_threadsafe; no callback touches actor or LiveKit state directly.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import sounddevice as sd
import structlog
from livekit import rtc
from livekit.agents.voice.io import AudioInput, AudioOutput, AudioOutputCapabilities

_log = structlog.get_logger()

SAMPLE_RATE_HZ = 24_000
FRAME_SAMPLES = 240  # WebRTC APM requires 10 ms mono frames


class AudioDeviceError(RuntimeError):
    pass


class EchoCancellation:
    def __init__(self) -> None:
        self._processor = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=True)
        self._lock = threading.Lock()

    def set_delay_seconds(self, delay_seconds: float) -> None:
        self._processor.set_stream_delay_ms(round(delay_seconds * 1000))

    def capture(self, frame: rtc.AudioFrame) -> None:
        with self._lock:
            self._processor.process_stream(frame)

    def render(self, frame: rtc.AudioFrame) -> None:
        with self._lock:
            self._processor.process_reverse_stream(frame)


def connect_echo_cancellation(mic: MicInput, speaker: SpeakerOutput) -> bool:
    try:
        echo = EchoCancellation()
        echo.set_delay_seconds(mic.latency_seconds + speaker.latency_seconds)
    except Exception as error:
        _log.warning("voice_echo_unavailable", error_type=type(error).__name__)
        return False  # the CLI explicitly requires headphones on this path
    mic.echo = speaker.echo = echo
    return True


class MicInput(AudioInput):
    def __init__(self, device: int | None = None) -> None:
        super().__init__(label="local microphone")
        self.echo: EchoCancellation | None = None
        self._device = device
        self._loop: asyncio.AbstractEventLoop | None = None
        self._frames: asyncio.Queue[rtc.AudioFrame | AudioDeviceError] = asyncio.Queue(maxsize=50)
        self._closed = False
        try:
            sd.check_input_settings(
                device=device, channels=1, dtype="int16", samplerate=SAMPLE_RATE_HZ
            )
            self._stream = sd.RawInputStream(
                device=device,
                channels=1,
                dtype="int16",
                samplerate=SAMPLE_RATE_HZ,
                blocksize=FRAME_SAMPLES,
                callback=self._capture,
            )
        except Exception as error:
            raise AudioDeviceError(f"input device {device}: {error}") from error

    @property
    def latency_seconds(self) -> float:
        return float(self._stream.latency)

    # sounddevice callbacks are untyped: `pcm`/`output` are cffi buffers, `timing` a cffi
    # struct and `status` a CallbackFlags; only `bool(status)` and the buffer protocol are used.
    def _capture(self, pcm: Any, frames: int, timing: Any, status: Any) -> None:
        try:
            if status:
                raise AudioDeviceError(f"input device {self._device}: {status}")
            frame = rtc.AudioFrame(bytes(pcm), SAMPLE_RATE_HZ, 1, frames)
            if self.echo is not None:
                self.echo.capture(frame)
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._deliver, frame)
        except Exception as error:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(
                    self._deliver, AudioDeviceError(f"input device {self._device}: {error}")
                )

    def _deliver(self, frame: rtc.AudioFrame | AudioDeviceError) -> None:
        if self._closed:
            return
        if self._frames.full():
            self._frames.get_nowait()
            frame = AudioDeviceError(f"input device {self._device}: audio capture queue overflow")
        self._frames.put_nowait(frame)

    async def __anext__(self) -> rtc.AudioFrame:
        frame = await self._frames.get()
        if isinstance(frame, AudioDeviceError):
            raise frame
        return frame

    def on_attached(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            self._stream.start()
        except Exception as error:
            raise AudioDeviceError(f"input device {self._device}: {error}") from error

    def on_detached(self) -> None:
        self._stream.stop()

    async def aclose(self) -> None:
        self._closed = True
        self._stream.close()


class SpeakerOutput(AudioOutput):
    def __init__(self, device: int | None = None) -> None:
        super().__init__(
            label="local speaker",
            sample_rate=SAMPLE_RATE_HZ,
            capabilities=AudioOutputCapabilities(pause=False),
        )
        self.echo: EchoCancellation | None = None
        self._device = device
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._buffer = bytearray()
        self._generation = 0
        self._written_seconds = 0.0
        self._audible_until_seconds = 0.0
        self._flushed = False
        self._has_captured = False
        self._started = False
        self._finishing = False
        self._error: AudioDeviceError | None = None
        try:
            sd.check_output_settings(
                device=device, channels=1, dtype="int16", samplerate=SAMPLE_RATE_HZ
            )
            self._stream = sd.RawOutputStream(
                device=device,
                channels=1,
                dtype="int16",
                samplerate=SAMPLE_RATE_HZ,
                blocksize=FRAME_SAMPLES,
                callback=self._render,
            )
        except Exception as error:
            raise AudioDeviceError(f"output device {device}: {error}") from error

    def on_attached(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            self._stream.start()
        except Exception as error:
            raise AudioDeviceError(f"output device {self._device}: {error}") from error

    def on_detached(self) -> None:
        self._stream.stop()

    @property
    def latency_seconds(self) -> float:
        return float(self._stream.latency)

    # sounddevice callbacks are untyped: `pcm`/`output` are cffi buffers, `timing` a cffi
    # struct and `status` a CallbackFlags; only `bool(status)` and the buffer protocol are used.
    def _render(self, output: Any, frames: int, timing: Any, status: Any) -> None:
        if status:
            self._error = AudioDeviceError(f"output device {self._device}: {status}")
        with self._lock:
            count = min(len(self._buffer), frames * 2)
            pcm = bytes(self._buffer[:count]) + bytes(frames * 2 - count)
            del self._buffer[:count]
            output[:] = pcm
            if self.echo is not None:
                self.echo.render(rtc.AudioFrame(pcm, SAMPLE_RATE_HZ, 1, frames))
            if count:
                self._written_seconds += count / (2 * SAMPLE_RATE_HZ)
                delay_seconds = max(0.0, timing.outputBufferDacTime - timing.currentTime)
                self._audible_until_seconds = (
                    time.monotonic() + delay_seconds + count / (2 * SAMPLE_RATE_HZ)
                )
                if not self._started and self._loop is not None:
                    self._started = True
                    self._loop.call_soon_threadsafe(
                        self._wait_for_start, self._generation, delay_seconds
                    )
            if self._flushed and not self._buffer:
                self._schedule_finish(False)

    def _wait_for_start(self, generation: int, delay_seconds: float) -> None:
        if self._loop is not None:
            self._loop.call_later(delay_seconds, self._playback_started, generation)

    def _playback_started(self, generation: int) -> None:
        if generation == self._generation:
            self.on_playback_started(created_at=time.time())

    def _schedule_finish(self, interrupted: bool) -> None:
        # Called with the PCM lock held, from either the audio thread or the loop.
        if self._finishing or not self._written_seconds or self._loop is None:
            return
        self._finishing = True
        self._loop.call_soon_threadsafe(
            self._wait_for_device,
            self._generation,
            interrupted,
            max(0.0, self._audible_until_seconds - time.monotonic()),
        )

    def _wait_for_device(self, generation: int, interrupted: bool, delay_seconds: float) -> None:
        if self._loop is not None:
            self._loop.call_later(delay_seconds, self._finish, generation, interrupted)

    def _finish(self, generation: int, interrupted: bool) -> None:
        with self._lock:
            if generation != self._generation:
                return
            played_seconds = self._written_seconds
            self._written_seconds = 0.0
            self._flushed = self._started = self._finishing = self._has_captured = False
            self._generation += 1
        self.on_playback_finished(playback_position=played_seconds, interrupted=interrupted)

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        if self._error is not None:
            raise self._error
        if frame.sample_rate != SAMPLE_RATE_HZ or frame.num_channels != 1:
            raise AudioDeviceError(f"output device {self._device}: expected 24000 Hz mono PCM")
        await super().capture_frame(frame)
        with self._lock:
            self._has_captured = True
            self._buffer.extend(frame.data.cast("B"))

    def flush(self) -> None:
        super().flush()
        with self._lock:
            self._flushed = self._has_captured
            if self._flushed and not self._buffer:
                self._schedule_finish(False)

    def clear_buffer(self) -> None:
        with self._lock:
            self._has_captured = self._flushed = False
            self._buffer.clear()
            self._generation += 1
            self._finishing = False
            if self._written_seconds:
                self._schedule_finish(True)
            else:
                self._flushed = self._started = False
                self.on_playback_finished(playback_position=0, interrupted=True)

    async def aclose(self) -> None:
        self._stream.close()
