"""PostgresEvalScores: save and retrieve eval scores with upsert on (call_id, check_name)."""

from __future__ import annotations

from datetime import UTC, datetime

import asyncpg
import pytest

from receptionist.adapters.postgres.eval_scores import PostgresEvalScores
from receptionist.adapters.postgres.stores import PostgresStores, postgres_stores
from receptionist.brain.ports.storage import EntryPoint, EvalScore, NewCall
from receptionist.core.ids import CallId, NumberE164
from receptionist.evals.types import CheckVerdict
from tests.adapters.postgres.conftest import STORE_POLICY

pytestmark = pytest.mark.db

T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)


def _stores(pool: asyncpg.Pool) -> PostgresStores:
    return postgres_stores(pool, STORE_POLICY)


async def _open(stores: PostgresStores, call_id: str) -> CallId:
    """Create a call for FK constraint."""
    cid = CallId(call_id)
    await stores.calls.create(
        NewCall(
            cid,
            NumberE164("+919800000001"),
            "+919800000001",
            None,
            "test-config",
            T0,
            EntryPoint.TEXT,
        )
    )
    return cid


@pytest.mark.asyncio
async def test_save_and_retrieve_scores(pg_pool: asyncpg.Pool, pg_schema: str) -> None:
    """Save two scores for a call, retrieve them ordered by check_name. Guards against:
    missing FK constraint, wrong ordering, failed INSERT."""
    stores = _stores(pg_pool)
    cid = await _open(stores, "call-1")
    score_store = PostgresEvalScores(pg_pool)

    score1 = EvalScore("s1", cid, "check_b", CheckVerdict.PASS, "all good", T0)
    score2 = EvalScore("s2", cid, "check_a", CheckVerdict.FAIL, "bad data", T0)
    await score_store.save_scores([score1, score2])

    retrieved = await score_store.for_call(cid)
    assert len(retrieved) == 2
    # Ordered by check_name: check_a before check_b
    assert retrieved[0].check_name == "check_a"
    assert retrieved[0].verdict is CheckVerdict.FAIL
    assert retrieved[0].detail == "bad data"
    assert retrieved[1].check_name == "check_b"
    assert retrieved[1].verdict is CheckVerdict.PASS


@pytest.mark.asyncio
async def test_upsert_replaces_existing_score(pg_pool: asyncpg.Pool, pg_schema: str) -> None:
    """Re-scoring the same check replaces the old score. Guards against: missing UNIQUE
    constraint, wrong upsert logic, duplicate rows."""
    stores = _stores(pg_pool)
    cid = await _open(stores, "call-2")
    score_store = PostgresEvalScores(pg_pool)

    original = EvalScore("s1", cid, "check_x", CheckVerdict.PASS, "first", T0)
    await score_store.save_scores([original])

    updated = EvalScore("s2", cid, "check_x", CheckVerdict.FAIL, "re-scored", T0)
    await score_store.save_scores([updated])

    retrieved = await score_store.for_call(cid)
    assert len(retrieved) == 1  # no duplicate
    assert retrieved[0].score_id == "s2"
    assert retrieved[0].verdict is CheckVerdict.FAIL
    assert retrieved[0].detail == "re-scored"


@pytest.mark.asyncio
async def test_empty_call_returns_empty_tuple(pg_pool: asyncpg.Pool, pg_schema: str) -> None:
    """A call with no scores returns an empty tuple. Guards against: SQL error on empty
    result, wrong return type."""
    stores = _stores(pg_pool)
    cid = await _open(stores, "call-3")
    score_store = PostgresEvalScores(pg_pool)

    retrieved = await score_store.for_call(cid)
    assert retrieved == ()


@pytest.mark.asyncio
async def test_save_empty_list_is_noop(pg_pool: asyncpg.Pool, pg_schema: str) -> None:
    """Saving an empty list succeeds without DB call. Guards against: SQL error on empty
    executemany."""
    score_store = PostgresEvalScores(pg_pool)
    await score_store.save_scores([])  # should not raise


async def test_postgres_eval_scores_meet_contract(pg_pool: asyncpg.Pool, pg_schema: str) -> None:
    """Fails if the Postgres eval score store differs from the shared contract."""
    from tests.contracts.eval_scores_contract import contract_eval_scores

    stores = _stores(pg_pool)
    await _open(stores, "c1")
    await _open(stores, "c2")
    await contract_eval_scores(PostgresEvalScores(pg_pool))
