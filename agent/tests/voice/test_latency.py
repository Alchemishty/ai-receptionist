"""Exact stage measurements; missing telemetry is absent, never invented."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from livekit.agents.metrics import EOUMetrics, TTSMetrics

from receptionist.adapters.fakes.call_runtime import FakeClock
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.ports.call_runtime import LlmCallRecorded
from receptionist.brain.ports.storage import LlmCallRecord
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId
from receptionist.voice.latency import STAGE_BUDGETS_MS, VoiceLatency


def collector() -> tuple[VoiceLatency, FakeClock, RecordingTracer]:
    clock, tracer = FakeClock(), RecordingTracer()
    return VoiceLatency(clock, tracer, CallId("call-1"), TimeoutConfig()), clock, tracer


def caller(latency: VoiceLatency, turn_index: int = 1) -> None:
    latency.record_caller_turn(
        turn_index,
        last_speech_frame_at_seconds=10.0,
        vad_ended_at_seconds=10.2,
        final_transcript_at_seconds=10.3,
        committed_at_seconds=10.5,
    )


async def test_voice_latency_computes_stages_from_timestamps() -> None:
    """Fails if stages use mismatched origins, units, rounding, or response-turn correlation."""
    latency, clock, _ = collector()
    caller(latency)
    latency.begin_utterance("u1", 1)
    clock.advance(11.2 - clock.monotonic_seconds())
    latency.record_first_audio("u1", 180)
    assert latency.take("u1") == {
        "vad_end_ms": 200,
        "endpointing_ms": 500,
        "stt_final_ms": 300,
        "tts_first_audio_ms": 180,
        "caller_finished_to_first_audio_ms": 1200,
    }
    assert latency.take("u1") == {}
    assert latency.take("unknown") == {}
    await latency.flush()


async def test_network_ms_omitted_when_unmeasurable() -> None:
    """Fails if vendor processing time is guessed or missing timestamps become zero latency."""
    latency, _, _ = collector()
    latency.begin_utterance("greeting", 0)
    latency.record_network(
        "greeting",
        request_sent_at_seconds=1.0,
        first_byte_at_seconds=1.2,
        vendor_processing_ms=None,
    )
    assert latency.take("greeting") == {}
    latency.begin_utterance("u1", 1)
    latency.record_network(
        "u1", request_sent_at_seconds=1.0, first_byte_at_seconds=1.2, vendor_processing_ms=120
    )
    assert latency.take("u1") == {"network_ms": 80}
    await latency.flush()


async def test_barge_in_stop_ms_recorded() -> None:
    """Fails if stop measures utterance completion instead of actual playback-stop notification."""
    latency, clock, _ = collector()
    latency.begin_utterance("u1", 1)
    clock.advance(2.0 - clock.monotonic_seconds())
    latency.record_barge_in("u1")
    clock.advance(2.15 - clock.monotonic_seconds())
    latency.record_playback_stopped("u1")
    clock.advance(3.0 - clock.monotonic_seconds())  # supervisor cleanup is later, not the stop time
    assert latency.take("u1") == {"barge_in_stop_ms": 150}
    await latency.flush()


async def test_stage_spans_emitted_with_budget() -> None:
    """Fails if stage spans lose call/turn correlation, units or the owner's budget."""
    latency, clock, tracer = collector()
    caller(latency)
    latency.begin_utterance("u1", 1)
    clock.advance(11.2 - clock.monotonic_seconds())
    latency.record_first_audio("u1", 180)
    stages = latency.take("u1")
    await latency.flush()
    assert {
        span.attributes["stage"]: span.attributes["ms"] for span in tracer.named("voice_stage")
    } == stages
    for span in tracer.named("voice_stage"):
        stage = span.attributes["stage"]
        assert span.attributes["call_id"] == "call-1"
        assert span.attributes["utterance_id"] == "u1"
        assert span.attributes["turn_index"] == 1
        assert span.attributes["budget_ms_max"] == STAGE_BUDGETS_MS[stage][1]
    assert STAGE_BUDGETS_MS == {
        "vad_end_ms": (100, 300),
        "endpointing_ms": (100, 300),
        "stt_final_ms": (150, 400),
        "responder_first_token_ms": (300, 800),
        "tts_first_audio_ms": (100, 300),
        "network_ms": (50, 150),
        "caller_finished_to_first_audio_ms": (700, 1950),
        "barge_in_stop_ms": (0, 200),
    }


async def test_filler_and_later_sentences_do_not_replace_reply_first_audio() -> None:
    """Fails if a prefix/filler satisfies reply latency or a second sentence overwrites it."""
    latency, clock, _ = collector()
    caller(latency)
    latency.begin_utterance("u1", 1)
    clock.advance(10.8 - clock.monotonic_seconds())
    latency.record_first_audio("u1", 80, is_reply=False)
    clock.advance(11.5 - clock.monotonic_seconds())
    latency.record_first_audio("u1", 140)
    clock.advance(12.0 - clock.monotonic_seconds())
    latency.record_first_audio("u1", 99)
    stages = latency.take("u1")
    assert stages["tts_first_audio_ms"] == 140
    assert stages["caller_finished_to_first_audio_ms"] == 1500
    await latency.flush()


async def test_late_metrics_never_attach_to_a_newer_utterance() -> None:
    """Fails if delayed SDK metrics resurrect consumed timings or contaminate the active reply."""
    latency, _, _ = collector()
    caller(latency)
    latency.begin_utterance("u1", 1)
    latency.begin_utterance("u2", 2)
    latency.take("u1")
    latency.record_metrics(
        "u1",
        EOUMetrics(
            timestamp=0,
            end_of_utterance_delay=0.6,
            transcription_delay=0.4,
            on_user_turn_completed_delay=0,
        ),
    )
    assert latency.take("u1") == {}
    assert latency.take("u2") == {}
    await latency.flush()


async def test_sdk_metrics_and_llm_row_feed_explicit_utterance() -> None:
    """Fails if TTS vendor first-byte latency is confused with speaker audio or LLM roles mix."""
    latency, clock, tracer = collector()
    latency.begin_utterance("u1", 1)
    latency.record_metrics(
        "u1",
        EOUMetrics(
            timestamp=0,
            end_of_utterance_delay=0.4,
            transcription_delay=0.3,
            on_user_turn_completed_delay=0,
        ),
    )
    latency.record_metrics(
        "u1",
        TTSMetrics(
            timestamp=0,
            label="fake",
            request_id="tts1",
            ttfb=0.1,
            duration=0.5,
            audio_duration=1,
            cancelled=False,
            characters_count=10,
            streamed=True,
        ),
    )
    row = LlmCallRecord(
        "llm-1",
        "responder",
        "model",
        "prompt",
        None,
        "",
        (),
        None,
        "ok",
        None,
        900,
        600,
        1,
        1,
        0,
        False,
        datetime.now(UTC),
    )
    latency.record_llm_call("u1", LlmCallRecorded(replace(row, role="post_call", first_token_ms=1)))
    latency.record_llm_call("u1", LlmCallRecorded(replace(row, first_token_ms=None)))
    latency.record_llm_call("u1", LlmCallRecorded(row))
    clock.advance(1 - clock.monotonic_seconds())
    latency.record_first_audio("u1", 160)
    assert latency.take("u1") == {
        "endpointing_ms": 400,
        "stt_final_ms": 300,
        "responder_first_token_ms": 600,
        "tts_first_audio_ms": 160,
    }
    await latency.flush()
    [tts_span] = [
        span
        for span in tracer.named("voice_stage")
        if span.attributes["stage"] == "tts_first_audio_ms"
    ]
    assert tts_span.attributes["vendor_first_byte_ms"] == 100


async def test_missing_timestamps_and_filler_audio_never_fabricate_stages() -> None:
    """Fails if missing VAD/STT data or filler-only audio looks like a measured reply."""
    latency, _, _ = collector()
    latency.record_caller_turn(
        1,
        last_speech_frame_at_seconds=None,
        vad_ended_at_seconds=None,
        final_transcript_at_seconds=None,
        committed_at_seconds=10,
    )
    latency.begin_utterance("u1", 1)
    latency.record_first_audio("u1", 100, is_reply=False)
    latency.record_playback_stopped("u1")  # no barge-in, so no stop latency
    latency.record_metrics(
        "u1",
        EOUMetrics(
            timestamp=0,
            end_of_utterance_delay=0,
            transcription_delay=0,
            on_user_turn_completed_delay=0,
        ),
    )
    assert latency.take("u1") == {}
    await latency.flush()


async def test_utterance_keeps_original_caller_when_later_turn_arrives() -> None:
    """Fails if a barge-in or late metric switches the older reply to the latest caller turn."""
    latency, clock, _ = collector()
    caller(latency)
    latency.begin_utterance("u1", 1)
    latency.record_caller_turn(
        2,
        last_speech_frame_at_seconds=20,
        vad_ended_at_seconds=20.2,
        final_transcript_at_seconds=20.3,
        committed_at_seconds=20.5,
    )
    clock.advance(21 - clock.monotonic_seconds())
    latency.record_first_audio("u1", 100)
    assert latency.take("u1")["caller_finished_to_first_audio_ms"] == 11000
    await latency.flush()


async def test_input_errors_name_the_bad_timing_and_utterance() -> None:
    """Fails if bad timing origins or unbound/duplicate utterances become plausible output."""
    latency, _, _ = collector()
    with pytest.raises(ValueError, match=r"u-missing.*begin_utterance"):
        latency.record_first_audio("u-missing", 100)
    latency.begin_utterance("u1", 1)
    with pytest.raises(ValueError, match=r"u1.*already"):
        latency.begin_utterance("u1", 1)
    with pytest.raises(ValueError, match="tts_first_audio_ms"):
        latency.record_first_audio("u1", -1)
    with pytest.raises(ValueError, match="network_ms"):
        latency.record_network(
            "u1", request_sent_at_seconds=1, first_byte_at_seconds=1.1, vendor_processing_ms=200
        )
    with pytest.raises(ValueError, match="last_speech_frame_at_seconds"):
        latency.record_caller_turn(
            1,
            last_speech_frame_at_seconds=float("nan"),
            vad_ended_at_seconds=1,
            final_transcript_at_seconds=1,
            committed_at_seconds=1,
        )
    assert latency.take("u1") == {}
    await latency.flush()


async def test_span_failure_is_bounded_logged_and_does_not_block_take() -> None:
    """Fails if unavailable trace storage blocks the call's synchronous latency read."""
    import asyncio
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from structlog.testing import capture_logs

    from receptionist.adapters.fakes.tracing import RecordedSpan

    class HungTracer(RecordingTracer):
        @asynccontextmanager
        async def span(self, name, **attributes) -> AsyncIterator[RecordedSpan]:
            await asyncio.get_running_loop().create_future()
            yield RecordedSpan(name, attributes)

    latency = VoiceLatency(
        FakeClock(), HungTracer(), CallId("call-1"), TimeoutConfig(db_background_write_ms=20)
    )
    latency.begin_utterance("u1", 0)
    latency.record_first_audio("u1", 100)
    with capture_logs() as logs:
        assert latency.take("u1") == {"tts_first_audio_ms": 100}
        await asyncio.wait_for(latency.flush(), 0.2)
    assert logs == [
        {
            "event": "voice_latency_span_failed",
            "call_id": "call-1",
            "utterance_id": "u1",
            "error_type": "TimeoutError",
            "log_level": "warning",
        }
    ]


async def test_voice_latency_shared_contract() -> None:
    """Fails if voice disagrees with the fake about consuming per-utterance stages."""
    from tests.contracts.latency_contract import contract_take_returns_and_forgets_stages

    latency, _, _ = collector()
    latency.begin_utterance("u1", 0)
    latency.record_first_audio("u1", 180)
    contract_take_returns_and_forgets_stages(latency)
    await latency.flush()


async def test_tts_diagnostic_uses_first_reply_not_filler_or_second_sentence() -> None:
    """Fails if another sentence's TTS inference is presented alongside first-reply playout."""
    latency, _, tracer = collector()
    latency.begin_utterance("u1", 0)
    metric = TTSMetrics(
        timestamp=0,
        label="fake",
        request_id="tts1",
        ttfb=0.1,
        duration=0.5,
        audio_duration=1,
        cancelled=False,
        characters_count=10,
        streamed=True,
    )
    latency.record_metrics("u1", replace_tts(metric, 0.9), is_reply=False)
    latency.record_metrics("u1", metric)
    latency.record_first_audio("u1", 160)
    latency.record_metrics("u1", replace_tts(metric, 0.8))
    assert latency.take("u1") == {"tts_first_audio_ms": 160}
    await latency.flush()
    assert tracer.named("voice_stage")[0].attributes["vendor_first_byte_ms"] == 100


def replace_tts(metric: TTSMetrics, ttfb_seconds: float) -> TTSMetrics:
    return metric.model_copy(update={"ttfb": ttfb_seconds})


@pytest.mark.parametrize("field", ["ttfb", "end_of_utterance_delay", "transcription_delay"])
async def test_nonfinite_sdk_timing_fails_naming_field(field: str) -> None:
    """Fails if corrupt SDK metrics are silently dropped or emitted as valid measurements."""
    latency, _, _ = collector()
    latency.begin_utterance("u1", 0)
    if field == "ttfb":
        metric = TTSMetrics(
            timestamp=0,
            label="fake",
            request_id="tts1",
            ttfb=float("nan"),
            duration=0.5,
            audio_duration=1,
            cancelled=False,
            characters_count=10,
            streamed=True,
        )
    else:
        metric = EOUMetrics(
            timestamp=0,
            end_of_utterance_delay=0.4,
            transcription_delay=0.3,
            on_user_turn_completed_delay=0,
        ).model_copy(update={field: float("nan")})
    with pytest.raises(ValueError, match=field):
        latency.record_metrics("u1", metric)


@pytest.mark.parametrize(
    ("vad_end_seconds", "commit_seconds", "field"),
    [
        (9.0, 11.0, "vad_ended_at_seconds"),
        (10.2, 9.0, "committed_at_seconds"),
    ],
)
async def test_impossible_vad_or_commit_order_rejected_atomically(
    vad_end_seconds: float, commit_seconds: float, field: str
) -> None:
    """Fails if invalid causal timestamps publish negative stages or overwrite valid caller data."""
    latency, _, _ = collector()
    caller(latency)
    with pytest.raises(ValueError, match=field):
        latency.record_caller_turn(
            1,
            last_speech_frame_at_seconds=10,
            vad_ended_at_seconds=vad_end_seconds,
            final_transcript_at_seconds=10.3,
            committed_at_seconds=commit_seconds,
        )
    latency.begin_utterance("u1", 1)
    assert latency.take("u1") == {"vad_end_ms": 200, "endpointing_ms": 500, "stt_final_ms": 300}
    await latency.flush()


async def test_stt_final_before_physical_speech_end_keeps_measured_overlap() -> None:
    """Fails if valid STT overlap is clamped to zero or rejected with impossible VAD ordering."""
    latency, _, _ = collector()
    latency.record_caller_turn(
        1,
        last_speech_frame_at_seconds=10,
        vad_ended_at_seconds=10.2,
        final_transcript_at_seconds=9.9,
        committed_at_seconds=10.5,
    )
    latency.begin_utterance("u1", 1)
    assert latency.take("u1") == {"vad_end_ms": 200, "endpointing_ms": 500, "stt_final_ms": -100}
    await latency.flush()


async def test_barge_in_stop_kept_for_the_call_when_no_turn_is_stored() -> None:
    """Fails if a barge-in stop is lost when its utterance stores no turn (an interrupted
    line with no fully played sentence: the actor writes no agent turn, so `take` alone
    drops it), or if a repeated stop is counted twice (review I2)."""
    latency, clock, _ = collector()
    latency.begin_utterance("greeting", 0)
    clock.advance(2.0 - clock.monotonic_seconds())
    latency.record_barge_in("greeting")
    clock.advance(2.12 - clock.monotonic_seconds())
    latency.record_playback_stopped("greeting")
    latency.record_playback_stopped("greeting")
    latency.take("greeting")  # consumed at UtteranceEnded; no turn is written
    assert latency.barge_in_stops_ms == (120,)
    await latency.flush()
