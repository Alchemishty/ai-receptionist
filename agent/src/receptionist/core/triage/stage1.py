"""Evidence predicates shared by tracing and call facts; no pre-scoring closes."""

from receptionist.core.config import PolicyConfig
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import PurposeCategory, RiskAssessment
from receptionist.core.triage.types import EmergencySeverity


def is_emergency(claims: CanonicalClaim | None) -> bool:
    return claims is not None and claims.intent.emergency_severity is not EmergencySeverity.NONE


def is_high_risk(risk: RiskAssessment, claims: CanonicalClaim | None, config: PolicyConfig) -> bool:
    return risk.score >= config.high_risk_min or (
        claims is not None and claims.intent.purpose is PurposeCategory.SCAM_SUSPECTED
    )
