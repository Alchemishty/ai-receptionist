"""Eval runs written to Postgres, so their calls show on the trace dashboard."""

from __future__ import annotations

import asyncpg
import pytest

from receptionist.adapters.postgres.read_model import PostgresCallReadModel
from receptionist.core.models import Resolution
from receptionist.database.composition import DatabaseSettings
from receptionist.evals.dataset import DatasetItem, ExpectedOutcome
from receptionist.evals.runner import ExperimentRunner
from receptionist.textmode.composition import Settings
from tests.evals.test_experiment_runner import COURIER, _delivery_model

pytestmark = pytest.mark.db


async def test_database_run_leaves_scored_traces(pg_pool: asyncpg.Pool, database_url: str) -> None:
    """Fails if an eval run against the database doesn't leave the call, its turns and its
    eval scores where the trace dashboard reads them (the owner wants to review eval calls
    there)."""
    settings = Settings(database=DatabaseSettings.local(database_url), seed_in_memory=False)
    item = DatasetItem(
        "cap-delivery",
        ("capability",),
        COURIER,
        "+919990000999",
        ExpectedOutcome(resolution=Resolution.DELIVERY_RESOLVED),
    )
    run = await ExperimentRunner(settings, _delivery_model(), pool=pg_pool).run([item], tag="t")
    case = run.cases[0]
    assert case.mismatches == ()
    trace = await PostgresCallReadModel(pg_pool).call_trace(case.call_id)
    assert trace.call.resolution is Resolution.DELIVERY_RESOLVED
    assert len(trace.turns) >= 3
    assert {"trace_completeness", "judge_warmth"} <= {s.check_name for s in trace.eval_scores}
    owner = await pg_pool.fetchval("SELECT display_name FROM owner_profile")
    assert owner == "Meera Iyer"


async def test_database_run_refuses_demo_owner_cases(
    pg_pool: asyncpg.Pool, database_url: str
) -> None:
    """Fails if a promoted case (demo owner's data) is run against the eval-seeded database,
    where it would fail for the wrong reason."""
    settings = Settings(database=DatabaseSettings.local(database_url), seed_in_memory=False)
    promoted = DatasetItem("prod-1", ("demo-owner",), COURIER, "+91", None)
    with pytest.raises(ValueError, match="prod-1"):
        await ExperimentRunner(settings, _delivery_model(), pool=pg_pool).run([promoted], "t")
