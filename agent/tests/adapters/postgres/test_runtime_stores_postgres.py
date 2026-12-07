import asyncio

import asyncpg
import pytest

from receptionist.adapters.postgres.directory import PostgresDirectorySource
from receptionist.adapters.postgres.pool import PostgresTarget
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.brain.ports.storage import EntryPoint, JobKind
from receptionist.core.ids import RuleId
from receptionist.core.lifecycles import Actor, IllegalLifecycleTransition, RuleLifecycleAction
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from tests.adapters.postgres.conftest import STORE_POLICY
from tests.contracts.storage_contract import ALL_CONTRACTS
from tests.contracts.stores import Stores

pytestmark = pytest.mark.db

_TABLES = (
    "jobs, review_items, llm_calls, spans, trace_labels, decisions, call_turns, call_events, "
    "calls, number_memory, orgs, rules, contact_phones, contact_name_tokens, contacts, "
    "name_tokens, owner_profile"
)


@pytest.mark.parametrize("contract", ALL_CONTRACTS, ids=lambda c: c.__name__)
async def test_postgres_stores_meet_contract(
    contract,  # type: ignore[no-untyped-def]  # parametrised contract runner
    pg_pool: asyncpg.Pool,
    database_url: str,
) -> None:
    """Fails if any Postgres store drifts from the behaviour the fakes promise."""

    async def make() -> Stores:
        await pg_pool.execute(f"TRUNCATE {_TABLES} CASCADE")
        bundle = postgres_stores(pg_pool, STORE_POLICY)
        return Stores(
            bundle.contacts,
            bundle.contacts,
            bundle.contacts,
            bundle.owner,
            bundle.rules,
            bundle.memory,
            bundle.calls,
            bundle.reviews,
            bundle.jobs,
            bundle.labels,
            bundle.orgs,
            bundle.notices,
            PostgresDirectorySource(pg_pool, PostgresTarget(database_url)),
            bundle.learning,
            bundle.blocks,
        )

    await contract(make)


async def test_claim_next_is_safe_under_concurrency(pg_pool: asyncpg.Pool) -> None:
    """Fails if two workers claim the same post-call job (FOR UPDATE SKIP LOCKED)."""
    jobs = postgres_stores(pg_pool, STORE_POLICY).jobs
    for i in range(5):
        await jobs.enqueue(JobKind.POST_CALL, {"call_id": f"c{i}"})
    claims = await asyncio.gather(*(jobs.claim_next() for _ in range(8)))
    claimed_ids = [job.job_id for job in claims if job is not None]
    assert len(claimed_ids) == 5 and len(set(claimed_ids)) == 5


async def test_rule_status_change_goes_through_lifecycle(pg_pool: asyncpg.Pool) -> None:
    """Fails if the store writes a status without rule_transition validating it."""
    rules = postgres_stores(pg_pool, STORE_POLICY).rules
    await rules.save(
        Rule(
            RuleId("d1"),
            RuleScope.WORD,
            "loan offer",
            RuleAction.DECLINE,
            "",
            RuleStatus.DISABLED,
            "owner",
            None,
        )
    )
    with pytest.raises(IllegalLifecycleTransition):
        await rules.change_status(RuleId("d1"), RuleLifecycleAction.REENABLE, Actor.SYSTEM)
    row = await pg_pool.fetchrow("SELECT status FROM rules WHERE rule_id = 'd1'")
    assert row is not None and row["status"] == "disabled"


async def test_replaced_rule_records_its_replacement(pg_pool: asyncpg.Pool) -> None:
    """Fails if a rule disabled by a later owner answer doesn't name the rule that replaced
    it (`rules.replaced_by`, migration 014), so the history can't show why it stopped."""
    from datetime import UTC, datetime

    from receptionist.brain.ports.storage import NewCall, NewReviewItem, ReviewAnswer
    from receptionist.core.ids import CallId, NumberE164
    from receptionist.core.learning_plan import (
        CreateRule,
        DisableRule,
        LearningPlan,
        MarkApplied,
        ReviewOpen,
        RuleActive,
    )

    stores = postgres_stores(pg_pool, STORE_POLICY)
    number = NumberE164("+919990000777")
    await stores.calls.create(
        NewCall(
            CallId("c1"),
            number,
            number,
            None,
            "v1",
            datetime(2026, 11, 16, tzinfo=UTC),
            entry_point=EntryPoint.TEXT,
        )
    )
    review_id = await stores.reviews.create(NewReviewItem(CallId("c1"), "q", (), {}))
    assert review_id is not None
    old = Rule(
        RuleId("old"),
        RuleScope.NUMBER,
        number,
        RuleAction.DECLINE,
        "",
        RuleStatus.ACTIVE,
        "owner",
        None,
    )
    new = Rule(
        RuleId("new"),
        RuleScope.NUMBER,
        number,
        RuleAction.TAKE_MESSAGE,
        "",
        RuleStatus.ACTIVE,
        "owner",
        None,
    )
    await stores.rules.save(old)
    await stores.learning.apply(
        LearningPlan(
            review_id,
            (ReviewOpen(review_id), RuleActive(old.rule_id)),
            (
                CreateRule(new),
                DisableRule(old.rule_id, new.rule_id),
                MarkApplied(review_id, ReviewAnswer("take_message", None, None)),
            ),
        )
    )
    rows = await pg_pool.fetch("SELECT rule_id, status, replaced_by FROM rules ORDER BY rule_id")
    assert [tuple(r) for r in rows] == [("new", "active", None), ("old", "disabled", "new")]


async def test_malformed_stored_review_result_fails_loudly(pg_pool: asyncpg.Pool) -> None:
    """Fails if a stored review result of the wrong shape is silently trimmed into a
    smaller result instead of raising with the review named."""
    from datetime import UTC, datetime

    from receptionist.brain.ports.storage import NewCall, NewReviewItem
    from receptionist.core.ids import CallId
    from receptionist.core.learning_plan import LearningPlan, ReviewOpen

    stores = postgres_stores(pg_pool, STORE_POLICY)
    await stores.calls.create(
        NewCall(
            CallId("c1"),
            None,
            "anon",
            None,
            "v1",
            datetime(2026, 11, 16, tzinfo=UTC),
            entry_point=EntryPoint.TEXT,
        )
    )
    review_id = await stores.reviews.create(NewReviewItem(CallId("c1"), "q", (), {}))
    await pg_pool.execute(
        "UPDATE review_items SET status = 'applied', result = $2 WHERE review_id = $1",
        review_id,
        {"rules": ["not-a-rule"], "replaced": []},
    )
    with pytest.raises(ValueError, match=f"review {review_id}: stored result"):
        await stores.learning.apply(LearningPlan(review_id, (ReviewOpen(review_id),), ()))


async def _expire_leases(pool: asyncpg.Pool) -> None:
    await pool.execute(
        "UPDATE jobs SET lease_until = now() - interval '1 second' WHERE status = 'running'"
    )


async def test_postgres_expired_lease_is_reclaimed_and_fenced(pg_pool: asyncpg.Pool) -> None:
    """Fails if Postgres leaves a crashed worker's job `running` forever, doesn't count the
    reclaim as an attempt, or lets the stale worker complete it (Review Focus 2)."""
    from receptionist.brain.ports.storage import Job, LeaseLost

    jobs = postgres_stores(pg_pool, STORE_POLICY).jobs
    job_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    stale = await jobs.claim_next()
    assert isinstance(stale, Job)
    assert await jobs.claim_next() is None  # the 120 s lease still holds
    await _expire_leases(pg_pool)
    fresh = await jobs.claim_next()
    assert isinstance(fresh, Job)
    assert (fresh.job_id, fresh.attempts) == (job_id, 2)
    with pytest.raises(LeaseLost, match=job_id):
        await jobs.complete(job_id, stale.lease_token)
    await jobs.complete(job_id, fresh.lease_token)
    row = await pg_pool.fetchrow("SELECT status, attempts FROM jobs WHERE job_id = $1", job_id)
    assert tuple(row) == ("done", 2)


async def test_postgres_reclaim_at_limit_is_dead(pg_pool: asyncpg.Pool) -> None:
    """Fails if a job whose worker crashed on every one of its five tries is run a sixth
    time or vanishes, instead of being marked dead and returned as `DeadJob` (review S2)."""
    from receptionist.brain.ports.storage import DeadJob, Job

    jobs = postgres_stores(pg_pool, STORE_POLICY).jobs
    job_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    for _ in range(5):
        assert isinstance(await jobs.claim_next(), Job)
        await _expire_leases(pg_pool)
    dead = await jobs.claim_next()
    assert isinstance(dead, DeadJob) and dead.job.job_id == job_id
    assert await jobs.claim_next() is None
    row = await pg_pool.fetchrow(
        "SELECT status, attempts, lease_token FROM jobs WHERE job_id = $1", job_id
    )
    assert tuple(row) == ("dead", 5, None)


@pytest.mark.parametrize("race_at", ["before_lookup", "after_lookup"])
async def test_save_contact_cannot_overwrite_or_orphan_on_concurrent_import(
    pg_pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch, race_at: str
) -> None:
    """Regression: a concurrent import must leave its contact intact and the review open,
    whether it wins before the new-contact lookup or after the lookup saw no owner."""
    from receptionist.adapters.postgres import learning_writer as module
    from receptionist.brain.ports.storage import ContactImportRow
    from receptionist.core.learning_plan import (
        NumberUnowned,
        PreconditionFailed,
        ReviewAnswer,
        SaveContact,
    )
    from receptionist.core.lifecycles import ReviewStatus
    from tests.contracts.learning_contract import NUMBER, open_review, plan

    stores = postgres_stores(pg_pool, STORE_POLICY)
    review_id = await open_review(stores)
    original = module.upsert_contact_rows
    inserted = False

    async def import_existing() -> None:
        nonlocal inserted
        if not inserted:
            inserted = True
            await stores.contacts.upsert_contacts(
                [ContactImportRow("Existing Owner", (NUMBER,), None, (), False, None)]
            )

    class RaceConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        async def fetchval(self, query, *args):
            value = await self.connection.fetchval(query, *args)
            if query.startswith("SELECT contact_id FROM contact_phones"):
                await import_existing()
            return value

    async def racing_upsert(connection, rows, *, new_only=False):
        if race_at == "before_lookup":
            await import_existing()
        wrapped = RaceConnection(connection) if race_at == "after_lookup" else connection
        return await original(wrapped, rows, new_only=new_only)

    monkeypatch.setattr(module, "upsert_contact_rows", racing_upsert)
    write = plan(
        review_id,
        (NumberUnowned(NUMBER),),
        (SaveContact("Vikram Mehta", NUMBER),),
        ReviewAnswer("save_contact", None, None),
    )
    with pytest.raises(PreconditionFailed):
        await stores.learning.apply(write)
    contact = await stores.contacts.find_by_number(NUMBER)
    assert contact is not None and contact.display_name == "Existing Owner"
    assert await pg_pool.fetchval("SELECT count(*) FROM contacts") == 1
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.OPEN
