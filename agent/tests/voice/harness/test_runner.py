"""The runner on the production voice composition with offline plugins (no network)."""

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole
from receptionist.core.config import TimeoutConfig
from receptionist.core.models import EndedBy, Resolution
from receptionist.textmode.composition import Settings
from receptionist.voice.composition import VoicePlugins, VoiceSettings
from receptionist.voice.harness.caller_audio import CallerAudioCache
from receptionist.voice.harness.runner import HarnessVendors, run_script
from receptionist.voice.harness.script import CallScript, Expectation, HangUp, Say, StaySilent
from receptionist.voice.session_options import EndpointingSettings
from tests.voice.fake_plugins import CallerScript, FakeSTT, FakeTTS, FakeTurnDetector, FakeVAD

UNKNOWN_NUMBER = "+919876500077"


class FakeTranscriber:
    def __init__(self, text="Hi, this is Aaditya's AI assistant, answering for him.") -> None:
        self.text = text
        self.heard_samples: list[int] = []

    async def __call__(self, audio):
        self.heard_samples.append(audio.samples_per_channel)
        return self.text


async def _tone(text, language):
    return (3_000).to_bytes(2, "little", signed=True) * 2_400


def _vendors(tmp_path, transcriber):
    cache = CallerAudioCache(
        tmp_path, _tone, voice_id="caller-voice", model="fake-model", sample_rate_hz=24_000
    )
    return HarnessVendors(cache, transcriber)


def _plugins():
    silent = CallerScript([])  # the fake VAD/STT hear no caller speech
    return VoicePlugins(
        FakeSTT(silent), FakeTTS(seconds_per_char=0.005), FakeVAD(silent), FakeTurnDetector()
    )


@pytest.fixture
def settings(monkeypatch):
    model = FakeChatModel(structured={ModelRole.SCREENER: []})
    monkeypatch.setattr("receptionist.textmode.composition.build_model", lambda *_: model)
    return VoiceSettings(
        text=Settings(database=None, timeouts=TimeoutConfig(silence_prompt_seconds=0.15)),
        vendor_connect_seconds=0.5,
        endpointing=EndpointingSettings(0.05, 0.1),
    )


def _script(steps, expect, *, blocked=False):
    return CallScript(
        name="offline", caller_number=UNKNOWN_NUMBER, steps=steps, expect=expect, blocked=blocked
    )


async def test_runner_hears_greeting_and_checks_the_stored_call(settings, tmp_path):
    """Fails if the runner does not drive the real composition (greeting heard by the ear,
    scripted hang-up ends the call), or misreads the stored call, the disclosure or the
    stage data into its result."""
    transcriber = FakeTranscriber()
    script = _script(
        (StaySilent(seconds=0.8), HangUp()),
        Expectation(
            resolution=Resolution.UNRESOLVED,
            ended_by=EndedBy.CALLER_HUNG_UP,
            saved_message=False,
            owner_rung=False,
        ),
    )
    result = await run_script(
        script, settings, "local", vendors=_vendors(tmp_path, transcriber), plugins=_plugins()
    )
    assert result.error is None
    assert {check.name: check.passed for check in result.checks} == {
        "expectation": True,
        "disclosure_heard_first": True,
        "no_overlap_beyond_200ms": True,
        "no_dead_air_beyond_2000ms": True,
        "barge_in_stop_within_200ms": True,  # no SayOver step: nothing to measure
    }, result.checks
    assert result.passed
    assert len(transcriber.heard_samples) == 1 and transcriber.heard_samples[0] > 0
    assert result.turn_detector == "local" and result.call_id
    assert result.lines == ()  # no caller line was spoken
    assert "Aaditya Kulkarni" in result.caller_keyterms
    # Each stored line carries its language, so a wrong-language reply shows in the report.
    assert result.transcript[0] == "agent[en]: Hello?"
    assert result.transcript[1].startswith("agent[en]: This is Aaditya's AI assistant")


async def test_runner_blocked_script_reads_no_caller_audio(settings, tmp_path):
    """Fails if a blocked number's call reads the caller line or plays audio, or the runner
    cannot seed the owner's block before the call."""
    transcriber = FakeTranscriber()
    script = _script(
        (Say(text="Hello? Is this Aditya?", language="en"),),
        Expectation(
            resolution=Resolution.BLOCKED,
            ended_by=EndedBy.AGENT,
            saved_message=False,
            owner_rung=False,
            answered=False,
        ),
        blocked=True,
    )
    result = await run_script(
        script, settings, "local", vendors=_vendors(tmp_path, transcriber), plugins=_plugins()
    )
    assert result.passed, result.checks
    assert transcriber.heard_samples == []
    assert result.turns == () and result.lines == ()


async def test_runner_ends_a_call_that_never_finishes(settings, tmp_path):
    """Fails if a call that outlives the runner's limit hangs the run, or is reported as
    passed instead of carrying the runner's error."""
    script = _script(
        (StaySilent(seconds=60),),
        Expectation(
            resolution=Resolution.UNRESOLVED,
            ended_by=EndedBy.CALLER_HUNG_UP,
            saved_message=False,
            owner_rung=False,
        ),
    )
    result = await run_script(
        script,
        settings,
        "local",
        vendors=_vendors(tmp_path, FakeTranscriber()),
        plugins=_plugins(),
        max_call_seconds=0.5,
    )
    assert not result.passed
    assert result.error == "call still live after 0.5 s; hung up by the runner"


@pytest.mark.parametrize(
    "busy_field", ["current", "queued", "pending_retry", "running_screenings", None]
)
def test_scripted_caller_waits_past_screening_filler(busy_field):
    """Fails if the caller starts its next line after filler while its real reply is pending."""
    from types import SimpleNamespace

    from receptionist.voice.harness.runner import _receptionist_busy

    state = SimpleNamespace(
        floor=SimpleNamespace(current=None, queued=None, pending_retry=None),
        phase=SimpleNamespace(running_screenings=frozenset()),
    )
    if busy_field == "running_screenings":
        state.phase.running_screenings = frozenset({1})
    elif busy_field is not None:
        setattr(state.floor, busy_field, object())
    call = SimpleNamespace(actor=SimpleNamespace(state=state))
    assert _receptionist_busy(call) is (busy_field is not None)
