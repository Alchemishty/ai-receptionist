"""Risk signals for impersonation and scams, separate from identity confidence (identity
design §3.8). Red flags add to the score; weak signals are only recorded."""

from __future__ import annotations

from collections.abc import Sequence

from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.identity.consistency import Changed, Consistency, Consistent
from receptionist.core.models import (
    CREDENTIAL_REQUESTS,
    IdentityRecord,
    IdentityStatus,
    PurposeCategory,
    RestrictedRequest,
    RiskAssessment,
)

# Red flags are suspicious behaviour only: credential requests, coercion (money with an
# emergency story), a scam pattern, impersonation and deception. Ordinary questions and an
# institution affiliation are not (owner, 2026-11-18).
RED_FLAGS: dict[str, float] = {  # flag → weight
    "requests_restricted_info": 0.5,
    "money_urgency": 0.5,
    "poses_as_institution": 0.3,
    "contradicts_contact": 0.3,
    "story_changed": 0.3,
}
WEAK_SIGNALS = frozenset({"name_without_context", "name_unconfirmed"})


_FITS_DELIVERY = frozenset({RestrictedRequest.OTP_OR_CODE, RestrictedRequest.ADDRESS})


def _restricted_requests(claim: CanonicalClaim) -> frozenset[RestrictedRequest]:
    # Risk is relative to purpose (spec §7.5): a rider asking for the address or the order OTP
    # fits a delivery, and sets needs_owner instead of a flag (M7).
    intent = claim.intent
    if intent.purpose is PurposeCategory.DELIVERY:
        return intent.requests - _FITS_DELIVERY
    return intent.requests - {RestrictedRequest.ACT_FOR_OWNER}


def _poses_as_institution(claim: CanonicalClaim) -> bool:
    """A call the screener classifies as a scam (KYC threats, a customs-held parcel). Naming a
    bank or police is not enough (owner, 2026-11-18)."""
    return claim.intent.purpose is PurposeCategory.SCAM_SUSPECTED


def _red_flags(
    history: Sequence[CanonicalClaim],
    identity: IdentityRecord,
    consistency: Consistency,
) -> list[str]:
    flags: list[str] = []
    if any(_restricted_requests(c) & CREDENTIAL_REQUESTS for c in history):
        flags.append("requests_restricted_info")
    if any(
        RestrictedRequest.MONEY in c.intent.requests and c.intent.mentions_emergency
        for c in history
    ):
        flags.append("money_urgency")
    if any(_poses_as_institution(c) for c in history):
        flags.append("poses_as_institution")
    if identity.status is IdentityStatus.CONTRADICTED:
        flags.append("contradicts_contact")
    if isinstance(consistency, Changed):  # only a change perception can't explain
        flags.append("story_changed")
    return flags


def _weak_signals(history: Sequence[CanonicalClaim], consistency: Consistency) -> list[str]:
    signals: list[str] = []
    latest = history[-1] if history else None
    has_context = latest is not None and bool(
        latest.context_words or latest.relationship_group or latest.org
    )
    if latest and latest.name and not has_context:
        signals.append("name_without_context")
    if isinstance(consistency, Consistent) and consistency.unconfirmed:
        signals.append("name_unconfirmed")
    return signals


def assess_risk(
    history: Sequence[CanonicalClaim],
    identity: IdentityRecord,
    consistency: Consistency,
) -> RiskAssessment:
    """Red flags and weak signals across the call so far; the score sums red flags only.
    Called by the phase only, after `check_consistency` (design §3.5). Owner rules don't
    change risk: a rule decides the call regardless of it."""
    red_flags = _red_flags(history, identity, consistency)
    score = min(1.0, sum(RED_FLAGS[f] for f in red_flags))
    return RiskAssessment(score, tuple(red_flags), tuple(_weak_signals(history, consistency)))
