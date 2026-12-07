"""Run the same preview contract against the route fake and HTTP-backed adapter."""

import json
from typing import Literal

import httpx
import pytest

from receptionist.adapters.cartesia_speech import CartesiaSpeechPreview
from receptionist.brain.ports.speech_preview import SpeechPreview
from tests.api.test_speech_routes import FailingPreview, FakePreview
from tests.contracts.speech_preview_contract import (
    WAV,
    contract_speech_failure_is_explicit,
    contract_speech_returns_audio_and_forwards_text,
)


@pytest.mark.parametrize("implementation", ["fake", "cartesia"])
async def test_speech_success_contract(implementation: Literal["fake", "cartesia"]) -> None:
    """Fails if the route fake and real preview adapter disagree on text or WAV results."""
    received: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content)["transcript"])
        return httpx.Response(200, content=WAV)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        speech: SpeechPreview
        if implementation == "fake":
            fake = FakePreview()
            speech = fake
            received = fake.texts
        else:
            speech = CartesiaSpeechPreview("test-key", http)
        await contract_speech_returns_audio_and_forwards_text(speech, lambda: received)


@pytest.mark.parametrize("implementation", ["fake", "cartesia"])
async def test_speech_failure_contract(implementation: Literal["fake", "cartesia"]) -> None:
    """Fails if the route fake hides vendor refusals the real adapter must report."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(429))
    ) as http:
        speech: SpeechPreview = (
            FailingPreview()
            if implementation == "fake"
            else CartesiaSpeechPreview("test-key", http)
        )
        await contract_speech_failure_is_explicit(speech)
