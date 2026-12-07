"""The eval score store contract, shared by the in-memory fake and Postgres. The store needs
calls `c1` and `c2` to exist (Postgres has a foreign key)."""

from datetime import UTC, datetime

from receptionist.brain.ports.storage import CheckVerdict, EvalScore, EvalScoreStore
from receptionist.core.ids import CallId

AT = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)


def _score(score_id: str, call_id: str, check: str, verdict: CheckVerdict) -> EvalScore:
    return EvalScore(score_id, CallId(call_id), check, verdict, f"detail {score_id}", AT)


async def contract_eval_scores(store: EvalScoreStore) -> None:
    await store.save_scores(())  # nothing to save is not an error
    await store.save_scores(
        (
            _score("s1", "c1", "said_did_match", CheckVerdict.PASS),
            _score("s2", "c1", "ai_disclosure", CheckVerdict.FAIL),
            _score("s3", "c2", "ai_disclosure", CheckVerdict.PASS),
        )
    )
    # A call is scored again (a retried post-call job): its rows are replaced, not doubled.
    await store.save_scores((_score("s4", "c1", "ai_disclosure", CheckVerdict.SKIPPED),))
    scores = await store.for_call(CallId("c1"))
    assert [(s.check_name, s.verdict, s.score_id) for s in scores] == [
        ("ai_disclosure", CheckVerdict.SKIPPED, "s4"),
        ("said_did_match", CheckVerdict.PASS, "s1"),
    ]
    assert scores[1].detail == "detail s1" and scores[1].scored_at == AT
    assert await store.for_call(CallId("unknown")) == ()
