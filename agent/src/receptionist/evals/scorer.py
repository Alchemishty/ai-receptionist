"""EvalScorer: runs the code checks (and the judges, when given) on a call and saves a row for
each. A check that raises becomes a FAIL row naming the error, never a missing row."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import structlog

from receptionist.brain.ports.storage import CallBundle, EvalScore, EvalScoreStore
from receptionist.evals.checks import ALL_CHECKS, Check
from receptionist.evals.judges import CallJudges, CallRecord, contracts_from_decisions
from receptionist.evals.types import CheckResult, CheckVerdict

_log = structlog.get_logger()


def _run_check(check: Check, bundle: CallBundle) -> CheckResult:
    try:
        return check(bundle)
    except Exception as error:
        _log.exception("eval_check_failed", check=check.__name__, call_id=bundle.call.call_id)
        return CheckResult(
            check.__name__.removeprefix("check_"),
            CheckVerdict.FAIL,
            f"check crashed: {type(error).__name__}: {error}",
        )


class EvalScorer:
    def __init__(
        self,
        score_store: EvalScoreStore,
        checks: Sequence[Check] = ALL_CHECKS,
        judges: CallJudges | None = None,
    ) -> None:
        self._store = score_store
        self._checks = tuple(checks)
        self._judges = judges

    async def score_call(self, bundle: CallBundle) -> tuple[EvalScore, ...]:
        results = [_run_check(check, bundle) for check in self._checks]
        if self._judges is not None:
            record = CallRecord(bundle.call.resolution, bundle.call.ended_by, bundle.saved_message)
            contracts = contracts_from_decisions(bundle.decisions)
            results.extend(await self._judges.judge(bundle.turns, record, contracts))
        now = datetime.now(UTC)
        scores = tuple(
            EvalScore(uuid.uuid4().hex, bundle.call.call_id, r.name, r.verdict, r.detail, now)
            for r in results
        )
        try:
            await self._store.save_scores(scores)
        except Exception:
            # Scoring never fails the post-call job it runs in; the scores are still returned.
            _log.exception("eval_scores_save_failed", call_id=bundle.call.call_id)
        return scores
