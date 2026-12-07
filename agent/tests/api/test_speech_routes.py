"""The name preview route: WAV audio streamed, never cached or stored (spec §2)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from receptionist.adapters.cartesia_speech import UnavailableSpeechPreview
from receptionist.api.app import create_app
from receptionist.brain.ports.speech_preview import SpeechPreviewFailed
from tests.api.conftest import client_for, deps_with


class FakePreview:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def render(self, text: str) -> bytes:
        self.texts.append(text)
        return b"RIFF....WAVE"


class FailingPreview:
    async def render(self, text: str) -> bytes:
        raise SpeechPreviewFailed("Cartesia answered HTTP 429")


async def test_preview_audio_is_not_cached_or_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if preview audio is cacheable by the browser or a proxy, or the route writes it
    to disk (spec §2: no call audio stored; previews are not kept either)."""
    monkeypatch.chdir(tmp_path)
    preview = FakePreview()
    async with client_for(create_app(deps_with(speech=preview))) as http:
        response = await http.post("/api/speech/preview", json={"text": "Raahul Sharma"})
    assert response.status_code == 200
    assert response.content == b"RIFF....WAVE"
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["cache-control"] == "no-store"
    assert preview.texts == ["Raahul Sharma"]
    assert os.listdir(tmp_path) == []


async def test_preview_without_key_is_503_naming_variable() -> None:
    """Fails if a missing CARTESIA_API_KEY is a 500 or a vague error."""
    app = create_app(deps_with(speech=UnavailableSpeechPreview()))
    async with client_for(app) as http:
        response = await http.post("/api/speech/preview", json={"text": "Asha"})
    assert response.status_code == 503
    assert response.json() == {
        "error": "speech_unavailable",
        "detail": "CARTESIA_API_KEY: required for name previews is not set",
    }


async def test_preview_vendor_failure_is_502_and_text_is_bounded() -> None:
    """Fails if a Cartesia refusal is a 500, or blank or overlong text is sent to the vendor."""
    async with client_for(create_app(deps_with(speech=FailingPreview()))) as http:
        failed = await http.post("/api/speech/preview", json={"text": "Asha"})
        blank = await http.post("/api/speech/preview", json={"text": "  "})
        long = await http.post("/api/speech/preview", json={"text": "a" * 1001})
    assert failed.status_code == 502
    assert failed.json() == {"error": "speech_failed", "detail": "Cartesia answered HTTP 429"}
    assert (blank.status_code, long.status_code) == (422, 422)


async def test_valid_long_greeting_can_be_played() -> None:
    """Fails if a valid onboarding greeting exceeds the speech preview input limit."""
    from tests.api.test_onboarding_routes import PROFILE

    preview = FakePreview()
    async with client_for(create_app(deps_with(speech=preview))) as http:
        response = await http.post(
            "/api/onboarding/greeting-preview",
            json={
                **PROFILE,
                "spoken_name": "a" * 200,
                "assistant_name": "b" * 200,
                "pronoun_object": "c" * 200,
                "caller_name": "d" * 200,
            },
        )
        text = response.json()["text"]
        assert len(text) > 200
        played = await http.post("/api/speech/preview", json={"text": text})
    assert played.status_code == 200
    assert preview.texts == [text]
