"""Composition root for the scripted-call runner's own vendors (`run-scripts`).

The receptionist under test is built by `voice/composition.py`. This root builds only what
the runner adds: the caller's Cartesia voice (a different voice from the receptionist's)
and the Deepgram transcriber the checks use to hear the receptionist's audio.
"""

from __future__ import annotations

import io
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import aiohttp
from livekit import rtc
from livekit.plugins import cartesia, deepgram

from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.context_service import ContextService
from receptionist.brain.directory import Directory
from receptionist.brain.system_notices import SystemNotices
from receptionist.textmode.composition import build_background
from receptionist.textmode.console import ConsoleOwnerPhone
from receptionist.voice.composition import DEEPGRAM_INDIA_LISTEN_URL, VoiceSettings
from receptionist.voice.harness.caller_audio import CallerAudioCache, Synthesizer
from receptionist.voice.harness.runner import HarnessVendors, Transcriber

CALLER_VOICE_ID = "910fb75e-1d20-4840-ac63-ac6b26a71bdc"  # Dev - Friendly Host (hi, male)
CALLER_SAMPLE_RATE_HZ = 24_000
AGENT_DIRECTORY = Path(__file__).resolve().parents[4]
CALLER_AUDIO_DIRECTORY = AGENT_DIRECTORY / ".voice-cache"  # git-ignored; caller lines only
RUN_REPORT_DIRECTORY = AGENT_DIRECTORY / "voice-runs"  # git-ignored


def build_caller_synthesizer(settings: VoiceSettings, http: aiohttp.ClientSession) -> Synthesizer:
    if settings.cartesia_voice_id == CALLER_VOICE_ID:
        raise ValueError("CALLER_VOICE_ID: the caller must not speak in the receptionist's voice")

    async def synthesize(text: str, language: str) -> bytes:
        tts = cartesia.TTS(
            model=settings.cartesia_model,
            voice=CALLER_VOICE_ID,
            language=language,
            sample_rate=CALLER_SAMPLE_RATE_HZ,
            word_timestamps=False,
            http_session=http,
        )
        chunks: list[bytes] = []
        try:
            async with tts.synthesize(text) as stream:
                async for audio in stream:
                    frame = audio.frame
                    if frame.sample_rate != CALLER_SAMPLE_RATE_HZ or frame.num_channels != 1:
                        raise ValueError(
                            f"caller line {text!r}: expected {CALLER_SAMPLE_RATE_HZ} Hz mono, got "
                            f"{frame.sample_rate} Hz x{frame.num_channels}"
                        )
                    chunks.append(bytes(frame.data))
        finally:
            await tts.aclose()
        return b"".join(chunks)

    return synthesize


def build_transcriber(
    settings: VoiceSettings, http: aiohttp.ClientSession, keyterms: Sequence[str] = ()
) -> Transcriber:
    """Deepgram pre-recorded transcription of in-memory audio (sent as a request body, never
    written to disk), with the receptionist's model and language."""
    stt = deepgram.STT(
        model=settings.deepgram_model,
        language=settings.deepgram_language,
        keyterm=list(keyterms) if keyterms else [],
        base_url=DEEPGRAM_INDIA_LISTEN_URL,
        http_session=http,
    )

    async def transcribe(audio: rtc.AudioFrame) -> str:
        event = await stt.recognize(audio)
        return " ".join(alternative.text for alternative in event.alternatives[:1]).strip()

    return transcribe


@asynccontextmanager
async def harness_vendors(
    settings: VoiceSettings, cache_directory: Path = CALLER_AUDIO_DIRECTORY
) -> AsyncIterator[HarnessVendors]:
    async with aiohttp.ClientSession() as http:
        cache = CallerAudioCache(
            cache_directory,
            build_caller_synthesizer(settings, http),
            voice_id=CALLER_VOICE_ID,
            model=settings.cartesia_model,
            sample_rate_hz=CALLER_SAMPLE_RATE_HZ,
        )
        yield HarnessVendors(cache, build_transcriber(settings, http))


@asynccontextmanager
async def transcriber(
    settings: VoiceSettings, keyterms: Sequence[str] = ()
) -> AsyncIterator[Transcriber]:
    async with aiohttp.ClientSession() as http:
        yield build_transcriber(settings, http, keyterms)


async def caller_keyterms(settings: VoiceSettings, raw_number: str) -> tuple[str, ...]:
    """The keyterms a live call from `raw_number` sends Deepgram, from the in-memory demo
    directory (the same caller-file builder the call uses)."""
    text = replace(settings.text, database=None, seed_in_memory=True)
    background = await build_background(text)
    clock = SystemClock()
    directory = Directory(
        background.stores.directory_source,
        clock,
        text.timeouts,
        SystemNotices(background.stores.notices, ConsoleOwnerPhone(io.StringIO()), text.timeouts),
    )
    await directory.start()
    try:
        context = ContextService(
            directory, background.stores.memory, text.timeouts, background.tracer
        )
        return (await context.build_caller_file(raw_number)).keyterms
    finally:
        await directory.close()
        await background.flush()
