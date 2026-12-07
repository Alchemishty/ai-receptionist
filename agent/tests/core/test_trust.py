from receptionist.core.models import PurposeCategory
from receptionist.core.trust import has_valid_reason
from tests.core.factories import CONFIG, claims


def test_valid_reason_needs_confident_real_purpose() -> None:
    """Fails if a sales, spam, scam or unknown purpose, or a guessed one, counts as a valid
    reason, which admits a caller to an allowed company's row (Appendix A)."""
    assert has_valid_reason(claims(purpose=PurposeCategory.BUSINESS_SERVICE), CONFIG)
    for purpose in (
        PurposeCategory.SALES,
        PurposeCategory.SPAM_ROBOCALL,
        PurposeCategory.SCAM_SUSPECTED,
        PurposeCategory.UNKNOWN,
    ):
        assert not has_valid_reason(claims(purpose=purpose), CONFIG), purpose
    guessed = claims(purpose=PurposeCategory.BUSINESS_SERVICE, purpose_confidence=0.3)
    assert not has_valid_reason(guessed, CONFIG)
