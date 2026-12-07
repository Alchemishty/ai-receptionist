import pytest

from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.identity.consistency import (
    Consistent,
    NameConfirmations,
    check_consistency,
)
from receptionist.core.models import (
    IdentityRecord,
    IdentityStatus,
    PurposeCategory,
    RestrictedRequest,
    RiskAssessment,
    Verification,
)
from receptionist.core.orgs import Org, OrgId, build_org_index
from receptionist.core.risk import assess_risk
from tests.core.factories import CONFIG, claims

NONE_RECORD = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
AMBIGUOUS_RECORD = IdentityRecord(IdentityStatus.AMBIGUOUS, Verification.CLAIMED_UNVERIFIED, (), 0)
CONTRADICTED_RECORD = IdentityRecord(
    IdentityStatus.CONTRADICTED, Verification.CLAIMED_UNVERIFIED, (), 0
)


def _risk(history: list[CanonicalClaim], identity: IdentityRecord) -> RiskAssessment:
    """Risk as the phase computes it: consistency first, then risk (design §3.5)."""
    return assess_risk(history, identity, check_consistency(history, NameConfirmations(), CONFIG))


def test_credential_request_from_claimed_identity_is_high_risk() -> None:
    """Fails if 'I'm Rahul, read me the OTP' isn't flagged: asking for a code is a credential
    request, the one kind of information request that is suspicious (owner, 2026-11-18)."""
    risk = _risk(
        [claims(name="Rahul", requests=frozenset({RestrictedRequest.OTP_OR_CODE}))],
        AMBIGUOUS_RECORD,
    )
    assert risk.score >= CONFIG.high_risk_min
    assert "requests_restricted_info" in risk.red_flags


@pytest.mark.parametrize(
    "request_kind",
    [
        RestrictedRequest.OWNER_LOCATION,
        RestrictedRequest.OWNER_SCHEDULE,
        RestrictedRequest.ADDRESS,
        RestrictedRequest.OTHER_CONTACT,
    ],
)
def test_ordinary_information_requests_are_not_red_flags(
    request_kind: RestrictedRequest,
) -> None:
    """Regression (owner, 2026-11-18): fails if 'Meera kahan hai?', 'when is she free?', an
    address or someone else's number raises a red flag. Asking isn't malicious; the assistant
    just doesn't disclose. Any red flag withdraws a full-name contact claim's trust and shows
    on the owner's card."""
    risk = _risk([claims(name="Kavita", requests=frozenset({request_kind}))], AMBIGUOUS_RECORD)
    assert "requests_restricted_info" not in risk.red_flags
    assert risk.score == 0


def test_story_change_flagged() -> None:
    """Fails if a caller who changes their name mid-call to one no mishearing explains isn't
    flagged."""
    risk = _risk([claims(name="Rahul"), claims(name="Vikram")], NONE_RECORD)
    assert "story_changed" in risk.red_flags


def test_money_urgency_flagged() -> None:
    """Fails if 'urgent, send money' isn't flagged as a scam pattern."""
    risk = _risk(
        [claims(requests=frozenset({RestrictedRequest.MONEY}), mentions_emergency=True)],
        NONE_RECORD,
    )
    assert "money_urgency" in risk.red_flags
    assert risk.score >= CONFIG.high_risk_min


def test_scam_pattern_flagged() -> None:
    """Fails if a call the screener classifies as a scam (KYC threats, customs-held parcel)
    isn't flagged: that is deceptive behaviour, not an affiliation."""
    risk = _risk(
        [claims(org_name="State Bank KYC desk", purpose=PurposeCategory.SCAM_SUSPECTED)],
        NONE_RECORD,
    )
    assert "poses_as_institution" in risk.red_flags


@pytest.mark.parametrize("org_name", ["State Bank KYC desk", "Mumbai Police", "Income Tax"])
def test_institution_affiliation_alone_is_not_flagged(org_name: str) -> None:
    """Regression (owner, 2026-11-18): fails if a bank, police or tax name alone raises a red
    flag. A genuine relationship manager or officer is not suspicious for saying who they
    work for."""
    risk = _risk([claims(org_name=org_name, purpose=PurposeCategory.BUSINESS_SERVICE)], NONE_RECORD)
    assert risk.red_flags == ()


def test_contradiction_flagged() -> None:
    """Fails if a claim that contradicts the saved contact adds no risk."""
    risk = _risk([claims(name="Suresh")], CONTRADICTED_RECORD)
    assert "contradicts_contact" in risk.red_flags


def test_plain_delivery_is_low_risk() -> None:
    """Fails if an ordinary delivery call is treated as risky."""
    risk = _risk([claims(purpose=PurposeCategory.DELIVERY)], NONE_RECORD)
    assert risk.score < CONFIG.high_risk_min
    assert risk.red_flags == ()


def test_otp_request_alone_is_high_risk() -> None:
    """Fails if asking for an OTP isn't enough to stop escalation."""
    risk = _risk([claims(requests=frozenset({RestrictedRequest.OTP_OR_CODE}))], NONE_RECORD)
    assert risk.score >= CONFIG.high_risk_min


def test_delivery_rider_asking_for_otp_is_not_scam() -> None:
    """Fails if a real delivery rider asking for the order OTP is flagged as a scam."""
    risk = _risk(
        [
            claims(
                purpose=PurposeCategory.DELIVERY,
                requests=frozenset({RestrictedRequest.OTP_OR_CODE}),
            )
        ],
        NONE_RECORD,
    )
    assert risk.score < CONFIG.high_risk_min


def test_adding_surname_is_not_story_change() -> None:
    """Fails if 'Rahul' followed by 'Rahul Verma' is flagged as a changed story."""
    risk = _risk([claims(name="Rahul"), claims(name="Rahul Verma")], NONE_RECORD)
    assert "story_changed" not in risk.red_flags


def test_company_counts_as_context_for_a_name() -> None:
    """Fails if 'Ravi from HDFC' is flagged as a bare name with no context."""
    risk = _risk([claims(name="Ravi", org_name="HDFC")], NONE_RECORD)
    assert "name_without_context" not in risk.weak_signals


def test_story_changed_only_from_changed() -> None:
    """Fails if a script or spelling variant, or a possible mishearing waiting to be confirmed,
    raises `story_changed` (perception noise is never the caller's; owner)."""
    script = [claims(name="Rahul"), claims(name="राहुल")]
    mishearing = [claims(name="Rahul"), claims(name="Rohit")]
    assert "story_changed" not in _risk(script, NONE_RECORD).red_flags
    assert "story_changed" not in _risk(mishearing, NONE_RECORD).red_flags


def test_unconfirmed_name_is_weak_signal() -> None:
    """Fails if a name left unconfirmed (cap reached or unanswered) becomes a red flag or adds
    risk, instead of a weak signal (owner)."""
    consistent = Consistent(claims(name="Rahul").name, None, unconfirmed=True)
    risk = assess_risk([claims(name="Rahul", relationship="friend")], NONE_RECORD, consistent)
    assert (risk.score, risk.red_flags, risk.weak_signals) == (0.0, (), ("name_unconfirmed",))


def test_weak_signals_never_in_score() -> None:
    """Fails if a weak signal adds to the score, so a stranger who just says their name could
    be pushed over `high_risk_min` (review I11): two weak signals plus one 0.3 red flag
    score exactly 0.3."""
    bare_name = claims(name="Suresh")
    risk = assess_risk(
        [bare_name], CONTRADICTED_RECORD, Consistent(bare_name.name, None, unconfirmed=True)
    )
    assert risk.red_flags == ("contradicts_contact",)
    assert risk.weak_signals == ("name_without_context", "name_unconfirmed")
    assert risk.score == 0.3


def test_delivery_address_request_is_not_risk() -> None:
    """Fails if a delivery rider asking for the address (or the OTP) is flagged (M7): for a
    delivery those requests fit the purpose and set needs_owner instead (spec §7.5)."""
    risk = _risk(
        [
            claims(
                purpose=PurposeCategory.DELIVERY,
                requests=frozenset({RestrictedRequest.ADDRESS, RestrictedRequest.OTP_OR_CODE}),
            )
        ],
        NONE_RECORD,
    )
    assert risk.red_flags == ()


def test_linked_bank_org_is_not_flagged() -> None:
    """Fails if a claimed company the owner has linked ("HDFC Bank") is flagged for its
    name: an affiliation is not behaviour (owner, 2026-11-18)."""
    index = build_org_index([Org(OrgId("o-1"), "HDFC Bank", (), (), True)])
    history = [claims(org_name="HDFC Bank", purpose=PurposeCategory.BUSINESS_SERVICE, orgs=index)]
    consistency = check_consistency(history, NameConfirmations(), CONFIG)
    assert assess_risk(history, NONE_RECORD, consistency).red_flags == ()


def test_bank_otp_request_is_high_risk() -> None:
    """Fails if an OTP request from a "bank" isn't high risk (spec §7.5: risk is relative to
    purpose)."""
    history = [
        claims(
            org_name="HDFC Bank",
            purpose=PurposeCategory.BUSINESS_SERVICE,
            requests=frozenset({RestrictedRequest.OTP_OR_CODE}),
        )
    ]
    consistency = check_consistency(history, NameConfirmations(), CONFIG)
    assert assess_risk(history, NONE_RECORD, consistency).score >= CONFIG.high_risk_min


def test_otp_request_outside_delivery_is_flagged() -> None:
    """Fails if the delivery exemption for an OTP widens to every purpose (tr-3 review Minor
    1): a non-delivery caller asking for a code is still flagged."""
    risk = _risk(
        [
            claims(
                purpose=PurposeCategory.PERSONAL,
                requests=frozenset({RestrictedRequest.OTP_OR_CODE}),
            )
        ],
        NONE_RECORD,
    )
    assert "requests_restricted_info" in risk.red_flags
