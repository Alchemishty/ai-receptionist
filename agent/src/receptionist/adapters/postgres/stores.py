"""All Postgres storage adapters over one pool."""

from __future__ import annotations

from dataclasses import dataclass

import asyncpg

from receptionist.adapters.postgres.blocks import PostgresBlockStore
from receptionist.adapters.postgres.calls import PostgresCallStore
from receptionist.adapters.postgres.contacts import PostgresContactBook
from receptionist.adapters.postgres.eval_scores import PostgresEvalScores
from receptionist.adapters.postgres.jobs import PostgresJobQueue
from receptionist.adapters.postgres.labels import PostgresTraceLabels
from receptionist.adapters.postgres.learning_writer import PostgresLearningWriter
from receptionist.adapters.postgres.memory import PostgresNumberMemory
from receptionist.adapters.postgres.notices import PostgresNoticeStore
from receptionist.adapters.postgres.orgs import PostgresOrgStore
from receptionist.adapters.postgres.owner import PostgresOwnerStore
from receptionist.adapters.postgres.reviews import PostgresReviewStore
from receptionist.adapters.postgres.rules import PostgresRuleStore
from receptionist.core.config import PolicyConfig, TimeoutConfig


@dataclass(frozen=True)
class PostgresStores:
    contacts: PostgresContactBook
    owner: PostgresOwnerStore
    rules: PostgresRuleStore
    memory: PostgresNumberMemory
    calls: PostgresCallStore
    reviews: PostgresReviewStore
    jobs: PostgresJobQueue
    labels: PostgresTraceLabels
    orgs: PostgresOrgStore
    notices: PostgresNoticeStore
    learning: PostgresLearningWriter
    eval_scores: PostgresEvalScores
    blocks: PostgresBlockStore


def postgres_stores(
    pool: asyncpg.Pool,
    policy: PolicyConfig,
    job_lease_seconds: float = TimeoutConfig.job_lease_seconds,
) -> PostgresStores:
    return PostgresStores(
        PostgresContactBook(pool),
        PostgresOwnerStore(pool),
        PostgresRuleStore(pool),
        PostgresNumberMemory(pool),
        PostgresCallStore(pool, policy),
        PostgresReviewStore(pool),
        PostgresJobQueue(pool, job_lease_seconds),
        PostgresTraceLabels(pool),
        PostgresOrgStore(pool),
        PostgresNoticeStore(pool),
        PostgresLearningWriter(pool),
        PostgresEvalScores(pool),
        PostgresBlockStore(pool),
    )
