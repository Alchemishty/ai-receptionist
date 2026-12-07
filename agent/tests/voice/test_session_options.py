"""The session settings pin every LiveKit default the voice design depends on (design §6.1).

A LiveKit upgrade that changes a default, or an edit to `build_session`, fails one of these.
"""

from __future__ import annotations

import asyncio

import pytest

from receptionist.voice.session_options import EndpointingSettings, build_session
from tests.voice.fake_plugins import (
    CallerScript,
    FakeSTT,
    FakeTTS,
    FakeTurnDetector,
    FakeVAD,
    FinalTranscript,
    SpeechEnd,
    SpeechStart,
)
from tests.voice.session_harness import running_session

ENDPOINTING = EndpointingSettings(min_delay_seconds=0.5, max_delay_seconds=3.0)
CALLER_TURN = CallerScript(
    [
        SpeechStart(0.1),
        FinalTranscript(0.4, "Main Rahul bol raha hoon", "hi"),
        SpeechEnd(0.6),
    ]
)


async def test_session_has_no_llm_and_no_auto_reply() -> None:
    """Fails if the session gets an LLM, or LiveKit speaks on its own after a caller turn:
    the actor must be the only source of speech."""
    script = CallerScript(list(CALLER_TURN.steps))
    async with running_session(script) as harness:
        assert harness.session.llm is None
        script.begin()
        await harness.wait_until(
            lambda: harness.agent.turns_seen != [], timeout_seconds=3, what="the caller's turn"
        )
        await asyncio.sleep(0.5)  # room for any reply LiveKit might start

        assert harness.agent.turns_seen == ["Main Rahul bol raha hoon"]
        assert harness.tts.synthesized == []
        assert harness.speeches_created == []
        assert harness.audio_out.frames == []


async def test_session_pins_interruption_resume_preemptive_off() -> None:
    """Fails if LiveKit's own interruption, audio discard during uninterruptible speech,
    false-interruption resume, preemptive generation or AEC warm-up is on, or the endpointing
    values aren't the configured ones."""
    detector = FakeTurnDetector()
    script = CallerScript([])
    session = build_session(FakeSTT(script), FakeTTS(), FakeVAD(script), detector, ENDPOINTING)
    options = session.options

    assert options.interruption["enabled"] is False
    assert options.interruption["discard_audio_if_uninterruptible"] is False
    assert options.interruption["resume_false_interruption"] is False
    assert options.preemptive_generation["enabled"] is False
    assert options.endpointing["mode"] == "fixed"
    assert options.endpointing["min_delay"] == 0.5
    assert options.endpointing["max_delay"] == 3.0
    assert options.aec_warmup_duration is None
    assert session.llm is None


async def test_recording_and_cloud_export_off() -> None:
    """Fails if a started session records audio or exports the transcript, traces or logs to
    LiveKit Cloud (no call audio stored or uploaded, main spec §2)."""
    async with running_session(CallerScript([])) as harness:
        recording = harness.session.options.recording_options
        assert recording["audio"] is False
        assert recording["transcript"] is False
        assert recording["traces"] is False
        assert recording["logs"] is False


async def test_recording_off_even_when_the_job_asks_for_it() -> None:
    """Fails if `start_session` leaves recording to LiveKit's job setting, which turns
    recording on whenever the LiveKit server enables it for the job."""
    from livekit.agents.testing import fake_job_context

    with fake_job_context() as job_ctx:
        job_ctx.job.enable_recording = True
        async with running_session(CallerScript([])) as harness:
            recording = harness.session.options.recording_options
            assert (recording["audio"], recording["transcript"]) == (False, False)
            assert (recording["traces"], recording["logs"]) == (False, False)


async def test_turn_detector_passed_explicitly() -> None:
    """Fails if `build_session` accepts a missing turn detector (LiveKit would then auto-pick
    one, the cloud model whenever LiveKit keys are set) or doesn't use the one passed."""
    script = CallerScript([])
    with pytest.raises(ValueError, match="turn_detection"):
        build_session(FakeSTT(script), FakeTTS(), FakeVAD(script), None, ENDPOINTING)

    detector = FakeTurnDetector()
    session = build_session(FakeSTT(script), FakeTTS(), FakeVAD(script), detector, ENDPOINTING)
    assert session.turn_detection is detector


@pytest.mark.parametrize(
    ("min_delay_seconds", "max_delay_seconds", "named"),
    [(-0.1, 3.0, "min_delay_seconds"), (0.5, 0.4, "max_delay_seconds")],
)
def test_endpointing_settings_reject_bad_values(
    min_delay_seconds: float, max_delay_seconds: float, named: str
) -> None:
    """Fails if a negative minimum, or a maximum below the minimum, reaches LiveKit instead of
    failing loudly with the setting's name."""
    with pytest.raises(ValueError, match=named):
        EndpointingSettings(min_delay_seconds, max_delay_seconds)


async def test_transcription_timeout_enabled_explicitly() -> None:
    """Fails if noise with no STT words can leave the bridge waiting forever for a commit."""
    script = CallerScript([])
    endpointing = EndpointingSettings(0.2, 3.0, transcription_timeout_seconds=0.7)
    session = build_session(
        FakeSTT(script), FakeTTS(), FakeVAD(script), FakeTurnDetector(), endpointing
    )
    assert session.options.transcription_timeout == 0.7
    assert ENDPOINTING.transcription_timeout_seconds == 1.0


@pytest.mark.parametrize("seconds", [0.0, -1.0, float("nan"), float("inf")])
def test_transcription_timeout_rejects_bad_values(seconds: float) -> None:
    """Fails if an invalid noise-turn timeout reaches LiveKit instead of naming the setting."""
    with pytest.raises(ValueError, match="transcription_timeout_seconds"):
        EndpointingSettings(0.2, 3.0, transcription_timeout_seconds=seconds)


def _two_sentence_line() -> CallerScript:
    """The live timeline of "Hi, this is Rahul Sharma. Can you tell Aasha…" (vfix): a VAD
    pause between the sentences, the first sentence's final after speech resumes, and the
    tail's final 370 ms after the caller stops (Deepgram's final lags speech end)."""
    return CallerScript(
        [
            SpeechStart(0.02),
            SpeechEnd(0.3),
            SpeechStart(0.45),
            FinalTranscript(0.55, "Hi, this is Rahul Sharma.", "en"),
            SpeechEnd(0.8),
            FinalTranscript(1.17, "Can you tell Aasha I'll be late?", "en"),
        ]
    )


@pytest.mark.parametrize(
    ("min_delay_seconds", "expected_turns"),
    [
        (0.25, ["Hi, this is Rahul Sharma.", "Can you tell Aasha I'll be late?"]),
        (None, ["Hi, this is Rahul Sharma. Can you tell Aasha I'll be late?"]),
    ],
    ids=["old_0.25s_splits", "default_waits_for_tail_final"],
)
async def test_default_endpointing_waits_for_the_tail_final(
    min_delay_seconds: float | None, expected_turns: list[str]
) -> None:
    """Fails if the default endpointing commits a two-sentence line before the final for its
    last sentence arrives, splitting one caller line into two turns (vfix finding 2: LiveKit
    commits whatever finals it has once min_delay has passed since speech end)."""
    from receptionist.textmode.composition import Settings
    from receptionist.voice.composition import VoiceSettings

    default = VoiceSettings(text=Settings.for_tests()).endpointing
    endpointing = (
        default
        if min_delay_seconds is None
        else EndpointingSettings(min_delay_seconds, default.max_delay_seconds)
    )
    script = _two_sentence_line()
    async with running_session(script, endpointing=endpointing) as harness:
        script.begin()
        await harness.wait_until(
            lambda: len(harness.agent.turns_seen) >= len(expected_turns),
            timeout_seconds=4.0,
            what="the line's turns",
        )
        await asyncio.sleep(0.2)  # no further commit for the line
        assert harness.agent.turns_seen == expected_turns


def test_default_endpointing_min_delay_is_half_a_second() -> None:
    """Fails if the default `min_delay` drifts from 0.5 s: the tail-final fix (vfix) and the
    owner's ruling that 630-690 ms mid-line pauses stay turn boundaries (D2) both assume this
    exact value (vfix review M3)."""
    from receptionist.textmode.composition import Settings
    from receptionist.voice.composition import VoiceSettings

    endpointing = VoiceSettings(text=Settings.for_tests()).endpointing
    assert endpointing.min_delay_seconds == 0.5
    assert endpointing.max_delay_seconds == 3.0
