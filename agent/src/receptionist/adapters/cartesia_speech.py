"""Cartesia speech preview over its REST endpoint (`httpx`), in the call voice. The call
itself synthesises through the LiveKit Cartesia plugin (`voice/`); this module owns the voice
constants both use, and its API version is checked against the plugin's by a test."""

from __future__ import annotations

import httpx

from receptionist.brain.ports.speech_preview import SpeechPreviewFailed, SpeechPreviewUnavailable

CARTESIA_MODEL = "sonic-3.6-2026-08-27"
CARTESIA_VOICE_ID = "e6b71342-48f1-4c70-a13a-d197b176ff24"  # Sana - Friendly Concierge
CARTESIA_API_VERSION = "2025-04-16"  # = livekit.plugins.cartesia API_VERSION (tested)
CARTESIA_TTS_BYTES_URL = "https://api.cartesia.ai/tts/bytes"
PREVIEW_SAMPLE_RATE_HZ = 24_000
PREVIEW_TIMEOUT_SECONDS = 10.0
MISSING_KEY_DETAIL = "CARTESIA_API_KEY: required for name previews is not set"


class CartesiaSpeechPreview:
    def __init__(
        self,
        api_key: str,
        http: httpx.AsyncClient,
        timeout_seconds: float = PREVIEW_TIMEOUT_SECONDS,
    ) -> None:
        self._api_key = api_key
        self._http = http
        self._timeout_seconds = timeout_seconds

    async def render(self, text: str) -> bytes:
        try:
            response = await self._http.post(
                CARTESIA_TTS_BYTES_URL,
                headers={"X-API-Key": self._api_key, "Cartesia-Version": CARTESIA_API_VERSION},
                json={
                    "model_id": CARTESIA_MODEL,
                    "transcript": text,
                    "voice": {"mode": "id", "id": CARTESIA_VOICE_ID},
                    "output_format": {
                        "container": "wav",
                        "encoding": "pcm_s16le",
                        "sample_rate": PREVIEW_SAMPLE_RATE_HZ,
                    },
                },
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as error:  # type only: the message may echo the request
            raise SpeechPreviewFailed(f"Cartesia request failed: {type(error).__name__}") from error
        if not response.is_success:
            raise SpeechPreviewFailed(f"Cartesia answered HTTP {response.status_code}")
        return response.content


class UnavailableSpeechPreview:
    """No CARTESIA_API_KEY: every preview is refused, naming the variable."""

    async def render(self, text: str) -> bytes:
        raise SpeechPreviewUnavailable(MISSING_KEY_DETAIL)
