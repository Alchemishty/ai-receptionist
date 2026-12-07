"""Trust is admission, not a score (spec §7.5): the valid-reason test for an allowed company."""

from __future__ import annotations

from receptionist.core.config import PolicyConfig
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import PurposeCategory

NOT_A_VALID_REASON = frozenset(
    {
        PurposeCategory.SALES,
        PurposeCategory.SPAM_ROBOCALL,
        PurposeCategory.SCAM_SUSPECTED,
        PurposeCategory.UNKNOWN,
    }
)


def has_valid_reason(claim: CanonicalClaim, config: PolicyConfig) -> bool:
    """Admission to an allowed company's row needs a real, confident purpose (Appendix A)."""
    return (
        claim.intent.purpose not in NOT_A_VALID_REASON
        and claim.intent.purpose_confidence >= config.purpose_confidence_min
    )
