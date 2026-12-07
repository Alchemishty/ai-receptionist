"""PostgresRuleStore's edit, confirm and delete under concurrency and history (Plan 3c
Task 4; Review Focus 2 and 5)."""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from receptionist.adapters.postgres.read_model import PostgresCallReadModel
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.brain.ports.storage import EntryPoint, NewCall
from receptionist.core.ids import CallId, NumberE164, RuleId
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from tests.adapters.postgres.conftest import STORE_POLICY
from tests.brain.test_post_call import T0
from tests.contracts.storage_contract import decision_record

pytestmark = pytest.mark.db
NUMBER = NumberE164("+919990000101")


def _rule(rule_id: str, status: RuleStatus, action: RuleAction = RuleAction.TAKE_MESSAGE) -> Rule:
    return Rule(RuleId(rule_id), RuleScope.NUMBER, NUMBER, action, rule_id, status, "owner", None)


async def test_confirm_replacement_swaps_in_one_transaction(pg_pool: asyncpg.Pool) -> None:
    """Fails if a call reading rules while the owner confirms an edit can see both the old and
    new rule active, or neither (Review Focus 2)."""
    rules = postgres_stores(pg_pool, STORE_POLICY).rules
    await rules.save(_rule("rule-0", RuleStatus.ACTIVE))
    observations: list[list[str]] = []
    is_done = asyncio.Event()

    async def read_continuously() -> None:
        while not is_done.is_set():
            rule_set = await rules.for_caller(NUMBER, None)
            observations.append([r.rule_id for r in rule_set.number_rules])

    reader = asyncio.create_task(read_continuously())
    try:
        for generation in range(1, 21):
            await rules.save_replacement(
                _rule(f"rule-{generation}", RuleStatus.PROPOSED), RuleId(f"rule-{generation - 1}")
            )
            await rules.confirm_replacement(RuleId(f"rule-{generation}"))
            await asyncio.sleep(0)
    finally:
        is_done.set()
        await reader
    assert len(observations) > 20
    assert all(len(active) == 1 for active in observations), [
        o for o in observations if len(o) != 1
    ]
    final = (await rules.for_caller(NUMBER, None)).number_rules
    assert [r.rule_id for r in final] == ["rule-20"]


async def test_delete_rule_with_history_and_pending_replacement(pg_pool: asyncpg.Pool) -> None:
    """Fails if deleting a rule a past call fired is refused or breaks that call's trace, or
    leaves its pending replacement behind (Review Focus 5)."""
    stores = postgres_stores(pg_pool, STORE_POLICY)
    await stores.calls.create(
        NewCall(CallId("call-a"), NUMBER, NUMBER, None, "v1", T0, EntryPoint.TEXT)
    )
    await stores.rules.save(_rule("fired", RuleStatus.ACTIVE, RuleAction.DECLINE))
    await stores.calls.append_decision(CallId("call-a"), decision_record(1, rules_fired=("fired",)))
    await stores.rules.save_replacement(_rule("pending", RuleStatus.PROPOSED), RuleId("fired"))
    deleted = await stores.rules.delete(RuleId("fired"))
    assert deleted.rule_id == "fired"
    assert await pg_pool.fetchval("SELECT count(*) FROM rules") == 0
    trace = await PostgresCallReadModel(pg_pool).call_trace(CallId("call-a"))
    assert trace.decisions[0].rules_fired == ("fired",)


async def test_confirm_waits_for_parent_before_locking_proposal(pg_pool: asyncpg.Pool) -> None:
    """Fails if Confirm holds the child while waiting for its parent, opposite to Edit:
    concurrent Edit/Confirm can then form a database deadlock."""
    stores = postgres_stores(pg_pool, STORE_POLICY)
    await stores.rules.save(_rule("old", RuleStatus.ACTIVE))
    await stores.rules.save_replacement(_rule("draft", RuleStatus.PROPOSED), RuleId("old"))
    async with pg_pool.acquire() as blocker:
        transaction = blocker.transaction()
        await transaction.start()
        blocker_pid = await blocker.fetchval("SELECT pg_backend_pid()")
        await blocker.fetchrow("SELECT * FROM rules WHERE rule_id='old' FOR UPDATE")
        confirmation = asyncio.create_task(stores.rules.confirm_replacement(RuleId("draft")))
        try:
            async with asyncio.timeout(5):
                while not await pg_pool.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_stat_activity"
                    " WHERE $1 = ANY(pg_blocking_pids(pid)))",
                    blocker_pid,
                ):
                    await asyncio.sleep(0.01)
            # Confirm must be waiting on the parent without holding the child. NOWAIT makes
            # the old child→parent implementation fail deterministically, without a sleep race.
            async with pg_pool.acquire() as probe, probe.transaction():
                assert (
                    await probe.fetchval(
                        "SELECT rule_id FROM rules WHERE rule_id='draft' FOR UPDATE NOWAIT"
                    )
                    == "draft"
                )
        finally:
            await transaction.rollback()
            await asyncio.gather(confirmation, return_exceptions=True)
        assert confirmation.result()[0].status is RuleStatus.ACTIVE


async def test_concurrent_edit_and_confirm_preserve_one_successor(pg_pool: asyncpg.Pool) -> None:
    """Fails if concurrent stale Edit/Confirm deadlocks or leaves two active successors."""
    from receptionist.core.lifecycles import IllegalLifecycleTransition

    stores = postgres_stores(pg_pool, STORE_POLICY)
    for index in range(10):
        old, draft, later = (f"{prefix}-{index}" for prefix in ("old", "draft", "later"))
        await stores.rules.save(_rule(old, RuleStatus.ACTIVE))
        await stores.rules.save_replacement(_rule(draft, RuleStatus.PROPOSED), RuleId(old))
        results = await asyncio.gather(
            stores.rules.confirm_replacement(RuleId(draft)),
            stores.rules.save_replacement(_rule(later, RuleStatus.PROPOSED), RuleId(old)),
            return_exceptions=True,
        )
        assert sum(isinstance(result, IllegalLifecycleTransition) for result in results) == 1
        assert not any(
            isinstance(result, BaseException) and not isinstance(result, IllegalLifecycleTransition)
            for result in results
        )
        active = await pg_pool.fetchval(
            "SELECT count(*) FROM rules WHERE rule_id=ANY($1::text[]) AND status='active'",
            [old, draft, later],
        )
        assert active == 1


async def test_concurrent_same_proposal_creates_one_rule(pg_pool: asyncpg.Pool) -> None:
    """Fails if simultaneous onboarding checks insert multiple copies of one proposal."""
    rules = postgres_stores(pg_pool, STORE_POLICY).rules
    first, second = await asyncio.gather(
        rules.save_proposal(_rule("proposal-a", RuleStatus.PROPOSED)),
        rules.save_proposal(_rule("proposal-b", RuleStatus.PROPOSED)),
    )
    assert first.rule_id == second.rule_id
    assert await pg_pool.fetchval("SELECT count(*) FROM rules") == 1
