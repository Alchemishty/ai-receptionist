"""Run queued background jobs once: post-call processing and transliteration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

import structlog

from receptionist.brain.ports.storage import DeadJob, Job, JobKind, JobQueue, LeaseLost
from receptionist.core.lifecycles import JobStatus

type JobHandler = Callable[[Mapping[str, str]], Awaitable[object]]
_log = structlog.get_logger()


async def run_jobs_once(
    queue: JobQueue,
    handlers: Mapping[JobKind, JobHandler],
    backoff_seconds: Sequence[float],
    on_dead: Mapping[JobKind, JobHandler] | None = None,
) -> list[JobStatus]:
    """Claim and run jobs until none are ready. Failures retry with backoff, then go dead; a
    crashed worker's job is reclaimed when its lease expires. A worker whose lease was lost
    logs `job_lease_lost` and moves on (the job's new holder finishes it)."""
    statuses: list[JobStatus] = []
    while (claimed := await queue.claim_next()) is not None:
        if isinstance(claimed, DeadJob):  # a crashed worker's last try (review S2)
            statuses.append(JobStatus.DEAD)
            _log.warning(
                "job_failed",
                job_id=claimed.job.job_id,
                kind=claimed.job.kind.value,
                status=JobStatus.DEAD.value,
                error_type="LeaseExpired",
            )
            await _run_dead_handler(claimed.job, on_dead)
            continue
        job = claimed
        handler = handlers.get(job.kind)
        try:
            try:
                if handler is None:
                    raise LookupError(f"no handler registered for job kind {job.kind}")
                await handler(job.payload)
            except Exception as error:  # Any job failure must be recorded and retried.
                delay = backoff_seconds[min(job.attempts, len(backoff_seconds)) - 1]
                error_type = type(error).__name__  # never the text: it may quote the caller
                status = await queue.fail(job.job_id, job.lease_token, error_type, delay)
                _log.warning(
                    "job_failed",
                    job_id=job.job_id,
                    kind=job.kind.value,
                    status=status.value,
                    error_type=error_type,
                )
                statuses.append(status)
                if status is JobStatus.DEAD:
                    await _run_dead_handler(job, on_dead)
                continue
            await queue.complete(job.job_id, job.lease_token)
        except LeaseLost:
            _log.warning("job_lease_lost", job_id=job.job_id, kind=job.kind.value)
            continue
        statuses.append(JobStatus.DONE)
    return statuses


async def _run_dead_handler(job: Job, on_dead: Mapping[JobKind, JobHandler] | None) -> None:
    dead_handler = (on_dead or {}).get(job.kind)
    if dead_handler is None:
        return
    try:
        await dead_handler(job.payload)
    except Exception as dead_error:  # Last resort: log; nothing else can run.
        _log.error(
            "dead_job_handler_failed", job_id=job.job_id, error_type=type(dead_error).__name__
        )
