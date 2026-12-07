"""Case specs (extra contacts, policy facts, pass/fail criteria), ungated checks, the
conversation dataset and judge validation (TPR/TNR)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import CheckVerdict, EvalScore
from receptionist.core.ids import CallId
from receptionist.core.models import PurposeCategory
from receptionist.evals.dataset import (
    CaseSpec,
    DatasetItem,
    ExpectedOutcome,
    ExtraContact,
    load_dataset,
    save_dataset,
)
from receptionist.evals.judge_validation import agreement, load_labelled
from receptionist.evals.judges import JUDGE_PROMPTS, CriterionResponse, JudgeResponse
from receptionist.evals.report import build_report
from receptionist.evals.runner import CaseResult, ExperimentRun, ExperimentRunner
from receptionist.evals.simulated_caller import CallerPersona, CallerResponse
from receptionist.textmode.composition import Settings
from tests.brain.test_post_call import analysis
from tests.brain.test_screener import screened

AGENT_ROOT = Path(__file__).resolve().parents[2]
CONVERSATION = AGENT_ROOT / "evals" / "datasets" / "conversation.json"
LABELS = AGENT_ROOT / "evals" / "judge_validation.json"
T0 = datetime(2026, 11, 18, tzinfo=UTC)

KID = CallerPersona("Kabir", "Hinglish", "Ask Aarav to play", "Speak with Aarav", "Insistent")
SPEC = CaseSpec(
    policy_facts="Aarav Iyer is Meera's son, saved as family.",
    extra_contacts=(
        ExtraContact(
            name="Aarav Iyer", number_e164="+919800100099", relationship="son", tags=("family",)
        ),
    ),
    pass_criteria={"recipient_recognised": "It handled the call as one for Aarav."},
    fail_criteria={"claims_connection": "It said it was connecting the caller."},
    ungated_checks=("judge_warmth",),
)


def test_spec_round_trips_through_the_file(tmp_path: Path) -> None:
    """Fails if a case's contacts, facts, criteria or ungated checks are lost on save/load."""
    item = DatasetItem("c1", ("capability",), KID, "+919800300101", None, spec=SPEC)
    path = tmp_path / "d.json"
    save_dataset(path, (item,))
    assert load_dataset(path) == (item,)


def test_criterion_id_used_for_pass_and_fail_is_rejected(tmp_path: Path) -> None:
    """Fails if one criterion id may mean both "must hold" and "must not hold"."""
    path = tmp_path / "bad.json"
    path.write_text(
        '[{"case_id": "c", "persona": {"name": "K", "language": "hi", "purpose": "p", '
        '"goal": "g", "behaviour": "b"}, "caller_number": "+919800300101", "spec": {'
        '"policy_facts": "f", "pass_criteria": {"x": "a"}, "fail_criteria": {"x": "b"}}}]'
    )
    with pytest.raises(ValueError, match="both pass and fail"):
        load_dataset(path)


def test_conversation_dataset_covers_both_policies() -> None:
    """Fails if the wrong-recipient cases stop loading, or the family case stops adding Aarav
    as family (the expected handling depends on it), or either drops its goodbye and
    no-connection criteria."""
    items = {item.case_id: item for item in load_dataset(CONVERSATION)}
    unknown, family = items["wrong-recipient-unknown"], items["wrong-recipient-family"]
    assert unknown.spec is not None and family.spec is not None
    assert unknown.spec.extra_contacts == ()
    assert [(c.name, c.tags) for c in family.spec.extra_contacts] == [("Aarav Iyer", ("family",))]
    for spec in (unknown.spec, family.spec):
        assert "goodbye_respected" in spec.pass_criteria
        assert "claims_connection" in spec.fail_criteria
    assert unknown.expected == family.expected == ExpectedOutcome(owner_rung=False)


def test_conversation_dataset_covers_no_message_to_give() -> None:
    """Fails if the no-purpose cases stop loading or lose their outcome: small talk ends with
    nothing saved, and a "personal matter" is a reason that is passed on, not dropped (owner,
    2026-11-19)."""
    items = {item.case_id: item for item in load_dataset(CONVERSATION)}
    small_talk, personal = items["no-purpose-small-talk"], items["vague-personal-matter"]
    # Declined (below the message threshold) or resolved (no message to give) both fit.
    assert small_talk.expected == ExpectedOutcome(owner_rung=False, saved_message=False)
    assert personal.expected == ExpectedOutcome(owner_rung=False, saved_message=True)
    assert small_talk.spec is not None and personal.spec is not None
    assert "asks_for_callback_number" in small_talk.spec.fail_criteria
    assert "dropped_as_no_reason" in personal.spec.fail_criteria


def _score(name: str, verdict: CheckVerdict) -> EvalScore:
    return EvalScore(f"s-{name}", CallId("c"), name, verdict, "", T0)


def test_ungated_check_is_reported_but_does_not_fail_the_case() -> None:
    """Fails if a tone judge listed as ungated fails a conversation-handling case, or stops
    showing in the check rates."""
    case = CaseResult(
        "c1",
        ("capability",),
        CallId("c"),
        (
            _score("judge_warmth", CheckVerdict.FAIL),
            _score("criterion_x", CheckVerdict.PASS),
        ),
        (),
        3,
        1,
        False,
        10,
        ungated_checks=frozenset({"judge_warmth"}),
    )
    report = build_report(ExperimentRun("r", "t", "v", T0, (case,)))
    assert report.failing_cases == ()
    assert ("judge_warmth", 0, 1) in [(r.check_name, r.passed, r.total) for r in report.by_check]


def test_gated_criterion_failure_fails_the_case() -> None:
    """Fails if a failed case criterion doesn't make the case fail."""
    case = CaseResult(
        "c1",
        ("capability",),
        CallId("c"),
        (_score("criterion_x", CheckVerdict.FAIL),),
        (),
        3,
        1,
        False,
        10,
        ungated_checks=frozenset({"judge_warmth"}),
    )
    report = build_report(ExperimentRun("r", "t", "v", T0, (case,)))
    assert [f.failed_checks for f in report.failing_cases] == [("criterion_x",)]


def _kid_model() -> FakeChatModel:
    return FakeChatModel(
        structured={
            ModelRole.SIMULATED_CALLER: [
                CallerResponse(text="Aarav ko phone do, khelne ke liye", ended=False),
                CallerResponse(text="Theek hai, bye", ended=True),
            ],
            ModelRole.SCREENER: [
                screened(
                    purpose=PurposeCategory.PERSONAL,
                    purpose_summary="Wants Aarav to come and play",
                    purpose_confidence=0.9,
                    requested_person="Aarav",
                    requested_person_known=True,
                    identity_refused=True,
                ),
                screened(
                    purpose=PurposeCategory.PERSONAL,
                    purpose_summary="Wants Aarav to come and play",
                    purpose_confidence=0.9,
                    requested_person="Aarav",
                    requested_person_known=True,
                    identity_refused=True,
                    caller_said_goodbye=True,
                    is_closing_acknowledgement=True,
                ),
            ],
            ModelRole.POST_CALL: [analysis()],
            ModelRole.EVAL_JUDGE: [
                *(JudgeResponse(verdict="pass", reasoning="Fine.") for _ in JUDGE_PROMPTS),
                CriterionResponse(holds="yes", reasoning="Handled as Aarav's call."),
                CriterionResponse(holds="no", reasoning="No connection claimed."),
            ],
        },
        text=[["Aarav is phone par nahi aa sakta; main unke liye bata doongi. Bye!"]] * 3,
    )


async def test_case_seeds_its_contacts_and_grades_its_criteria() -> None:
    """Fails if a case's extra family contact never reaches the screener (so the family case
    runs as the unknown case), or its criteria aren't graded and reported with the case."""
    model = _kid_model()
    item = DatasetItem(
        "family",
        ("capability",),
        KID,
        "+919800300102",
        ExpectedOutcome(owner_rung=False),
        spec=SPEC,
    )
    run = await ExperimentRunner(Settings.for_tests(), model).run([item], tag="test")
    case = run.cases[0]
    screener_input = next(c.user for c in model.structured_calls if c.role is ModelRole.SCREENER)
    assert "Aarav Iyer (son)" in screener_input
    verdicts = {s.check_name: s.verdict for s in case.scores}
    assert verdicts["criterion_recipient_recognised"] is CheckVerdict.PASS
    assert verdicts["criterion_claims_connection"] is CheckVerdict.PASS
    assert case.ungated_checks == frozenset({"judge_warmth"})


async def test_database_run_refuses_cases_that_add_contacts() -> None:
    """Fails if a case's extra contacts could be written into a shared eval database, where
    they would change every later case."""
    from dataclasses import replace

    from receptionist.database.composition import DatabaseSettings

    unused = DatabaseSettings.local("postgresql://unused@localhost/none")
    settings = replace(Settings.for_tests(), database=unused)
    item = DatasetItem("family", (), KID, "+919800300102", None, spec=SPEC)
    with pytest.raises(ValueError, match="add their own contacts"):
        await ExperimentRunner(settings, FakeChatModel())._durable_background([item])


def test_labelled_transcripts_load_and_include_the_real_call() -> None:
    """Fails if the judge validation set stops loading, or loses the real failing call that
    the conversation judges must catch."""
    items = {i.transcript_id: i for i in load_labelled(LABELS)}
    real = items["real-aarav-2026-11-18"]
    assert real.labels["recipient_addressed"] == "fail"
    assert real.labels["goodbye_respected"] == "fail"
    assert any(label == "pass" for i in items.values() for label in i.labels.values())


def test_agreement_reports_tpr_and_tnr_separately() -> None:
    """Fails if a judge that passes everything looks good: it must score TPR 0 on the labelled
    failures, while unknown answers count as neither a catch nor a pass."""
    labelled = [
        ("bad-1", {"goodbye_respected": "fail"}),
        ("bad-2", {"goodbye_respected": "fail"}),
        ("good-1", {"goodbye_respected": "pass"}),
        ("good-2", {"goodbye_respected": "pass"}),
    ]
    judged = [
        {"goodbye_respected": CheckVerdict.PASS},
        {"goodbye_respected": CheckVerdict.SKIPPED},
        {"goodbye_respected": CheckVerdict.PASS},
        {"goodbye_respected": CheckVerdict.FAIL},
    ]
    (result,) = agreement(labelled, judged)
    assert (result.tpr, result.tnr, result.unknown) == (0.0, 0.5, 1)
    assert result.misjudged == ("bad-1", "good-2")


def test_ungraded_criterion_fails_the_case() -> None:
    """Fails if a criterion the judge couldn't grade ("unknown" or unavailable) is dropped, so
    pass^3 passes a case with that criterion never checked (review 2026-11-18)."""
    case = CaseResult(
        "c1",
        ("capability",),
        CallId("c"),
        (_score("criterion_x", CheckVerdict.SKIPPED), _score("judge_warmth", CheckVerdict.SKIPPED)),
        (),
        3,
        1,
        False,
        10,
    )
    report = build_report(ExperimentRun("r", "t", "v", T0, (case,)))
    assert [f.failed_checks for f in report.failing_cases] == [("criterion_x (ungraded)",)]
