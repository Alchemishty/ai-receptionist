"""JobQueue over Postgres: SKIP LOCKED claiming, leases with fencing tokens (a crashed worker's
job is reclaimed), lifecycle-checked status changes, backoff."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import replace

import asyncpg

from receptionist.brain.ports.storage import DeadJob, Job, JobKind, LeaseLost
from receptionist.core.lifecycles import JobAction, JobStatus, job_transition

MAX_JOB_ATTEMPTS = 5


def _to_job(row: asyncpg.Record) -> Job:
    return Job(
        row["job_id"],
        JobKind(row["kind"]),
        dict(row["payload"]),
        row["attempts"],
        JobStatus(row["status"]),
        row["lease_token"] or "",
    )


class PostgresJobQueue:
    def __init__(self, pool: asyncpg.Pool, lease_seconds: float) -> None:
        self._pool = pool
        self._lease_seconds = lease_seconds

    async def enqueue(self, kind: JobKind, payload: Mapping[str, str]) -> str:
        job_id = uuid.uuid4().hex
        await self._pool.execute(
            "INSERT INTO jobs (job_id, kind, payload, status) VALUES ($1, $2, $3, 'queued')",
            job_id,
            kind.value,
            dict(payload),
        )
        return job_id

    async def claim_next(self) -> Job | DeadJob | None:
        async with self._pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                """
                SELECT * FROM jobs
                WHERE (status IN ('queued', 'retrying') AND available_at <= now())
                   OR (status = 'running' AND lease_until < now())
                ORDER BY available_at, created_at FOR UPDATE SKIP LOCKED LIMIT 1
                """
            )
            if row is None:
                return None
            current = JobStatus(row["status"])
            action = JobAction.RECLAIM if current is JobStatus.RUNNING else JobAction.CLAIM
            status = job_transition(current, action, row["attempts"], MAX_JOB_ATTEMPTS)
            if status is JobStatus.DEAD:
                dead = await connection.fetchrow(
                    "UPDATE jobs SET status = 'dead', lease_token = NULL, lease_until = NULL,"
                    " last_error = 'LeaseExpired', updated_at = now()"
                    " WHERE job_id = $1 RETURNING *",
                    row["job_id"],
                )
                assert dead is not None  # the row is locked by this transaction
                return DeadJob(replace(_to_job(dead), lease_token=row["lease_token"] or ""))
            updated = await connection.fetchrow(
                "UPDATE jobs SET status = $2, attempts = attempts + 1, lease_token = $3,"
                " lease_until = now() + make_interval(secs => $4), updated_at = now()"
                " WHERE job_id = $1 RETURNING *",
                row["job_id"],
                status.value,
                uuid.uuid4().hex,
                self._lease_seconds,
            )
        assert updated is not None
        return _to_job(updated)

    async def _leased(
        self,
        connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record],
        job_id: str,
        lease_token: str,
    ) -> asyncpg.Record:
        row = await connection.fetchrow(
            "SELECT * FROM jobs WHERE job_id = $1 AND lease_token = $2 FOR UPDATE",
            job_id,
            lease_token,
        )
        if row is None:
            raise LeaseLost(job_id)
        return row

    async def complete(self, job_id: str, lease_token: str) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            row = await self._leased(connection, job_id, lease_token)
            status = job_transition(JobStatus(row["status"]), JobAction.COMPLETE, row["attempts"])
            await connection.execute(
                "UPDATE jobs SET status = $3, lease_token = NULL, lease_until = NULL,"
                " updated_at = now() WHERE job_id = $1 AND lease_token = $2",
                job_id,
                lease_token,
                status.value,
            )

    async def fail(
        self, job_id: str, lease_token: str, error_type: str, retry_after_seconds: float
    ) -> JobStatus:
        async with self._pool.acquire() as connection, connection.transaction():
            row = await self._leased(connection, job_id, lease_token)
            status = job_transition(
                JobStatus(row["status"]), JobAction.FAIL, row["attempts"], MAX_JOB_ATTEMPTS
            )
            await connection.execute(
                """
                UPDATE jobs SET status = $3, last_error = $4, updated_at = now(),
                  lease_token = NULL, lease_until = NULL,
                  available_at = now() + make_interval(secs => $5)
                WHERE job_id = $1 AND lease_token = $2
                """,
                job_id,
                lease_token,
                status.value,
                error_type,
                retry_after_seconds,
            )
        return status
