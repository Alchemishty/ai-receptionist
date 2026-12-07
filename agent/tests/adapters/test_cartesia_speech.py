"""CartesiaSpeechPreview: the REST request it sends and how failures surface."""

from __future__ import annotations

import json

import httpx
import pytest

from receptionist.adapters.cartesia_speech import (
    CARTESIA_API_VERSION,
    CARTESIA_MODEL,
    CARTESIA_VOICE_ID,
    CartesiaSpeechPreview,
    UnavailableSpeechPreview,
)
from receptionist.brain.ports.speech_preview import SpeechPreviewFailed, SpeechPreviewUnavailable


async def test_cartesia_request_uses_call_voice_and_version() -> None:
    """Fails if the preview speaks in another voice or model than the call, sends the wrong
    API version or key header, or asks for anything but WAV."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"RIFF....WAVE")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        audio = await CartesiaSpeechPreview("key-123", http).render("Raahul Sharma")
    assert audio == b"RIFF....WAVE"
    [request] = seen
    assert str(request.url) == "https://api.cartesia.ai/tts/bytes"
    assert request.headers["X-API-Key"] == "key-123"
    assert request.headers["Cartesia-Version"] == CARTESIA_API_VERSION
    assert json.loads(request.content) == {
        "model_id": CARTESIA_MODEL,
        "transcript": "Raahul Sharma",
        "voice": {"mode": "id", "id": CARTESIA_VOICE_ID},
        "output_format": {"container": "wav", "encoding": "pcm_s16le", "sample_rate": 24000},
    }


async def test_non_2xx_and_transport_errors_raise_naming_the_cause() -> None:
    """Fails if a Cartesia refusal or a network error passes as audio or crashes untyped."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(401, text="bad key"))
    ) as http:
        with pytest.raises(SpeechPreviewFailed, match="HTTP 401"):
            await CartesiaSpeechPreview("wrong", http).render("Asha")

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        with pytest.raises(SpeechPreviewFailed, match="ConnectError"):
            await CartesiaSpeechPreview("key", http).render("Asha")


async def test_unavailable_preview_names_the_variable() -> None:
    """Fails if a missing key gives a vague error instead of naming CARTESIA_API_KEY."""
    with pytest.raises(SpeechPreviewUnavailable, match="CARTESIA_API_KEY"):
        await UnavailableSpeechPreview().render("Asha")
