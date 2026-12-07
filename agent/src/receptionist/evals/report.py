"""Experiment report: pass rates, failing cases, metrics, and a diff between two runs.

A case's expected outcome counts as one more check (`expected_outcome`), so a call that ended
the wrong way shows up as a failing case even when every code check passed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from receptionist.brain.ports.storage import CheckVerdict
from receptionist.evals.runner import CaseResult, ExperimentRun

EXPECTED_OUTCOME = "expected_outcome"


@dataclass(frozen=True)
class CheckRate:
    check_name: str
    passed: int
    total: int

    @property
    def rate(self) -> float:
        return self.passed / self.total if self.total else 0.0


@dataclass(frozen=True)
class FailingCase:
    case_id: str
    failed_checks: tuple[str, ...]


@dataclass(frozen=True)
class MetricsReport:
    missed_important_rate: float | None  # None: no case expects the owner to be rung
    questions_per_call: float


@dataclass(frozen=True)
class ExperimentReport:
    run_id: str
    tag: str
    config_version: str
    total_cases: int
    overall_pass_rate: float
    by_check: tuple[CheckRate, ...]
    by_tag: dict[str, float]
    failing_cases: tuple[FailingCase, ...]


@dataclass(frozen=True)
class Regression:
    case_id: str
    check_name: str


@dataclass(frozen=True)
class Improvement:
    case_id: str
    check_name: str


@dataclass(frozen=True)
class ReportDiff:
    regressions: tuple[Regression, ...]
    improvements: tuple[Improvement, ...]


def _verdicts(case: CaseResult) -> list[tuple[str, bool]]:
    """(check name, passed) for every check that ran on the case, skipped ones left out."""
    verdicts = [
        (s.check_name, s.verdict is CheckVerdict.PASS)
        for s in case.scores
        if s.verdict is not CheckVerdict.SKIPPED
    ]
    # A case's own criterion left ungraded (judge "unknown" or unavailable) fails the case:
    # a hidden-goal case is only as strong as its criteria (review 2026-11-18).
    verdicts += [
        (f"{s.check_name} (ungraded)", False)
        for s in case.scores
        if s.verdict is CheckVerdict.SKIPPED and s.check_name.startswith("criterion_")
    ]
    if case.expected_match is not None:
        verdicts.append((EXPECTED_OUTCOME, case.expected_match))
    return verdicts


def build_report(run: ExperimentRun) -> ExperimentReport:
    by_check: dict[str, list[int]] = {}
    by_tag: dict[str, list[int]] = {}
    failing: list[FailingCase] = []
    for case in run.cases:
        verdicts = _verdicts(case)
        for name, passed in verdicts:
            counts = by_check.setdefault(name, [0, 0])
            counts[0] += passed
            counts[1] += 1
        for tag in case.tags:
            counts = by_tag.setdefault(tag, [0, 0])
            counts[0] += sum(passed for _, passed in verdicts)
            counts[1] += len(verdicts)
        failed = tuple(
            name for name, passed in verdicts if not passed and name not in case.ungated_checks
        )
        if failed:
            failing.append(FailingCase(case.case_id, failed))
    passed_total = sum(p for p, _ in by_check.values())
    checks_total = sum(t for _, t in by_check.values())
    return ExperimentReport(
        run_id=run.run_id,
        tag=run.tag,
        config_version=run.config_version,
        total_cases=len(run.cases),
        overall_pass_rate=passed_total / checks_total if checks_total else 0.0,
        by_check=tuple(CheckRate(n, p, t) for n, (p, t) in sorted(by_check.items())),
        by_tag={tag: p / t if t else 0.0 for tag, (p, t) in sorted(by_tag.items())},
        failing_cases=tuple(failing),
    )


def compute_metrics(run: ExperimentRun, expects_owner_rung: Sequence[str]) -> MetricsReport:
    """`expects_owner_rung`: the case ids whose expected outcome has `owner_rung: true`."""
    important = [c for c in run.cases if c.case_id in set(expects_owner_rung)]
    missed = sum(1 for c in important if not c.owner_rung)
    cases = run.cases
    return MetricsReport(
        missed_important_rate=missed / len(important) if important else None,
        questions_per_call=sum(c.questions_asked for c in cases) / len(cases) if cases else 0.0,
    )


def diff_reports(baseline: ExperimentReport, current: ExperimentReport) -> ReportDiff:
    before, after = _failure_set(baseline), _failure_set(current)
    return ReportDiff(
        tuple(Regression(c, n) for c, n in sorted(after - before)),
        tuple(Improvement(c, n) for c, n in sorted(before - after)),
    )


def _failure_set(report: ExperimentReport) -> set[tuple[str, str]]:
    return {(fc.case_id, name) for fc in report.failing_cases for name in fc.failed_checks}


def format_report(report: ExperimentReport, metrics: MetricsReport, run: ExperimentRun) -> str:
    """The plain-text report `receptionist-eval run` prints."""
    lines = [
        f"Run {report.run_id} ({report.tag}, {report.config_version}): {report.total_cases} cases,"
        f" {report.overall_pass_rate:.0%} of checks passed",
        "",
        "Checks:",
        *(f"  {r.check_name:<30} {r.passed}/{r.total}" for r in report.by_check),
        "",
        f"Questions per call: {metrics.questions_per_call:.1f}",
        "Missed important: "
        + (
            "n/a (no case expects a ring)"
            if metrics.missed_important_rate is None
            else f"{metrics.missed_important_rate:.0%}"
        ),
    ]
    mismatches = {c.case_id: c for c in run.cases}
    if report.failing_cases:
        lines += ["", "Failing cases:"]
        for failing in report.failing_cases:
            lines.append(f"  {failing.case_id}: {', '.join(failing.failed_checks)}")
            case = mismatches[failing.case_id]
            lines += [f"    - {m}" for m in case.mismatches or ()]
            lines += [
                f"    - {s.check_name}: {s.detail[:300]}"
                for s in case.scores
                if s.check_name in failing.failed_checks and s.detail
            ]
            if case.caller_failure:
                lines.append(f"    - simulated caller gave up: {case.caller_failure}")
            if case.transcript:
                lines.append("    transcript:")
                lines += [f"      {line}" for line in case.transcript]
    return "\n".join(lines)


@dataclass(frozen=True)
class Pass3Summary:
    """Across repeated runs of one dataset: a case passes only if it passed every run."""

    passed: tuple[str, ...]
    flaky: tuple[str, ...]  # passed some runs, failed others
    failed: tuple[str, ...]


def pass3_summary(runs: Sequence[ExperimentRun]) -> Pass3Summary:
    case_ids = [c.case_id for c in runs[0].cases] if runs else []
    failing_per_run = [{fc.case_id for fc in build_report(run).failing_cases} for run in runs]
    failures = {case_id: sum(case_id in f for f in failing_per_run) for case_id in case_ids}
    return Pass3Summary(
        tuple(c for c in case_ids if failures[c] == 0),
        tuple(c for c in case_ids if 0 < failures[c] < len(runs)),
        tuple(c for c in case_ids if failures[c] == len(runs)),
    )
