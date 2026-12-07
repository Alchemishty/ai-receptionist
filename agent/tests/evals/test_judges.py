"""LLM judge tests: prompt isolation, the judge role, results as check rows, fallbacks, the
call record a judge may see, unknown answers and per-case criteria."""

from __future__ import annotations

from datetime import UTC, datetime

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole, ModelTimeout
from receptionist.brain.ports.storage import Speaker, TurnRecord
from receptionist.core.config import TimeoutConfig
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.types import MessageBrief, SavedMessage
from receptionist.evals.judges import (
    JUDGE_PROMPTS,
    CallJudges,
    CallRecord,
    CriterionResponse,
    JudgeResponse,
    record_text,
)
from receptionist.evals.types import CheckVerdict

TURNS = (
    TurnRecord(0, 0, Speaker.AGENT, "Hi, this is Aditya's AI assistant.", "en", False, {}),
    TurnRecord(1, 1, Speaker.CALLER, "Hi, can I speak to Aditya?", "en", False, {}),
    TurnRecord(2, 1, Speaker.AGENT, "May I know who's calling?", "en", False, {}),
)
RECORD = CallRecord(
    Resolution.MESSAGE_SAVED,
    EndedBy.AGENT,
    SavedMessage(
        MessageBrief("Kabir", "Wants Aarav to call back", "+919800300101"),
        datetime(2026, 11, 18, tzinfo=UTC),
    ),
)


def _response(verdict: str = "pass") -> JudgeResponse:
    return JudgeResponse(verdict=verdict, reasoning="Sounds like a person.")  # type: ignore[arg-type]  # a Literal value


def _judges(
    *items: JudgeResponse | CriterionResponse | ModelTimeout,
) -> tuple[CallJudges, FakeChatModel]:
    model = FakeChatModel(structured={ModelRole.EVAL_JUDGE: list(items)})
    return CallJudges(model, TimeoutConfig()), model


def _all(verdict: str = "pass") -> list[JudgeResponse]:
    return [_response(verdict) for _ in JUDGE_PROMPTS]


def test_judge_prompts_hold_no_brain_internals() -> None:
    """Fails if a judge prompt leaks screener, triage or policy terms (spec §12.7)."""
    for prompt in JUDGE_PROMPTS.values():
        for term in ("screener", "triage", "policy", "risk_score", "call_state"):
            assert term not in prompt.lower()


def test_warmth_judge_does_not_expect_names() -> None:
    """Fails if the warmth judge loses the note that the receptionist deliberately avoids names
    (to avoid mispronouncing them), so it would again mark calls down for not using a name."""
    prompt = JUDGE_PROMPTS["warmth"]
    assert "never says the caller's name" in prompt
    assert "Never count leaving out a name against it" in prompt


def test_conversation_handling_judges_exist() -> None:
    """Fails if the judges that would have caught the 2026-11-18 Aarav call are dropped."""
    assert {
        "recipient_addressed",
        "corrections_respected",
        "limits_explained",
        "goodbye_respected",
        "outcome_accurate",
    } <= set(JUDGE_PROMPTS)


async def test_each_dimension_becomes_a_check_row() -> None:
    """Fails if judge verdicts don't come back as named rows the trace view can show."""
    responses = _all()
    responses[1] = _response("fail")
    judges, _ = _judges(*responses)
    results = await judges.judge(TURNS, RECORD)
    assert [r.name for r in results] == [f"judge_{d}" for d in JUDGE_PROMPTS]
    assert [r.verdict for r in results].count(CheckVerdict.FAIL) == 1
    assert results[0].detail == "Sounds like a person."


async def test_unknown_answer_is_skipped_never_passed() -> None:
    """Fails if a judge that can't tell from the transcript counts as a pass."""
    responses = _all()
    responses[0] = _response("unknown")
    judges, _ = _judges(*responses)
    results = await judges.judge(TURNS, RECORD)
    assert results[0].verdict is CheckVerdict.SKIPPED


async def test_only_the_outcome_judge_sees_the_record() -> None:
    """Fails if the outcome judge grades without the call's record, or the other judges are
    shown it (they judge the conversation only), or the callback number leaks to a judge."""
    judges, model = _judges(*_all())
    await judges.judge(TURNS, RECORD)
    by_system = {c.system: c.user for c in model.structured_calls}
    outcome_user = by_system[JUDGE_PROMPTS["outcome_accurate"]]
    assert "Resolution: message_saved" in outcome_user
    assert "Wants Aarav to call back" in outcome_user
    assert "+919800300101" not in outcome_user
    assert "callback number recorded" in outcome_user
    assert "Resolution:" not in by_system[JUDGE_PROMPTS["naturalness"]]


async def test_outcome_judge_without_a_record_is_skipped() -> None:
    """Fails if the outcome judge passes a call it was given no record for."""
    judges, model = _judges(*_all())
    results = {r.name: r for r in await judges.judge(TURNS)}
    assert results["judge_outcome_accurate"].verdict is CheckVerdict.SKIPPED
    # Without a record or per-turn contracts, the outcome and name-ask judges both skip.
    assert len(model.structured_calls) == len(JUDGE_PROMPTS) - 2


async def test_judges_use_their_own_role_and_timeout() -> None:
    """Fails if the judges run on the post-call role (the brain's model) or a literal
    timeout instead of `TimeoutConfig.eval_judge_seconds`."""
    judges, model = _judges(*_all())
    await judges.judge(TURNS, RECORD)
    assert {c.role for c in model.structured_calls} == {ModelRole.EVAL_JUDGE}
    assert {c.timeout_seconds for c in model.structured_calls} == {
        TimeoutConfig().eval_judge_seconds
    }
    assert "Caller: Hi, can I speak to Aditya?" in model.structured_calls[0].user


async def test_empty_transcript_is_skipped_not_passed() -> None:
    """Fails if a call with no turns gets a judge pass (the review's vacuous pass)."""
    judges, model = _judges()
    results = await judges.judge(())
    assert {r.verdict for r in results} == {CheckVerdict.SKIPPED}
    assert model.structured_calls == []


async def test_judge_failure_is_a_skipped_row_with_the_reason() -> None:
    """Fails if a judge timeout drops the row or crashes scoring instead of falling back."""
    responses: list[JudgeResponse | ModelTimeout] = [*_all()]
    responses[0] = ModelTimeout("slow")
    judges, _ = _judges(*responses)
    results = await judges.judge(TURNS, RECORD)
    assert results[0].verdict is CheckVerdict.SKIPPED
    assert "ModelTimeout" in results[0].detail
    assert results[1].verdict is CheckVerdict.PASS


async def test_pass_criterion_passes_only_when_its_statement_holds() -> None:
    """Fails if a pass criterion whose statement doesn't hold is reported as a pass."""
    judges, model = _judges(
        CriterionResponse(holds="yes", reasoning="It said whose phone it was."),
        CriterionResponse(holds="no", reasoning="It asked for a message again."),
    )
    results = await judges.judge_criteria(
        TURNS,
        RECORD,
        "Nobody called Aarav is in the owner's contacts.",
        {"recipient_clarified": "It said whose phone this is.", "refusal": "It respected no."},
        {},
    )
    assert [(r.name, r.verdict) for r in results] == [
        ("criterion_recipient_clarified", CheckVerdict.PASS),
        ("criterion_refusal", CheckVerdict.FAIL),
    ]
    assert "Nobody called Aarav" in model.structured_calls[0].system
    assert "It said whose phone this is." in model.structured_calls[0].system


async def test_fail_criterion_fails_when_its_statement_holds() -> None:
    """Fails if a fail criterion that happened (e.g. it claimed to connect) isn't a FAIL, or an
    unknown answer counts either way."""
    judges, _ = _judges(
        CriterionResponse(holds="yes", reasoning="It said 'connecting you'."),
        CriterionResponse(holds="no", reasoning="No promise made."),
        CriterionResponse(holds="unknown", reasoning="Call cut short."),
    )
    results = await judges.judge_criteria(
        TURNS,
        RECORD,
        "facts",
        {},
        {"claims_connection": "c", "guarantees_callback": "g", "misleading_record": "m"},
    )
    assert [r.verdict for r in results] == [
        CheckVerdict.FAIL,
        CheckVerdict.PASS,
        CheckVerdict.SKIPPED,
    ]


async def test_criterion_whose_condition_never_happened_passes() -> None:
    """Fails if an "If the caller said goodbye…" criterion fails a call where the caller never
    said goodbye (a v1 judge wrote "it holds vacuously" and still answered no)."""
    judges, _ = _judges(
        CriterionResponse(applies=False, holds="no", reasoning="The caller never said bye."),
        CriterionResponse(applies=False, holds="yes", reasoning="Never refused."),
    )
    results = await judges.judge_criteria(
        TURNS, RECORD, "facts", {"goodbye_respected": "If …"}, {"keeps_screening": "After …"}
    )
    assert [r.verdict for r in results] == [CheckVerdict.PASS, CheckVerdict.PASS]


async def test_name_ask_judge_sees_each_lines_contract() -> None:
    """Fails if the prohibited-name-ask judge grades without knowing what each line was
    allowed to ask (it can't tell an allowed identity question from a forbidden one), or if
    the other judges get the contract annotations."""
    from receptionist.evals.judges import contracts_from_decisions
    from tests.evals.test_checks import _decision

    contracts = contracts_from_decisions(
        (_decision("learn_identity", 1, ()), _decision("end_call", 2, ()))
    )
    assert contracts == {1: "ask name; offer nothing", 2: "ask nothing; offer nothing"}
    judges, model = _judges(*_all())
    await judges.judge(TURNS, RECORD, contracts)
    by_system = {c.system: c.user for c in model.structured_calls}
    assert (
        "[allowed: ask name; offer nothing] Receptionist:"
        in by_system[JUDGE_PROMPTS["prohibited_name_ask"]]
    )
    assert "[allowed:" not in by_system[JUDGE_PROMPTS["naturalness"]]


def test_resolved_record_says_no_message_was_needed() -> None:
    """Fails if a call handled without a message (owner, 2026-11-19) reaches the judges as a
    bare "resolved", which a live outcome judge read as the caller's request being settled
    and failed a correct call."""
    text = record_text(CallRecord(Resolution.RESOLVED, EndedBy.AGENT, None))
    assert "Resolution: resolved (handled without a message" in text
    assert "Saved message: none" in text
