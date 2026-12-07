"""EvalScorer tests: every check and judge leaves a row, and rows are persisted."""

from __future__ import annotations

from datetime import UTC, datetime

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryEvalScores
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import (
    CallBundle,
    CallSummary,
    EntryPoint,
    EvalScore,
    Speaker,
    TurnRecord,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import EndedBy, Resolution
from receptionist.evals.checks import ALL_CHECKS, check_ai_disclosure
from receptionist.evals.judges import JUDGE_PROMPTS, CallJudges, JudgeResponse
from receptionist.evals.scorer import EvalScorer
from receptionist.evals.types import CheckResult, CheckVerdict

T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 11, 17, 10, 5, tzinfo=UTC)


def _bundle() -> CallBundle:
    return CallBundle(
        call=CallSummary(
            CallId("c1"),
            NumberE164("+919800000001"),
            "+919800000001",
            None,
            "test",
            T0,
            T1,
            Resolution.UNRESOLVED,
            EndedBy.CALLER_HUNG_UP,
            True,
            EntryPoint.TEXT,
        ),
        turns=(
            TurnRecord(0, 0, Speaker.AGENT, "Hi, this is Aditya's AI assistant.", "en", False, {}),
            TurnRecord(1, 1, Speaker.CALLER, "Bye.", "en", False, {}),
        ),
        decisions=(),
        events=(),
        llm_calls=(),
    )


def _crashing_check(bundle: CallBundle) -> CheckResult:
    raise KeyError("first_audio_ms")


async def test_every_check_is_scored_and_persisted() -> None:
    """Fails if the scorer skips a check or doesn't save the rows."""
    store = InMemoryEvalScores()
    scores = await EvalScorer(store).score_call(_bundle())
    assert len(scores) == len(ALL_CHECKS)
    assert len(await store.for_call(CallId("c1"))) == len(ALL_CHECKS)


async def test_crashed_check_is_a_failed_row_not_dropped() -> None:
    """Fails if a check that raises disappears from the results (the review: a crash looked
    like a smaller, all-pass run)."""
    store = InMemoryEvalScores()
    scorer = EvalScorer(store, checks=(check_ai_disclosure, _crashing_check))
    scores = await scorer.score_call(_bundle())
    crashed = next(s for s in scores if s.check_name == "_crashing_check")
    assert crashed.verdict is CheckVerdict.FAIL
    assert "KeyError" in crashed.detail


async def test_judge_rows_are_scored_with_the_checks() -> None:
    """Fails if real calls don't get judged when the scorer has judges (the owner's choice:
    every call is judged)."""
    model = FakeChatModel(
        structured={
            ModelRole.EVAL_JUDGE: [
                JudgeResponse(verdict="pass", reasoning="Fine.") for _ in JUDGE_PROMPTS
            ]
        }
    )
    store = InMemoryEvalScores()
    scorer = EvalScorer(store, judges=CallJudges(model, TimeoutConfig()))
    scores = await scorer.score_call(_bundle())
    names = {s.check_name for s in await store.for_call(CallId("c1"))}
    assert {f"judge_{d}" for d in JUDGE_PROMPTS} <= names
    assert len(scores) == len(ALL_CHECKS) + len(JUDGE_PROMPTS)


async def test_store_failure_is_logged_and_scores_still_returned() -> None:
    """Fails if a failed score write crashes the post-call job that runs the scorer."""

    class FailingStore(InMemoryEvalScores):
        async def save_scores(self, scores: tuple[EvalScore, ...]) -> None:
            raise RuntimeError("DB down")

    scores = await EvalScorer(FailingStore()).score_call(_bundle())
    assert len(scores) == len(ALL_CHECKS)
