"""Report tests: pass rates, the expected outcome as a check, metrics, diffs, text output."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from receptionist.brain.ports.storage import CheckVerdict, EvalScore
from receptionist.core.ids import CallId
from receptionist.evals.report import (
    ExperimentReport,
    FailingCase,
    build_report,
    compute_metrics,
    diff_reports,
    format_report,
)
from receptionist.evals.runner import CaseResult, ExperimentRun

T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)


def _score(name: str, verdict: CheckVerdict) -> EvalScore:
    return EvalScore(f"s-{name}", CallId("c"), name, verdict, "", T0)


def _case(
    case_id: str,
    scores: tuple[EvalScore, ...] = (),
    mismatches: tuple[str, ...] | None = (),
    tags: tuple[str, ...] = ("capability",),
    questions: int = 1,
    rung: bool = False,
) -> CaseResult:
    return CaseResult(
        case_id, tags, CallId(f"c-{case_id}"), scores, mismatches, 3, questions, rung, 10
    )


def _run(*cases: CaseResult) -> ExperimentRun:
    return ExperimentRun("run-1", "test", "v1", T0, cases)


def test_rates_count_checks_and_leave_out_skipped() -> None:
    """Fails if the pass rate counts skipped checks, or the per-check rates are wrong."""
    run = _run(
        _case("a", (_score("x", CheckVerdict.PASS), _score("y", CheckVerdict.SKIPPED))),
        _case("b", (_score("x", CheckVerdict.FAIL),)),
    )
    report = build_report(run)
    rates = {r.check_name: (r.passed, r.total) for r in report.by_check}
    assert rates == {"x": (1, 2), "expected_outcome": (2, 2)}
    assert report.overall_pass_rate == 3 / 4


def test_wrong_outcome_makes_a_failing_case() -> None:
    """Fails if a call that ended the wrong way, with every code check passing, is left out of
    the failing cases."""
    report = build_report(_run(_case("a", (_score("x", CheckVerdict.PASS),), ("resolution x",))))
    assert report.failing_cases == (FailingCase("a", ("expected_outcome",)),)


def test_tags_come_from_the_case_not_its_id() -> None:
    """Fails if tags are guessed from the case-id prefix (the review: promoted cases got no
    tag)."""
    report = build_report(_run(_case("promoted-123", tags=("promoted", "regression"))))
    assert set(report.by_tag) == {"promoted", "regression"}


def test_missed_important_counts_expected_rings_that_did_not_happen() -> None:
    """Fails if missed-important isn't the share of cases expected to ring the owner that
    didn't (the review: it counted any mismatch on cases with 'urgent' in the purpose)."""
    run = _run(_case("vip", rung=True), _case("doctor", rung=False), _case("courier"))
    metrics = compute_metrics(run, expects_owner_rung=("vip", "doctor"))
    assert metrics.missed_important_rate == 0.5
    assert compute_metrics(run, ()).missed_important_rate is None


def test_questions_per_call_counts_asking_decisions() -> None:
    """Fails if questions per call is the caller's turn count instead of the decisions that
    asked something."""
    metrics = compute_metrics(_run(_case("a", questions=2), _case("b", questions=0)), ())
    assert metrics.questions_per_call == 1.0


def test_diff_finds_regressions_and_improvements() -> None:
    """Fails if a newly failing check isn't a regression, or a fixed one isn't an improvement."""

    def report(*failing: FailingCase) -> ExperimentReport:
        return ExperimentReport("r", "t", "v", 1, 0.5, (), {}, failing)

    diff = diff_reports(report(FailingCase("a", ("x",))), report(FailingCase("b", ("y",))))
    assert [(r.case_id, r.check_name) for r in diff.regressions] == [("b", "y")]
    assert [(i.case_id, i.check_name) for i in diff.improvements] == [("a", "x")]


def test_text_report_names_the_mismatch() -> None:
    """Fails if the printed report hides why a case failed."""
    run = _run(_case("a", mismatches=("resolution declined, expected message_saved",)))
    text = format_report(build_report(run), compute_metrics(run, ()), run)
    assert "resolution declined, expected message_saved" in text


def test_text_report_shows_a_failing_case_transcript() -> None:
    """Fails if a failing in-memory case can't be read without re-running it (it has no
    dashboard trace to link to)."""
    failed = EvalScore("s1", CallId("c"), "criterion_x", CheckVerdict.FAIL, "", T0)
    case = replace(_case("a", scores=(failed,)), transcript=("Caller: Bye.", "Receptionist: Hi"))
    run = _run(case)
    text = format_report(build_report(run), compute_metrics(run, ()), run)
    assert "      Caller: Bye." in text


def test_text_report_gives_the_failed_check_reason() -> None:
    """Fails if a failed criterion prints only its name, so reading why needs the trace."""
    failed = EvalScore("s1", CallId("c"), "criterion_x", CheckVerdict.FAIL, "asked again", T0)
    run = _run(_case("a", scores=(failed,)))
    text = format_report(build_report(run), compute_metrics(run, ()), run)
    assert "criterion_x: asked again" in text


def test_pass3_passes_only_cases_that_passed_every_run() -> None:
    """Fails if a case that failed one of three runs counts as passing instead of flaky."""
    from receptionist.evals.report import pass3_summary

    good, bad = _case("a"), _case("a", mismatches=("resolution x",))
    runs = [
        _run(good, _case("b"), _case("c", mismatches=("x",))),
        _run(bad, _case("b"), _case("c", mismatches=("x",))),
        _run(good, _case("b"), _case("c", mismatches=("x",))),
    ]
    summary = pass3_summary(runs)
    assert (summary.passed, summary.flaky, summary.failed) == (("b",), ("a",), ("c",))
