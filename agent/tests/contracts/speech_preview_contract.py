"""SpeechPreview behavior shared by the recording fake and Cartesia over MockTransport."""

from collections.abc import Callable, Sequence

import pytest

from receptionist.brain.ports.speech_preview import SpeechPreview, SpeechPreviewFailed

WAV = b"RIFF....WAVE"


async def contract_speech_returns_audio_and_forwards_text(
    speech: SpeechPreview, received_texts: Callable[[], Sequence[str]]
) -> None:
    """Fails if preview silently substitutes text, caches a prior request or corrupts WAV bytes."""
    for text in ("Raahul Sharma", "राहुल"):
        assert await speech.render(text) == WAV
    assert list(received_texts()) == ["Raahul Sharma", "राहुल"]


async def contract_speech_failure_is_explicit(speech: SpeechPreview) -> None:
    """Fails if a refused preview looks like successful audio or loses its failure reason."""
    with pytest.raises(SpeechPreviewFailed, match=r"^Cartesia answered HTTP 429$"):
        await speech.render("Asha")
