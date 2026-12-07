"""The run report: per-stage percentiles against the owner's budgets (voice design §6.5, §7.2)."""

import json

from receptionist.voice.harness.checks import CheckResult, LineTranscript, TurnStages
from receptionist.voice.harness.report import ScriptResult, build_report, render_report

PASSED = (CheckResult(name="expectation", passed=True, detail="ok"),)


def result(stage_rows, *, detector="local", script="saved_contact_message_en", lines=()):
    return ScriptResult(
        script=script,
        turn_detector=detector,
        checks=PASSED,
        turns=tuple(
            TurnStages(turn_index=index + 1, stages=stages, had_filler=False, is_first_reply=True)
            for index, stages in enumerate(stage_rows)
        ),
        lines=lines,
    )


def rows(end_to_end_ms, *, first_token_ms, tts_ms=150):
    return [
        {
            "caller_finished_to_first_audio_ms": value,
            "responder_first_token_ms": first_token_ms,
            "tts_first_audio_ms": tts_ms,
            "vad_end_ms": 150,
        }
        for value in end_to_end_ms
    ]


def test_report_fails_on_p95_over_budget_naming_stages():
    """Fails if a run whose end-to-end p95 exceeds 1,950 ms passes, or if its failure does
    not name the stages over budget (and only those), so the overrun can't be traced."""
    slow = result(rows([1_400, 1_600, 2_400, 2_600], first_token_ms=1_100))
    report = build_report([slow], started_at="2026-11-16T00:00:00Z")
    assert not report.passed
    failure = " ".join(report.failures)
    assert "local" in failure
    assert "end-to-end p95 2600 ms > 1950 ms" in failure
    assert "responder_first_token_ms" in failure
    assert "tts_first_audio_ms" not in failure and "vad_end_ms" not in failure
    summary = report.detectors[0]
    stage = {s.stage: s for s in summary.stages}
    assert (stage["responder_first_token_ms"].p50_ms, stage["responder_first_token_ms"].p95_ms) == (
        1_100,
        1_100,
    )
    assert stage["responder_first_token_ms"].over_budget
    assert not stage["tts_first_audio_ms"].over_budget
    assert "FAIL" in render_report(report)
    assert json.loads(report.model_dump_json())["passed"] is False

    fast = result(rows([700, 800, 900, 1_000], first_token_ms=600))
    passing = build_report([fast], started_at="2026-11-16T00:00:00Z")
    assert passing.passed, passing.failures
    assert passing.detectors[0].end_to_end.p50_ms == 800
    assert passing.detectors[0].stretch_p50_met is False  # 800 ms is not under 600 ms


def test_report_fails_without_end_to_end_samples_and_on_failed_script():
    """Fails if a run with no end-to-end measurement (nothing measured) or with a failing
    script is reported as passed."""
    unmeasured = build_report([result([{"vad_end_ms": 100}])], started_at="t")
    assert not unmeasured.passed
    assert "no end-to-end samples" in " ".join(unmeasured.failures)

    failed = result(rows([800], first_token_ms=500)).model_copy(
        update={"checks": (CheckResult(name="expectation", passed=False, detail="ended_by"),)}
    )
    report = build_report([failed], started_at="t")
    assert not report.passed
    assert "saved_contact_message_en" in " ".join(report.failures)


def test_report_puts_detectors_side_by_side_with_early_cutoffs():
    """Fails if a both-detector run merges local and cloud figures, or loses the early
    cut-off count the owner compares them on (design §6.9)."""
    split = (
        LineTranscript(
            script_text="Hi there", stt_text="Hi. There.", language="en", turns_committed=2
        ),
    )
    local = result(rows([800, 900], first_token_ms=500), detector="local")
    cloud = result(rows([1_000, 1_100], first_token_ms=500), detector="cloud", lines=split)
    report = build_report([local, cloud], started_at="t")
    by_detector = {summary.turn_detector: summary for summary in report.detectors}
    assert by_detector["local"].end_to_end.p95_ms == 900
    assert by_detector["cloud"].end_to_end.p95_ms == 1_100
    assert (by_detector["local"].early_cutoffs, by_detector["cloud"].early_cutoffs) == (0, 1)
    rendered = render_report(report)
    assert "local" in rendered and "cloud" in rendered and "early cut-offs" in rendered
    assert "Hi there" in rendered and "Hi. There." in rendered


def test_report_ignores_legacy_first_audio_but_rejects_unknown_stages():
    """Fails if the actor's legacy first_audio_ms (stored on every live agent turn, taken
    before speak) crashes the report, or if a truly unknown stage is silently dropped."""
    legacy = [dict(row, first_audio_ms=5) for row in rows([800], first_token_ms=500)]
    report = build_report([result(legacy)], started_at="t")
    assert report.passed, report.failures
    assert "first_audio_ms=5" in render_report(report)
    import pytest

    with pytest.raises(ValueError, match="made_up_ms"):
        build_report([result([{"made_up_ms": 1}])], started_at="t")


def test_report_counts_caller_stages_once_per_turn_and_flags_negative_samples():
    """Fails if a second agent line for the same caller turn (carrying copies of the caller's
    stages) is counted as another end-to-end sample, or if a negative stage sample (timestamps
    out of order) is silently mixed into the percentiles instead of being counted apart."""
    first = TurnStages(
        turn_index=1,
        stages={"caller_finished_to_first_audio_ms": 900, "stt_final_ms": -700},
        had_filler=False,
        is_first_reply=True,
    )
    second = TurnStages(
        turn_index=1,
        stages={"caller_finished_to_first_audio_ms": 6_000, "responder_first_token_ms": 700},
        had_filler=False,
        is_first_reply=False,
    )
    report = build_report(
        [result([]).model_copy(update={"turns": (first, second)})], started_at="t"
    )
    summary = report.detectors[0]
    assert (summary.end_to_end.samples, summary.end_to_end.p95_ms) == (1, 900)
    stage = {s.stage: s for s in summary.stages}
    assert (stage["stt_final_ms"].samples, stage["stt_final_ms"].negative_samples) == (0, 1)
    assert stage["responder_first_token_ms"].samples == 1  # not a caller stage: counted
    assert report.passed, report.failures


def test_report_barge_in_stops_come_from_the_call_and_stretch_reads_met():
    """Fails if call-level barge-in stops (review I2) are missing from the barge_in_stop_ms
    stage, double-counted with a stored turn's copy, or if the stretch goal prints as a
    Python bool instead of met / not met."""
    row = dict(rows([500], first_token_ms=300)[0], barge_in_stop_ms=150)
    stopped = result([row]).model_copy(update={"barge_in_stops_ms": (150, 90)})
    report = build_report([stopped], started_at="t")
    stage = {s.stage: s for s in report.detectors[0].stages}["barge_in_stop_ms"]
    assert (stage.samples, stage.p50_ms, stage.p95_ms) == (2, 90, 150)
    rendered = render_report(report)
    assert "stretch p50 < 600 ms: met" in rendered and "False" not in rendered


def test_pcm_latency_over_budget_cannot_be_hidden_by_fast_server_callbacks():
    """Fails if VAD/server estimates passing the gate conceal slow actual PCM playback."""
    from receptionist.voice.harness.timeline import MeasuredTurnTimeline

    measured = result(rows([800], first_token_ms=500)).model_copy(
        update={
            "timelines": (
                MeasuredTurnTimeline(
                    turn_index=1,
                    timestamps_seconds={"actual_speech_end": 10, "first_meaningful_audible": 13},
                ),
            )
        }
    )
    report = build_report([measured], started_at="t")
    assert not report.passed
    assert report.detectors[0].pcm_end_to_end.p95_ms == 3000
    assert "PCM speech-end to meaningful audible p95 3000" in " ".join(report.failures)


def test_pcm_report_counts_unanswered_turns_and_negative_samples():
    """Fails if missing replies or early cut-offs disappear from the PCM measurement counts."""
    from receptionist.voice.harness.timeline import MeasuredTurnTimeline

    measured = result(rows([800], first_token_ms=500)).model_copy(
        update={
            "timelines": (
                MeasuredTurnTimeline(turn_index=1, timestamps_seconds={"actual_speech_end": 10}),
                MeasuredTurnTimeline(
                    turn_index=2,
                    timestamps_seconds={
                        "actual_speech_end": 11,
                        "first_meaningful_audible": 10.8,
                    },
                ),
            )
        }
    )
    report = build_report([measured], started_at="t")
    summary = report.detectors[0]
    assert summary.pcm_end_to_end.samples == 0
    assert summary.pcm_end_to_end.negative_samples == 1
    assert summary.pcm_reply_unmeasured_turns == 1


def test_separate_filler_and_reply_are_one_turn_for_filler_rate():
    """Fails if separate filler and substantive utterances dilute a 100% filler rate to 50%."""
    measured = result(rows([1500], first_token_ms=500))
    filler = TurnStages(
        turn_index=1, stages={"first_audio_ms": 400}, had_filler=True, is_first_reply=False
    )
    measured = measured.model_copy(update={"turns": (filler, *measured.turns)})
    report = build_report([measured], started_at="t")
    assert report.detectors[0].filler_rate == 1.0
