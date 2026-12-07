"""Forward grants, decline holds and the callback's use of a grant (spec §7.5). Pure."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

from receptionist.core.config import PolicyConfig
from receptionist.core.ids import CallId
from receptionist.core.models import CallerFile, OwnerMode, RuleAction
from receptionist.core.rule_matching import resolve_rules
from receptionist.core.triage.mode import effective_mode
from receptionist.core.triage.routing import route
from receptionist.core.triage.types import DeclineHold, ForwardGrant, HoldEnd, Importance, Route

_DROPPED = frozenset({HoldEnd.CALLER_HUNG_UP, HoldEnd.ERROR, HoldEnd.TIMED_OUT})


@dataclass(frozen=True)
class KeepGrant:
    """Write nothing: the stored grant (if any) stays as it is."""


@dataclass(frozen=True)
class ClearGrant:
    """The grant was used and not renewed: single use."""


@dataclass(frozen=True)
class SetGrant:
    grant: ForwardGrant


type GrantWrite = KeepGrant | ClearGrant | SetGrant


@dataclass(frozen=True)
class GrantFacts:
    number_known: bool
    facts_missing: bool  # the number facts read timed out: the stored grant was unseen
    had_grant: bool
    reached_ring: bool
    hold_end: HoldEnd | None
    last_risk_high: bool  # the last risk assessment the call applied (owner, 2026-11-14)
    importance: Importance | None
    ended_at: datetime
    call_id: CallId
    mode: OwnerMode = OwnerMode.NORMAL


def eligible_for_grant(facts: GrantFacts) -> bool:
    """A successfully screened call the policy rang, dropped without connecting."""
    return facts.reached_ring and facts.hold_end in _DROPPED


def grant_at_end(facts: GrantFacts, config: PolicyConfig) -> GrantWrite:
    if not facts.number_known:
        return KeepGrant()
    if eligible_for_grant(facts):
        if facts.importance is None:
            raise ValueError(
                f"call {facts.call_id} reached ring level with no importance to retain"
            )
        expires_at = facts.ended_at + timedelta(minutes=config.forward_grant_minutes)
        retained = replace(
            facts.importance,
            reasons=(
                *tuple(r for r in facts.importance.reasons if not r.startswith("grant_mode:")),
                next(
                    (
                        r.replace("ring_mode:", "grant_mode:")
                        for r in facts.importance.reasons
                        if r.startswith("ring_mode:")
                    ),
                    f"grant_mode:{facts.mode.value}",
                ),
            ),
        )
        return SetGrant(ForwardGrant(expires_at, retained, facts.call_id))
    if facts.facts_missing:
        return KeepGrant()  # Decision 12: the grant couldn't be seen, so it isn't touched
    if facts.had_grant:
        return ClearGrant()
    return KeepGrant()


def decline_hold_at_end(
    number_known: bool, hold_end: HoldEnd | None, ended_at: datetime, config: PolicyConfig
) -> DeclineHold | None:
    """An explicit owner decline holds that caller (a known number) for the hold window."""
    if not number_known or hold_end is not HoldEnd.OWNER_DECLINED:
        return None
    return DeclineHold(ended_at + timedelta(minutes=config.decline_hold_minutes))


class CallbackGreeting(StrEnum):
    NONE = "none"
    RING_AGAIN = "ring_again"
    CUT_OFF = "cut_off"
    ALWAYS_RING = "always_ring"  # an owner Always ring rule rings at the greeting


def callback_use(
    caller_file: CallerFile, at: datetime, config: PolicyConfig
) -> tuple[CallbackGreeting, float]:
    """How a callback inside a grant's window starts: rung at once (the retained score still
    rings in the current mode), or screened with that score as a floor."""
    memory = caller_file.memory
    grant = memory.forward_grant if memory is not None else None
    if memory is None or grant is None or grant.expires_at <= at:
        return CallbackGreeting.NONE, 0.0
    mode = effective_mode(caller_file.owner, at)
    if f"grant_mode:{mode.value}" not in grant.importance.reasons:
        return CallbackGreeting.NONE, 0.0
    rules = resolve_rules(caller_file)
    if rules.conflicts or rules.action in (
        RuleAction.NEVER_RING,
        RuleAction.TAKE_MESSAGE,
        RuleAction.DECLINE,
    ):
        return CallbackGreeting.NONE, 0.0
    hold = memory.decline_hold
    hold_active = hold is not None and hold.expires_at > at
    score = grant.importance.score
    mode = effective_mode(caller_file.owner, at)
    if route(score, mode, hold_active, False, config) is Route.RING:
        return CallbackGreeting.RING_AGAIN, score
    return CallbackGreeting.NONE, 0.0
