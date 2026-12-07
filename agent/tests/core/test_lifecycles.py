"""Every (status, action[, actor]) pair of the rule, review and job lifecycles, written out
literally so a change to the source tables has to change this file too."""

import itertools

import pytest

from receptionist.core.lifecycles import (
    Actor,
    IllegalLifecycleTransition,
    JobAction,
    JobStatus,
    ReviewAction,
    ReviewStatus,
    RuleLifecycleAction,
    job_transition,
    review_transition,
    rule_transition,
)
from receptionist.core.models import RuleStatus

_R = RuleStatus
_RA = RuleLifecycleAction
_O, _S = Actor.OWNER, Actor.SYSTEM

# Legal rule transitions; every other (status, action, actor) is illegal.
RULE_LEGAL: dict[tuple[RuleStatus, RuleLifecycleAction, Actor], RuleStatus] = {
    (_R.PROPOSED, _RA.PROPOSE, _O): _R.PROPOSED,
    (_R.PROPOSED, _RA.PROPOSE, _S): _R.PROPOSED,  # the post-call worker proposes
    (_R.PROPOSED, _RA.ACTIVATE, _O): _R.ACTIVE,  # only the owner activates (A7)
    (_R.PROPOSED, _RA.DISABLE, _O): _R.DISABLED,
    (_R.ACTIVE, _RA.DISABLE, _O): _R.DISABLED,
    (_R.DISABLED, _RA.REENABLE, _O): _R.ACTIVE,  # the system never re-enables
}

REVIEW_LEGAL: dict[tuple[ReviewStatus, ReviewAction], ReviewStatus] = {
    (ReviewStatus.OPEN, ReviewAction.ANSWER): ReviewStatus.ANSWERED,
    (ReviewStatus.OPEN, ReviewAction.DISMISS): ReviewStatus.DISMISSED,
    (ReviewStatus.ANSWERED, ReviewAction.APPLY): ReviewStatus.APPLIED,
}

# FAIL from RUNNING depends on attempts; test_job_retries_until_max_then_dead covers it.
JOB_LEGAL: dict[tuple[JobStatus, JobAction], JobStatus] = {
    (JobStatus.QUEUED, JobAction.CLAIM): JobStatus.RUNNING,
    (JobStatus.RETRYING, JobAction.CLAIM): JobStatus.RUNNING,
    (JobStatus.RUNNING, JobAction.COMPLETE): JobStatus.DONE,
    (JobStatus.RUNNING, JobAction.RECLAIM): JobStatus.RUNNING,  # lease expired (SQL checks it)
}


@pytest.mark.parametrize(
    ("status", "action", "actor"),
    list(itertools.product(RuleStatus, RuleLifecycleAction, Actor)),
)
def test_rule_lifecycle_matches_table(
    status: RuleStatus, action: RuleLifecycleAction, actor: Actor
) -> None:
    """Fails if a learned rule can activate or re-enable without the owner (A7), if the owner
    can't confirm, disable or re-enable a rule, or if any unlisted change is accepted."""
    expected = RULE_LEGAL.get((status, action, actor))
    if expected is None:
        with pytest.raises(IllegalLifecycleTransition):
            rule_transition(status, action, actor)
    else:
        assert rule_transition(status, action, actor) is expected


@pytest.mark.parametrize(("status", "action"), list(itertools.product(ReviewStatus, ReviewAction)))
def test_review_lifecycle_matches_table(status: ReviewStatus, action: ReviewAction) -> None:
    """Fails if rules can be applied from a review the owner never answered, if an applied
    review can be dismissed (hiding the rules it created), or if any unlisted change is
    accepted."""
    expected = REVIEW_LEGAL.get((status, action))
    if expected is None:
        with pytest.raises(IllegalLifecycleTransition):
            review_transition(status, action)
    else:
        assert review_transition(status, action) is expected


_JOB_PAIRS = [
    pair
    for pair in itertools.product(JobStatus, JobAction)
    if pair != (JobStatus.RUNNING, JobAction.FAIL)
]


@pytest.mark.parametrize(("status", "action"), _JOB_PAIRS)
def test_job_lifecycle_matches_table(status: JobStatus, action: JobAction) -> None:
    """Fails if a job that was never claimed can be marked done, if a job waiting to retry
    can't be picked up again, or if any unlisted change is accepted."""
    expected = JOB_LEGAL.get((status, action))
    if expected is None:
        with pytest.raises(IllegalLifecycleTransition):
            job_transition(status, action, attempts=1)
    else:
        assert job_transition(status, action, attempts=1) is expected


def test_job_retries_until_max_then_dead() -> None:
    """Fails if a failing post-call job retries forever or gives up too early."""
    assert job_transition(JobStatus.RUNNING, JobAction.FAIL, attempts=4) is JobStatus.RETRYING
    assert job_transition(JobStatus.RUNNING, JobAction.FAIL, attempts=5) is JobStatus.DEAD


def test_job_reclaim_at_limit_is_dead() -> None:
    """Fails if a crashed worker's job is reclaimed forever, or dies before its last try:
    a reclaim counts an attempt, so an expired job that already ran the maximum is dead."""
    assert job_transition(JobStatus.RUNNING, JobAction.RECLAIM, attempts=4) is JobStatus.RUNNING
    assert job_transition(JobStatus.RUNNING, JobAction.RECLAIM, attempts=5) is JobStatus.DEAD
