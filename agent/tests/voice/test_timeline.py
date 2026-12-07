"""Monotonic milestone correlation and PCM evidence must stay distinct from estimates."""

import pytest
from livekit import rtc

from receptionist.adapters.fakes.call_runtime import FakeClock
from receptionist.core.fixed_lines import fixed_lines
from receptionist.voice.harness.checks import CallerLine, TimeInterval
from receptionist.voice.harness.ear import PlayedFrame
from receptionist.voice.harness.timeline import measure_timelines
from receptionist.voice.timeline import VoiceTimeline
from tests.core.factories import OWNER


def test_timeline_uses_one_clock_and_excludes_filler_from_meaningful_playback() -> None:
    """Fails if filler wins meaningful timing, a later reply overwrites it, or clocks mix."""
    clock = FakeClock()
    timeline = VoiceTimeline(clock)
    timeline.record(1, "turn_committed")
    timeline.begin_reply("u1", 1)
    clock.advance(0.4)
    timeline.playback("u1", meaningful=False)
    clock.advance(2)
    timeline.playback("u1", meaningful=True)
    clock.advance(1)
    timeline.playback("u1", meaningful=True)
    times = timeline.turns[1].timestamps_seconds
    assert times["server_first_reply_playback"] - times["server_first_playback"] == 2
    assert times["server_first_reply_playback"] - times["turn_committed"] == pytest.approx(2.4)
    assert timeline.snapshot()[0]["turn_index"] == 1


def test_pcm_evidence_uses_actual_speech_end_and_skips_silent_tts_padding() -> None:
    """Fails if VAD estimate, filler, or leading silent PCM replaces actual audible latency."""
    timeline = VoiceTimeline(FakeClock())
    for name, timestamp in {
        "vad_estimated_speech_end": 9.8,
        "turn_committed": 10.5,
        "server_first_playback": 10.6,
        "server_first_reply_playback": 12,
        "server_first_reply_playback_ended": 13,
    }.items():
        timeline.record(1, name, timestamp)
    silence = rtc.AudioFrame(bytes(480), 24000, 1, 240)
    speech = rtc.AudioFrame((3000).to_bytes(2, "little", signed=True) * 240, 24000, 1, 240)
    [measured] = measure_timelines(
        list(timeline.turns.values()),
        [CallerLine("Hello", "en", TimeInterval(9, 10))],
        [PlayedFrame(10.6, speech), PlayedFrame(12, silence), PlayedFrame(12.1, speech)],
    )
    assert measured.actual_speech_end_to_first_audible_ms == 2100
    assert measured.timestamps_seconds["actual_speech_end"] == 10
    assert measured.timestamps_seconds["vad_estimated_speech_end"] == 9.8


def test_missing_playback_evidence_stays_unmeasured() -> None:
    """Fails if an unanswered or interrupted turn acquires an invented audible response."""
    timeline = VoiceTimeline(FakeClock())
    timeline.record(1, "turn_committed", 10.5)
    [measured] = measure_timelines(list(timeline.turns.values()), [], [])
    assert measured.actual_speech_end_to_first_audible_ms is None


@pytest.mark.parametrize(
    "sentence",
    [
        "One moment.",
        "Sure, one moment.",
        "Let me check that.",
        "एक पल।",
        "ठीक है।",
        *(f for language in ("en", "hi") for f in fixed_lines(language, OWNER).fillers),
    ],
)
def test_standalone_waits_do_not_count_as_meaningful_audio(sentence: str) -> None:
    """Fails if a generated waiting phrase can satisfy the useful-response latency gate."""
    from receptionist.voice.timeline import is_waiting_sentence

    assert is_waiting_sentence(sentence)


@pytest.mark.parametrize(
    "sentence", ["Who is calling?", "I can take a message.", "Thank you, goodbye."]
)
def test_substantive_questions_offers_and_closings_remain_measured(sentence: str) -> None:
    """Fails if content is excluded merely because it is short or a fixed closing."""
    from receptionist.voice.timeline import is_waiting_sentence

    assert not is_waiting_sentence(sentence)


def test_audible_boundary_skips_silence_inside_a_vendor_frame() -> None:
    """Fails if leading silence in a large vendor frame counts as audible speech."""
    from receptionist.voice.harness.timeline import _audible_at_seconds

    pcm = bytes(2400) + (3000).to_bytes(2, "little", signed=True) * 1200
    frame = PlayedFrame(10, rtc.AudioFrame(pcm, 24000, 1, 2400))
    assert _audible_at_seconds(frame) == pytest.approx(10.05)


def test_waiting_dispatch_does_not_move_useful_reply_dispatch_earlier() -> None:
    """Fails if a screening filler is presented as authorization of a useful reply."""
    clock = FakeClock()
    timeline = VoiceTimeline(clock)
    timeline.begin_reply("filler", 1, meaningful=False)
    clock.advance(2)
    timeline.begin_reply("reply", 1)
    times = timeline.turns[1].timestamps_seconds
    assert times["reply_dispatched"] - times["waiting_dispatched"] == 2


async def test_raw_turn_milestones_are_persisted_with_clock_and_source_labels() -> None:
    """Fails if incomplete turns lose their timeline or an SDK estimate claims actual speech end."""
    from receptionist.adapters.fakes.tracing import RecordingTracer
    from receptionist.core.config import TimeoutConfig
    from receptionist.core.ids import CallId
    from receptionist.voice.latency import VoiceLatency
    from receptionist.voice.observation import VoiceObservation

    clock, tracer = FakeClock(), RecordingTracer()
    observation = VoiceObservation(clock)
    observation.latency = VoiceLatency(clock, tracer, CallId("call-1"), TimeoutConfig())
    observation.timeline.record(1, "turn_committed", 10.5)
    observation.timeline.record(1, "vad_detected", 10.3)
    await observation.flush()
    [span] = tracer.named("voice_turn_timeline")
    assert span.attributes == {
        "call_id": "call-1",
        "turn_index": 1,
        "clock": "process_monotonic",
        "speech_end_source": "sdk_wall_time_estimate",
        "playback_source": "server_output_callback",
        "turn_committed_at_seconds": 10.5,
        "vad_detected_at_seconds": 10.3,
    }


async def test_interrupted_first_sentence_keeps_its_audible_measurement_window() -> None:
    """Fails if a caller hangup or barge-in erases first audio that was already audible."""
    import asyncio
    from types import SimpleNamespace

    from receptionist.voice.observation import VoiceObservation, VoiceSpeech

    clock = FakeClock()
    observation = VoiceObservation(clock)
    speech = VoiceSpeech(observation)
    observation.timeline.begin_reply("u1", 1)
    speech.actor = SimpleNamespace(
        state=SimpleNamespace(phase=SimpleNamespace(caller_file=None, language="en"))
    )

    class InterruptedOutput:
        async def speak(self, utterance_id, sentence):
            clock.advance(0.1)
            speech.first_audio(utterance_id, 100)
            clock.advance(0.2)
            raise asyncio.CancelledError

    speech.delegate = InterruptedOutput()
    with pytest.raises(asyncio.CancelledError):
        await speech.speak("u1", "How can I help?")
    times = observation.timeline.turns[1].timestamps_seconds
    assert times["server_first_reply_playback_ended"] - times[
        "server_first_reply_playback"
    ] == pytest.approx(0.2)
