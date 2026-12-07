"""Classify identity evidence for the additive attention baseline. Pure.

Owner rules are not identity evidence: they act in the policy as permissions
(`core.rule_matching`), so no rule changes the relationship row.
"""

from __future__ import annotations

from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import (
    CallerFile,
    IdentityRecord,
    IdentityStatus,
    PurposeCategory,
    RiskAssessment,
)
from receptionist.core.triage.types import Relationship


def relationship_of(
    caller_file: CallerFile,
    claims: CanonicalClaim | None,
    identity: IdentityRecord,
    risk: RiskAssessment,
) -> tuple[Relationship, tuple[str, ...]]:
    """The first row that applies, in spec row order, and why. VIP is only a contact the
    owner marked VIP."""
    if caller_file.contact is not None:
        if caller_file.contact.is_vip:
            return Relationship.VIP, ("vip",)
        return Relationship.SAVED_CONTACT, ("saved_contact",)
    if claims is not None and claims.intent.purpose is PurposeCategory.DELIVERY:
        return Relationship.DELIVERY, ("delivery",)
    if identity.status is IdentityStatus.SINGLE_STRONG and not risk.red_flags:
        return Relationship.CLAIMED_ADMITTED, ("claimed_contact_admitted",)
    if claims is not None and (claims.name is not None or claims.relationship_group is not None):
        return Relationship.CLAIMED_NOT_ADMITTED, ("claim_not_admitted",)
    return Relationship.UNKNOWN, ("unknown",)
