"""The synthetic caller-line cache (voice design §7.2 "Caller audio")."""

import struct

import pytest

from receptionist.voice.harness.caller_audio import (
    CallerAudioCache,
    CallerAudioError,
    compress_silence,
)


class CountingSynthesizer:
    def __init__(self, pcm: bytes = b"\x01\x00" * 480) -> None:
        self.calls: list[tuple[str, str]] = []
        self.pcm = pcm

    async def __call__(self, text: str, language: str) -> bytes:
        self.calls.append((text, language))
        return self.pcm


def _cache(tmp_path, synthesizer, *, voice_id="voice-a", model="sonic-x"):
    return CallerAudioCache(
        tmp_path, synthesizer, voice_id=voice_id, model=model, sample_rate_hz=24_000
    )


async def test_cache_key_includes_voice_and_model(tmp_path):
    """Fails if changing the caller voice or the TTS model reuses audio cached for another
    voice or model (the run would test stale audio), or if an unchanged line is synthesized
    again (every re-run would pay for TTS)."""
    synthesizer = CountingSynthesizer()
    base = _cache(tmp_path, synthesizer)
    other_voice = _cache(tmp_path, synthesizer, voice_id="voice-b")
    other_model = _cache(tmp_path, synthesizer, model="sonic-y")
    keys = {
        base.key("Hello", "en"),
        other_voice.key("Hello", "en"),
        other_model.key("Hello", "en"),
        base.key("Hello", "hi"),
    }
    assert len(keys) == 4
    assert base.key("Hello", "en") == _cache(tmp_path, CountingSynthesizer()).key("Hello", "en")

    assert await base.pcm("Hello", "en") == synthesizer.pcm
    assert await base.pcm("Hello", "en") == synthesizer.pcm
    assert synthesizer.calls == [("Hello", "en")]
    assert await other_voice.pcm("Hello", "en") == synthesizer.pcm
    assert await other_model.pcm("Hello", "en") == synthesizer.pcm
    assert synthesizer.calls == [("Hello", "en")] * 3
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(
        f"{key}.pcm" for key in keys - {base.key("Hello", "hi")}
    )


@pytest.mark.parametrize("pcm", [b"", b"\x01\x00\x02"])
async def test_cache_rejects_invalid_synthesis_without_caching(tmp_path, pcm):
    """Fails if empty or odd-length (not 16-bit) synthesis is cached and later replayed as a
    caller line, instead of failing loudly naming the line."""
    cache = _cache(tmp_path, CountingSynthesizer(pcm))
    with pytest.raises(CallerAudioError, match="Hello"):
        await cache.pcm("Hello", "en")
    assert list(tmp_path.iterdir()) == []


# --- compress_silence -----------------------------------------------------------

RATE = 24_000
FRAME_SAMPLES = RATE * 10 // 1000  # 240 samples per 10 ms frame


def _speech_frame() -> bytes:
    return struct.pack(f"<{FRAME_SAMPLES}h", *([5000] * FRAME_SAMPLES))


def _silence_frame() -> bytes:
    return b"\x00\x00" * FRAME_SAMPLES


def test_compress_silence_caps_long_pauses():
    """Fails if a 500 ms silence region is not compressed to 300 ms (30 frames),
    allowing TTS-inflated pauses to cause unrealistic turn splits."""
    speech = _speech_frame()
    silence = _silence_frame()
    audio = speech + silence * 50 + speech  # 10 ms speech + 500 ms silence + 10 ms speech
    result = compress_silence(audio, RATE, max_silence_ms=300)
    expected_frames = 1 + 30 + 1  # speech + 300 ms silence + speech
    assert len(result) == expected_frames * FRAME_SAMPLES * 2


def test_compress_silence_preserves_short_pauses():
    """Fails if natural pauses shorter than the cap are altered."""
    speech = _speech_frame()
    silence = _silence_frame()
    audio = speech + silence * 20 + speech  # 200 ms pause
    result = compress_silence(audio, RATE, max_silence_ms=300)
    assert result == audio


def test_compress_silence_preserves_speech():
    """Fails if speech frames are dropped."""
    speech = _speech_frame()
    audio = speech * 10
    result = compress_silence(audio, RATE, max_silence_ms=300)
    assert result == audio
