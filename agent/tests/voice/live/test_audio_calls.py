"""Scripted audio calls through the real vendors (voice design §7.2), and the keyterm finding
(main spec §14). Run:

    cd agent && set -a && . ./.env && set +a && uv run pytest -m live tests/voice/live -v

A missing key fails the test with an error naming the variable. The ledger records such a
run as blocked (never as passed).
"""

from datetime import UTC, datetime

import pytest
from livekit import rtc

from receptionist.voice.composition import VoiceSettings
from receptionist.voice.harness.composition import (
    CALLER_SAMPLE_RATE_HZ,
    caller_keyterms,
    harness_vendors,
    transcriber,
)
from receptionist.voice.harness.report import build_report, render_report
from receptionist.voice.harness.runner import run_script
from receptionist.voice.harness.script import Say
from receptionist.voice.harness.scripts import SCRIPTS

pytestmark = pytest.mark.live


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda script: script.name)
async def test_scripted_audio_call(script):
    """Fails if a scripted call through Deepgram, Cartesia, the local turn detector and the
    Responder ends differently from the design, or breaks the disclosure, barge-in or
    dead-air checks. Latency is reported here and gated by `run-scripts`."""
    settings = VoiceSettings.from_environment()
    async with harness_vendors(settings) as vendors:
        result = await run_script(script, settings, "local", vendors=vendors)
    print(render_report(build_report([result], datetime.now(UTC).isoformat())))
    failed = [f"{check.name}: {check.detail}" for check in result.checks if not check.passed]
    assert result.passed, result.error or failed


async def test_deepgram_keyterms_with_multi_language():
    """Fails if Deepgram rejects keyterms together with language=multi (the live call's STT
    configuration). Prints the saved contact's first line transcribed with and without the
    caller file's keyterms, for the keyterm finding."""
    settings = VoiceSettings.from_environment()
    script = next(s for s in SCRIPTS if s.name == "saved_contact_message_en")
    line = next(step for step in script.steps if isinstance(step, Say))
    keyterms = await caller_keyterms(settings, script.caller_number)
    assert "Rahul Sharma" in keyterms and "Aasha Rao" in keyterms
    async with harness_vendors(settings) as vendors:
        pcm = await vendors.caller_audio.pcm(line.text, line.language)
    audio = rtc.AudioFrame(pcm, CALLER_SAMPLE_RATE_HZ, 1, len(pcm) // 2)
    async with transcriber(settings) as plain:
        without_keyterms = await plain(audio)
    async with transcriber(settings, keyterms) as boosted:
        with_keyterms = await boosted(audio)
    print(f"script:            {line.text}")
    print(f"without keyterms:  {without_keyterms}")
    print(f"with {len(keyterms)} keyterms: {with_keyterms}")
    assert without_keyterms and with_keyterms
