"""The synthetic caller-line cache: the only audio the project writes to disk.

Lines are synthesized once in the caller's voice (never the receptionist's) and cached as
16-bit mono PCM, keyed by everything that changes the audio. Call audio never comes here.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import numpy as np

type Synthesizer = Callable[[str, str], Awaitable[bytes]]  # (text, language) -> PCM

FRAME_MS = 10
SILENCE_RMS_THRESHOLD = 200.0  # matches ear.SPEECH_RMS_THRESHOLD


class CallerAudioError(RuntimeError):
    """A caller line could not be synthesized into usable PCM; names the line."""


class CallerAudioCache:
    def __init__(
        self,
        directory: Path,
        synthesize: Synthesizer,
        *,
        voice_id: str,
        model: str,
        sample_rate_hz: int,
    ) -> None:
        for name, value in [("voice_id", voice_id), ("model", model)]:
            if not value.strip():
                raise ValueError(f"CallerAudioCache.{name}: must not be blank")
        if sample_rate_hz <= 0:
            raise ValueError(f"CallerAudioCache.sample_rate_hz: must be > 0, got {sample_rate_hz}")
        self.directory = directory
        self.sample_rate_hz = sample_rate_hz
        self.voice_id = voice_id
        self.model = model
        self._synthesize = synthesize

    def key(self, text: str, language: str) -> str:
        identity = [text, language, self.voice_id, self.model, self.sample_rate_hz]
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()

    async def pcm(self, text: str, language: str) -> bytes:
        path = self.directory / f"{self.key(text, language)}.pcm"
        if path.exists():
            cached = path.read_bytes()
            _validate(cached, text, f"cached file {path}")
            return cached
        pcm = await self._synthesize(text, language)
        _validate(pcm, text, "synthesis")
        self.directory.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".partial")
        partial.write_bytes(pcm)
        os.replace(partial, path)  # never leave a half-written line under its final name
        return pcm


def compress_silence(
    pcm: bytes,
    sample_rate_hz: int,
    max_silence_ms: int = 300,
) -> bytes:
    """Cap silence regions in 16-bit mono PCM at *max_silence_ms*.

    TTS engines insert 900-1400 ms pauses at sentence boundaries; real speakers
    pause 200-500 ms.  Compressing to 300 ms keeps inter-sentence gaps below the
    endpointing split threshold (VAD 250 ms + min_delay 500 ms = 750 ms) and
    gives harness runs a realistic pause profile.
    """
    samples_per_frame = sample_rate_hz * FRAME_MS // 1000
    frame_bytes = samples_per_frame * 2
    max_silence_frames = max(1, max_silence_ms // FRAME_MS)

    out: list[bytes] = []
    silence_run = 0
    for offset in range(0, len(pcm), frame_bytes):
        chunk = pcm[offset : offset + frame_bytes]
        if len(chunk) < frame_bytes:
            chunk = chunk.ljust(frame_bytes, b"\0")
        rms = _frame_rms(chunk)
        if rms < SILENCE_RMS_THRESHOLD:
            silence_run += 1
            if silence_run <= max_silence_frames:
                out.append(chunk)
        else:
            silence_run = 0
            out.append(chunk)
    return b"".join(out)


def _frame_rms(pcm: bytes) -> float:
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    return float(math.sqrt(np.mean(samples**2))) if samples.size else 0.0


def _validate(pcm: bytes, text: str, source: str) -> None:
    if not pcm:
        raise CallerAudioError(f"caller line {text!r}: {source} returned no audio")
    if len(pcm) % 2:
        raise CallerAudioError(f"caller line {text!r}: {source} is not 16-bit PCM (odd length)")
