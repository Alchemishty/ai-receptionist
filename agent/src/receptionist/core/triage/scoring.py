"""Additive attention and independent-resolution scores. Pure, no vendor decisions.

Owner rules never deduct or cap here; they act in the policy (`core.rule_matching`)."""

from __future__ import annotations

from dataclasses import dataclass

from receptionist.core.config import PolicyConfig
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import (
    CREDENTIAL_REQUESTS,
    CallerFile,
    IdentityRecord,
    PurposeCategory,
    RiskAssessment,
)
from receptionist.core.triage.relationship import relationship_of
from receptionist.core.triage.types import (
    EmergencySeverity,
    Importance,
    Need,
    Relationship,
    Urgency,
)

CONCRETE_SEVERITIES = frozenset({EmergencySeverity.CRITICAL, EmergencySeverity.EXTREME})


@dataclass(frozen=True)
class Scores:
    attention: Importance
    resolution: float


def concrete_emergency(claim: CanonicalClaim | None) -> bool:
    return (
        claim is not None
        and claim.intent.has_concrete_reason
        and claim.intent.emergency_severity in CONCRETE_SEVERITIES
    )


def full_name(claim: CanonicalClaim | None) -> bool:
    return (
        claim is not None
        and sum(len(n.tokens) for n in (claim.name, claim.surname) if n is not None) >= 2
    )


def can_answer_dropoff(caller: CallerFile, claim: CanonicalClaim) -> bool:
    intent = claim.intent
    return (
        intent.delivery_dropoff_requested
        and intent.purpose is PurposeCategory.DELIVERY
        and not intent.needs_owner
        and not intent.requests
        and not intent.message_requested
        and not intent.wants_callback
        and not intent.caller_said_goodbye
        and intent.requested_person is None
        and not concrete_emergency(claim)
        and bool(caller.owner.delivery_instructions.strip())
    )


def assess(
    caller: CallerFile,
    claim: CanonicalClaim | None,
    identity: IdentityRecord,
    risk: RiskAssessment,
    config: PolicyConfig,
) -> Scores:
    relationship, reasons = relationship_of(caller, claim, identity, risk)
    parts = list(reasons)
    named = claim is not None and claim.name is not None
    substantive = claim is not None and claim.intent.has_concrete_reason
    baseline = {
        Relationship.VIP: config.vip_start,
        Relationship.SAVED_CONTACT: config.approved_start,
        Relationship.CLAIMED_ADMITTED: config.approved_start,
    }.get(
        relationship,
        config.named_unknown_start
        if named
        else config.anonymous_reason_start
        if substantive
        else 0.0,
    )
    if relationship is Relationship.DELIVERY and claim is not None and claim.intent.needs_owner:
        baseline = max(baseline, config.named_unknown_start)
    points = baseline
    parts.append(f"identity:{baseline * 100:g}")
    need = Need.ROUTINE
    resolution = 0.0
    sales = claim is not None and (
        claim.intent.sales_pitch
        or claim.intent.purpose in (PurposeCategory.SALES, PurposeCategory.SPAM_ROBOCALL)
    )
    concrete = concrete_emergency(claim)
    if claim is not None:
        intent = claim.intent
        parts.append(f"emergency_severity:{intent.emergency_severity.value}")
        if concrete:
            points += config.concrete_emergency_points
            parts.append(f"concrete_emergency:+{config.concrete_emergency_points * 100:g}")
            need = Need.EMERGENCY
        elif not sales and (
            (intent.urgency in (Urgency.NOW, Urgency.EMERGENCY) and intent.needs_owner)
            or intent.emergency_severity is EmergencySeverity.CLAIMED
        ):
            # A bare claim with neither identity nor reason earns no urgency contribution.
            if named or caller.contact is not None or substantive:
                points += config.act_now_points
                parts.append(f"act_now:+{config.act_now_points * 100:g}")
                need = Need.ACT_NOW
        elif intent.urgency is Urgency.TODAY:
            need = Need.TIME_SENSITIVE
        if sales:
            if not concrete:
                need = Need.PITCH
            if caller.contact is None:
                points -= config.unsolicited_sales_penalty
                parts.append(f"unsolicited_sales:-{config.unsolicited_sales_penalty * 100:g}")
        if intent.abuse_or_threat_only:
            points -= config.abusive_message_penalty
            parts.append(f"abusive_message:-{config.abusive_message_penalty * 100:g}")
        sensitive = intent.requests & CREDENTIAL_REQUESTS
        if (
            sensitive
            and caller.contact is None
            and intent.purpose is not PurposeCategory.DELIVERY
            and not concrete
        ):
            points -= config.sensitive_request_penalty
            parts.append(f"sensitive_request:-{config.sensitive_request_penalty * 100:g}")
        # Named, unverified callers with a substantive non-sales message earn message
        # handling even for disputes/ultimatums (owner's labelled debt examples).
        if (
            caller.contact is None
            and full_name(claim)
            and substantive
            and not sales
            and not sensitive
        ):
            points = max(config.message_min, points)
            parts.append(f"identified_message_floor:{config.message_min * 100:g}")
        if (
            intent.purpose is PurposeCategory.DELIVERY
            and substantive
            and not intent.needs_owner
            and not intent.requests
            and caller.owner.delivery_instructions.strip()
            and (not intent.delivery_dropoff_requested or can_answer_dropoff(caller, claim))
        ):
            resolution = 1.0 if intent.request_resolved else 0.90
    if not concrete:
        points = min(config.non_concrete_emergency_cap, points)
    points = min(1.0, points)
    parts.append(f"resolution:{resolution * 100:g}")
    return Scores(
        Importance(round(max(0.0, min(1.0, points)), 8), relationship, need, tuple(parts)),
        resolution,
    )
