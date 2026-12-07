"""Lifecycles for rules, review items and jobs. Status changes only through these functions."""

from __future__ import annotations

from enum import StrEnum

from receptionist.core.models import RuleStatus


class IllegalLifecycleTransition(Exception):
    pass


class Actor(StrEnum):
    OWNER = "owner"
    SYSTEM = "system"


class RuleLifecycleAction(StrEnum):
    PROPOSE = "propose"
    ACTIVATE = "activate"
    DISABLE = "disable"
    REENABLE = "reenable"


class ReviewStatus(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    APPLIED = "applied"
    DISMISSED = "dismissed"


class ReviewAction(StrEnum):
    ANSWER = "answer"
    APPLY = "apply"
    DISMISS = "dismiss"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    RETRYING = "retrying"
    DEAD = "dead"


class JobAction(StrEnum):
    CLAIM = "claim"
    COMPLETE = "complete"
    FAIL = "fail"
    RECLAIM = "reclaim"  # a running job whose lease expired (the store checks the lease)


_RULE_TABLE: dict[tuple[RuleStatus, RuleLifecycleAction], tuple[RuleStatus, frozenset[Actor]]] = {
    (RuleStatus.PROPOSED, RuleLifecycleAction.PROPOSE): (
        RuleStatus.PROPOSED,
        frozenset({Actor.OWNER, Actor.SYSTEM}),
    ),
    (RuleStatus.PROPOSED, RuleLifecycleAction.ACTIVATE): (
        RuleStatus.ACTIVE,
        frozenset({Actor.OWNER}),
    ),
    (RuleStatus.PROPOSED, RuleLifecycleAction.DISABLE): (
        RuleStatus.DISABLED,
        frozenset({Actor.OWNER}),
    ),
    (RuleStatus.ACTIVE, RuleLifecycleAction.DISABLE): (
        RuleStatus.DISABLED,
        frozenset({Actor.OWNER}),
    ),
    (RuleStatus.DISABLED, RuleLifecycleAction.REENABLE): (
        RuleStatus.ACTIVE,
        frozenset({Actor.OWNER}),
    ),
}

_REVIEW_TABLE: dict[tuple[ReviewStatus, ReviewAction], ReviewStatus] = {
    (ReviewStatus.OPEN, ReviewAction.ANSWER): ReviewStatus.ANSWERED,
    (ReviewStatus.OPEN, ReviewAction.DISMISS): ReviewStatus.DISMISSED,
    (ReviewStatus.ANSWERED, ReviewAction.APPLY): ReviewStatus.APPLIED,
}


def rule_transition(status: RuleStatus, action: RuleLifecycleAction, actor: Actor) -> RuleStatus:
    entry = _RULE_TABLE.get((status, action))
    if entry is None:
        raise IllegalLifecycleTransition(f"rule cannot {action} from {status}")
    target, allowed_actors = entry
    if actor not in allowed_actors:
        raise IllegalLifecycleTransition(f"{actor} may not {action} a rule; only the owner can")
    return target


def review_transition(status: ReviewStatus, action: ReviewAction) -> ReviewStatus:
    target = _REVIEW_TABLE.get((status, action))
    if target is None:
        raise IllegalLifecycleTransition(f"review item cannot {action} from {status}")
    return target


def job_transition(
    status: JobStatus, action: JobAction, attempts: int, max_attempts: int = 5
) -> JobStatus:
    """attempts counts runs already made, including the one that just failed."""
    match (status, action):
        case (JobStatus.QUEUED | JobStatus.RETRYING, JobAction.CLAIM):
            return JobStatus.RUNNING
        case (JobStatus.RUNNING, JobAction.COMPLETE):
            return JobStatus.DONE
        case (JobStatus.RUNNING, JobAction.FAIL):
            return JobStatus.DEAD if attempts >= max_attempts else JobStatus.RETRYING
        case (JobStatus.RUNNING, JobAction.RECLAIM):  # the crashed run counts as an attempt
            return JobStatus.DEAD if attempts >= max_attempts else JobStatus.RUNNING
    raise IllegalLifecycleTransition(f"job cannot {action} from {status}")
