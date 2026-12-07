"""The run report (voice design §6.5, §7.2): per-script results and per-detector aggregates.

Latency is reported per stage against `STAGE_BUDGETS_MS`. The run fails when end-to-end
(`caller_finished_to_first_audio_ms`) p95 exceeds 1,950 ms, naming the stages whose p95 is
over budget; it also fails with no end-to-end samples, or when any script fails.
Percentiles use the nearest-rank method, so with few samples p95 is the largest value.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, computed_field

from receptionist.voice.harness.checks import (
    CALLER_STAGES,
    CheckResult,
    LineTranscript,
    TurnStages,
)
from receptionist.voice.harness.timeline import MeasuredTurnTimeline
from receptionist.voice.latency import STAGE_BUDGETS_MS

END_TO_END_STAGE = "caller_finished_to_first_audio_ms"
END_TO_END_BUDGET_MS = STAGE_BUDGETS_MS[END_TO_END_STAGE][1]  # 1,950 ms (owner)
BARGE_IN_STAGE = "barge_in_stop_ms"
STRETCH_P50_MS = 600  # the owner's stretch goal, reported, never failed on
# Stored on every agent turn but not a voice stage: the actor's legacy first_audio_ms is
# taken before SpeechOutput.speak (architecture: Local voice console). Shown per turn only.
UNBUDGETED_STAGES = frozenset({"first_audio_ms"})
type TurnDetectorChoice = Literal["local", "cloud"]


class ScriptResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    script: str
    turn_detector: TurnDetectorChoice
    repeat_index: int = 0
    call_id: str | None = None
    checks: tuple[CheckResult, ...]
    turns: tuple[TurnStages, ...] = ()
    lines: tuple[LineTranscript, ...] = ()
    timelines: tuple[MeasuredTurnTimeline, ...] = ()
    inter_sentence_gaps_ms: tuple[int, ...] = ()
    speculative_hits: int = 0
    speculative_misses: int = 0
    caller_keyterms: tuple[str, ...] = ()
    transcript: tuple[str, ...] = ()  # "agent[en]: ..." / "caller[hi]: ..." as stored
    # Every measured barge-in stop of the call (the stage's only source; stored turn copies
    # are not counted, and lines with no fully played sentence store no turn at all).
    barge_in_stops_ms: tuple[int, ...] = ()
    error: str | None = None  # the run itself broke (not a failed check)

    @computed_field  # type: ignore[prop-decorator]  # pydantic's documented property form
    @property
    def passed(self) -> bool:
        return self.error is None and all(check.passed for check in self.checks)

    @computed_field  # type: ignore[prop-decorator]  # pydantic's documented property form
    @property
    def early_cutoffs(self) -> int:
        return sum(line.turns_committed > 1 for line in self.lines)


class StageSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    stage: str
    samples: int
    # Negative values mean the measurement's timestamps were out of order (for example a
    # final transcript for an earlier segment of a line). Counted, not used in percentiles.
    negative_samples: int
    p50_ms: int | None
    p95_ms: int | None
    budget_min_ms: int
    budget_max_ms: int

    @computed_field  # type: ignore[prop-decorator]  # pydantic's documented property form
    @property
    def over_budget(self) -> bool:
        return self.p95_ms is not None and self.p95_ms > self.budget_max_ms


class DetectorSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    turn_detector: TurnDetectorChoice
    scripts_passed: int
    scripts_run: int
    stages: tuple[StageSummary, ...]
    end_to_end: StageSummary
    pcm_end_to_end: StageSummary
    pcm_reply_unmeasured_turns: int
    stretch_p50_met: bool | None
    filler_rate: float | None
    speculative_hit_rate: float | None
    inter_sentence_gap_p50_ms: int | None
    inter_sentence_gap_p95_ms: int | None
    early_cutoffs: int
    latency_failure: str | None


class RunReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    started_at: str
    scripts: tuple[ScriptResult, ...]
    detectors: tuple[DetectorSummary, ...]
    failures: tuple[str, ...]

    @computed_field  # type: ignore[prop-decorator]  # pydantic's documented property form
    @property
    def passed(self) -> bool:
        return not self.failures


def percentile_ms(values: Sequence[int], percent: int) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percent / 100 * len(ordered)) - 1)]


def _stage(stage: str, turns: Sequence[TurnStages]) -> StageSummary:
    budget_min_ms, budget_max_ms = STAGE_BUDGETS_MS[stage]
    counted = [
        turn.stages[stage]
        for turn in turns
        if stage in turn.stages and (turn.is_first_reply or stage not in CALLER_STAGES)
    ]
    values = [value for value in counted if value >= 0]
    return StageSummary(
        stage=stage,
        samples=len(values),
        negative_samples=len(counted) - len(values),
        p50_ms=percentile_ms(values, 50),
        p95_ms=percentile_ms(values, 95),
        budget_min_ms=budget_min_ms,
        budget_max_ms=budget_max_ms,
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 3) if denominator else None


def summarize(detector: TurnDetectorChoice, results: Sequence[ScriptResult]) -> DetectorSummary:
    turns = [turn for result in results for turn in result.turns]
    unknown = (
        {stage for turn in turns for stage in turn.stages}
        - set(STAGE_BUDGETS_MS)
        - UNBUDGETED_STAGES
    )
    if unknown:
        raise ValueError(f"turn stages: no budget for {sorted(unknown)}")
    stops = [
        TurnStages(
            turn_index=0, stages={BARGE_IN_STAGE: stop}, had_filler=False, is_first_reply=False
        )
        for result in results
        for stop in result.barge_in_stops_ms
    ]
    stages = tuple(
        _stage(stage, stops if stage == BARGE_IN_STAGE else turns)
        for stage in STAGE_BUDGETS_MS
        if stage != END_TO_END_STAGE
    )
    end_to_end = _stage(END_TO_END_STAGE, turns)
    pcm_values = [
        timeline.actual_speech_end_to_first_audible_ms
        for result in results
        for timeline in result.timelines
    ]
    measured_pcm = [value for value in pcm_values if value is not None and value >= 0]
    pcm_end_to_end = StageSummary(
        stage="actual_speech_end_to_first_audible_ms",
        samples=len(measured_pcm),
        negative_samples=sum(value is not None and value < 0 for value in pcm_values),
        p50_ms=percentile_ms(measured_pcm, 50),
        p95_ms=percentile_ms(measured_pcm, 95),
        budget_min_ms=700,
        budget_max_ms=END_TO_END_BUDGET_MS,
    )
    replies = {turn.turn_index for turn in turns if turn.is_first_reply or turn.had_filler}
    filled_replies = {turn.turn_index for turn in turns if turn.had_filler}
    hits = sum(result.speculative_hits for result in results)
    misses = sum(result.speculative_misses for result in results)
    gaps = [gap for result in results for gap in result.inter_sentence_gaps_ms]
    if end_to_end.p95_ms is None:
        latency_failure: str | None = f"{detector}: no end-to-end samples ({END_TO_END_STAGE})"
    elif end_to_end.p95_ms > END_TO_END_BUDGET_MS:
        over = [
            f"{s.stage} p95 {s.p95_ms} ms > {s.budget_max_ms} ms" for s in stages if s.over_budget
        ]
        latency_failure = (
            f"{detector}: end-to-end p95 {end_to_end.p95_ms} ms > {END_TO_END_BUDGET_MS} ms; "
            f"stages over budget: {', '.join(over) or 'none (the overrun is between stages)'}"
        )
    else:
        latency_failure = None
    if pcm_end_to_end.over_budget:
        latency_failure = (
            (latency_failure + "; " if latency_failure else "")
            + f"{detector}: PCM speech-end to meaningful audible p95 "
            + f"{pcm_end_to_end.p95_ms} ms > {END_TO_END_BUDGET_MS} ms"
        )
    return DetectorSummary(
        turn_detector=detector,
        scripts_passed=sum(result.passed for result in results),
        scripts_run=len(results),
        stages=stages,
        end_to_end=end_to_end,
        pcm_end_to_end=pcm_end_to_end,
        pcm_reply_unmeasured_turns=sum(value is None for value in pcm_values),
        stretch_p50_met=None if end_to_end.p50_ms is None else end_to_end.p50_ms < STRETCH_P50_MS,
        filler_rate=_ratio(len(filled_replies), len(replies)),
        speculative_hit_rate=_ratio(hits, hits + misses),
        inter_sentence_gap_p50_ms=percentile_ms(gaps, 50),
        inter_sentence_gap_p95_ms=percentile_ms(gaps, 95),
        early_cutoffs=sum(result.early_cutoffs for result in results),
        latency_failure=latency_failure,
    )


def build_report(results: Sequence[ScriptResult], started_at: str) -> RunReport:
    if not results:
        raise ValueError("build_report: no script results")
    detectors: list[TurnDetectorChoice] = [
        choice for choice in ("local", "cloud") if any(r.turn_detector == choice for r in results)
    ]
    summaries = tuple(
        summarize(choice, [r for r in results if r.turn_detector == choice]) for choice in detectors
    )
    failures = [
        f"{r.turn_detector}/{r.script}#{r.repeat_index}: "
        + (r.error or "; ".join(f"{c.name}: {c.detail}" for c in r.checks if not c.passed))
        for r in results
        if not r.passed
    ]
    failures += [s.latency_failure for s in summaries if s.latency_failure is not None]
    return RunReport(
        started_at=started_at, scripts=tuple(results), detectors=summaries, failures=tuple(failures)
    )


def _ms(value: int | float | None) -> str:
    return "-" if value is None else f"{value}"


def _met(value: bool | None) -> str:
    return "unmeasured" if value is None else ("met" if value else "not met")


def render_report(report: RunReport) -> str:
    out: list[str] = [
        f"Scripted audio calls, started {report.started_at}",
        "caller_finished_to_first_audio_ms: VAD-estimated end -> server playback callback.",
        "actual_speech_end_to_first_audible_ms: caller PCM end -> meaningful reply PCM.",
        "Stages overlap; do not sum them. Missing PCM replies remain unmeasured.",
        "",
    ]
    for result in report.scripts:
        verdict = "PASS" if result.passed else "FAIL"
        out.append(
            f"{verdict} {result.turn_detector}/{result.script}#{result.repeat_index}"
            f" call {result.call_id or '-'}"
        )
        if result.error:
            out.append(f"    error: {result.error}")
        for check in result.checks:
            out.append(f"    [{'ok' if check.passed else 'FAIL'}] {check.name}: {check.detail}")
        for spoken in result.transcript:
            out.append(f"    {spoken}")
        for timeline in result.timelines:
            out.append(f"    timeline turn {timeline.turn_index}: {timeline.model_dump_json()}")
        for line in result.lines:
            cut = " (EARLY CUT-OFF)" if line.turns_committed > 1 else ""
            out.append(f"    script: {line.script_text}")
            out.append(f"    stt:    {line.stt_text or '(nothing committed)'}{cut}")
        for turn in result.turns:
            stages = ", ".join(f"{name}={value}" for name, value in turn.stages.items())
            filler = (" +filler" if turn.had_filler else "") + (
                "" if turn.is_first_reply else " (not a first reply)"
            )
            out.append(f"    turn {turn.turn_index}{filler}: {stages}")
    for summary in report.detectors:
        out += ["", f"Turn detector: {summary.turn_detector}"]
        out.append(f"  scripts passed {summary.scripts_passed}/{summary.scripts_run}")
        out.append(f"  {'stage':<36}{'n':>4}{'neg':>4}{'p50':>8}{'p95':>8}  budget")
        for stage in (*summary.stages, summary.end_to_end, summary.pcm_end_to_end):
            status = "OVER" if stage.over_budget else ""
            out.append(
                f"  {stage.stage:<36}{stage.samples:>4}{stage.negative_samples:>4}"
                f"{_ms(stage.p50_ms):>8}"
                f"{_ms(stage.p95_ms):>8}  {stage.budget_min_ms}-{stage.budget_max_ms} {status}"
            )
        out.append(f"  PCM reply unmeasured turns: {summary.pcm_reply_unmeasured_turns}")
        out.append(
            f"  stretch p50 < {STRETCH_P50_MS} ms: {_met(summary.stretch_p50_met)}; "
            f"filler_rate {_ms(summary.filler_rate)}; "
            f"speculative_hit_rate {_ms(summary.speculative_hit_rate)}"
        )
        out.append(
            f"  inter_sentence_gap_ms p50 {_ms(summary.inter_sentence_gap_p50_ms)} "
            f"p95 {_ms(summary.inter_sentence_gap_p95_ms)}; early cut-offs {summary.early_cutoffs}"
        )
    if len(report.detectors) > 1:
        out += [
            "",
            f"  {'side by side':<28}" + "".join(f"{s.turn_detector:>12}" for s in report.detectors),
        ]
        rows: dict[str, Callable[[DetectorSummary], int | None]] = {
            "endpointing_ms p50": lambda s: _stage_of(s, "endpointing_ms").p50_ms,
            "endpointing_ms p95": lambda s: _stage_of(s, "endpointing_ms").p95_ms,
            "end-to-end p95": lambda s: s.end_to_end.p95_ms,
            "early cut-offs": lambda s: s.early_cutoffs,
        }
        for label, value in rows.items():
            out.append(f"  {label:<28}" + "".join(f"{_ms(value(s)):>12}" for s in report.detectors))
    out += ["", "RUN " + ("PASSED" if report.passed else "FAILED")]
    out += [f"  - {failure}" for failure in report.failures]
    return "\n".join(out)


def _stage_of(summary: DetectorSummary, stage: str) -> StageSummary:
    return next(s for s in summary.stages if s.stage == stage)


def write_report(report: RunReport, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"{stamp}.json"
    path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    return path
