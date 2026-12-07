"""run_jobs_once with leases: crashed workers' jobs come back, stale workers are fenced off."""

from collections.abc import Mapping

import pytest
import structlog

from receptionist.adapters.fakes.call_runtime import FakeClock
from receptionist.adapters.fakes.storage import InMemoryJobQueue
from receptionist.brain.jobs import run_jobs_once
from receptionist.brain.ports.storage import DeadJob, Job, JobKind, LeaseLost
from receptionist.core.lifecycles import JobStatus

LEASE_SECONDS = 120


def queue() -> tuple[InMemoryJobQueue, FakeClock]:
    clock = FakeClock()
    return InMemoryJobQueue(clock, lease_seconds=LEASE_SECONDS), clock


async def claim(jobs: InMemoryJobQueue) -> Job:
    job = await jobs.claim_next()
    assert isinstance(job, Job)
    return job


async def test_crashed_worker_job_is_reclaimed() -> None:
    """Fails if a job whose worker died mid-run stays `running` forever (the call never
    gets its summary) instead of being claimed again once its lease expires."""
    jobs, clock = queue()
    await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    first = await claim(jobs)
    assert await jobs.claim_next() is None  # the lease still holds
    clock.advance(LEASE_SECONDS + 1)
    second = await claim(jobs)
    assert (second.job_id, second.attempts, second.status) == (first.job_id, 2, JobStatus.RUNNING)
    assert second.lease_token != first.lease_token


async def test_stale_worker_cannot_complete() -> None:
    """Fails if a worker whose lease expired and was reclaimed can still complete or fail
    the job, so the job is finished twice or its new run is overwritten (Review Focus 2)."""
    jobs, clock = queue()
    job_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    stale = await claim(jobs)
    clock.advance(LEASE_SECONDS + 1)
    fresh = await claim(jobs)
    with pytest.raises(LeaseLost, match=job_id):
        await jobs.complete(job_id, stale.lease_token)
    with pytest.raises(LeaseLost, match=job_id):
        await jobs.fail(job_id, stale.lease_token, "ValueError", 0)
    await jobs.complete(job_id, fresh.lease_token)
    assert jobs.status_of(job_id) is JobStatus.DONE


async def test_stale_worker_lease_lost_is_logged_and_loop_continues() -> None:
    """Fails if a LeaseLost from complete() crashes the worker loop instead of being
    logged as `job_lease_lost` and moving on to the next job."""
    jobs, clock = queue()
    first_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    second_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c2"})
    ran: list[str] = []

    async def slow_handler(payload: Mapping[str, str]) -> None:
        ran.append(payload["call_id"])
        if payload["call_id"] == "c1":
            clock.advance(LEASE_SECONDS + 1)  # overran its lease ...
            reclaimed = await jobs.claim_next()  # ... and another worker took it
            assert isinstance(reclaimed, Job) and reclaimed.job_id == first_id

    with structlog.testing.capture_logs() as logs:
        statuses = await run_jobs_once(jobs, {JobKind.POST_CALL: slow_handler}, (0,))
    assert ran == ["c1", "c2"]
    assert statuses == [JobStatus.DONE]  # only c2; c1 belongs to the other worker now
    assert jobs.status_of(second_id) is JobStatus.DONE
    assert [e for e in logs if e["event"] == "job_lease_lost"] == [
        {"event": "job_lease_lost", "job_id": first_id, "kind": "post_call", "log_level": "warning"}
    ]


async def test_reclaim_at_limit_runs_dead_handler() -> None:
    """Fails if a job whose worker crashed on its fifth try vanishes silently (review S2):
    it must go dead, run the on-dead handler once, and not stop other jobs."""
    jobs, clock = queue()
    crashed_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "crashed"})
    for _ in range(5):  # five runs that each crash without completing
        job = await claim(jobs)
        assert job.job_id == crashed_id
        clock.advance(LEASE_SECONDS + 1)
    await jobs.enqueue(JobKind.POST_CALL, {"call_id": "healthy"})
    handled: list[str] = []
    dead: list[str] = []

    async def handler(payload: Mapping[str, str]) -> None:
        handled.append(payload["call_id"])

    async def on_dead(payload: Mapping[str, str]) -> None:
        dead.append(payload["call_id"])

    statuses = await run_jobs_once(
        jobs, {JobKind.POST_CALL: handler}, (0,), {JobKind.POST_CALL: on_dead}
    )
    assert dead == ["crashed"]
    assert handled == ["healthy"]
    assert statuses == [JobStatus.DEAD, JobStatus.DONE]
    assert jobs.status_of(crashed_id) is JobStatus.DEAD
    assert await jobs.claim_next() is None


async def test_dead_job_is_returned_as_dead_job() -> None:
    """Fails if claim_next hands a worker an expired job already at the attempt limit to
    run a sixth time, instead of returning it as `DeadJob`."""
    jobs, clock = queue()
    await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    for _ in range(5):
        await claim(jobs)
        clock.advance(LEASE_SECONDS + 1)
    dead = await jobs.claim_next()
    assert isinstance(dead, DeadJob) and dead.job.status is JobStatus.DEAD


async def test_last_error_is_type_only() -> None:
    """Fails if a handler's exception text (which may quote the caller) is stored as the
    job's last error instead of the exception type alone (privacy constraint)."""
    jobs, _ = queue()
    job_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})

    async def failing(payload: Mapping[str, str]) -> None:
        raise ValueError("caller said X")

    await run_jobs_once(jobs, {JobKind.POST_CALL: failing}, (60,))
    assert jobs.last_error_of(job_id) == "ValueError"


async def test_lease_lost_on_fail_is_logged_and_loop_continues() -> None:
    """Fails if a handler error whose `fail()` is refused (the lease went to another worker)
    crashes the loop or records a status, instead of logging `job_lease_lost` and moving on."""
    jobs, clock = queue()
    first_id = await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    await jobs.enqueue(JobKind.POST_CALL, {"call_id": "c2"})

    async def handler(payload: Mapping[str, str]) -> None:
        if payload["call_id"] == "c1":
            clock.advance(LEASE_SECONDS + 1)
            assert isinstance(await jobs.claim_next(), Job)  # another worker took it
            raise ValueError("overran")

    with structlog.testing.capture_logs() as logs:
        statuses = await run_jobs_once(jobs, {JobKind.POST_CALL: handler}, (0,))
    assert statuses == [JobStatus.DONE]
    assert jobs.status_of(first_id) is JobStatus.RUNNING  # the other worker's run
    assert [e["job_id"] for e in logs if e["event"] == "job_lease_lost"] == [first_id]
