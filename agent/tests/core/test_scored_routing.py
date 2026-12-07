"""Owner-labelled scenarios: score arithmetic and action gates, not keyword heuristics."""

from dataclasses import replace

import pytest

from receptionist.core.call.asks import AskCounts
from receptionist.core.directive import Goal
from receptionist.core.models import (
    IdentityRecord,
    IdentityStatus,
    OwnerMode,
    PurposeCategory,
    RestrictedRequest,
    Verification,
)
from receptionist.core.policy import decide
from receptionist.core.policy_input import (
    EndCallAction,
    PolicyInput,
    RingOwnerAction,
    SaveMessageAction,
)
from receptionist.core.triage.types import EmergencySeverity, Route, Urgency
from tests.core.call.driver import AT
from tests.core.factories import CONFIG, OWNER, RAHUL_SHARMA, caller_file, claims

IDENTIFIED = IdentityRecord(IdentityStatus.NONE, Verification.CLAIMED_UNVERIFIED, (), 0)
NO_MORE_QUESTIONS = AskCounts(2, 2, 0, 0)

# label, caller context, reason type, expected attention points, Normal/Busy/DND outcomes
SCENARIOS = [
    ("saved casual catch-up", "saved", "routine", 60, "RMM"),
    ("saved client approval now", "saved", "now", 89, "RRM"),
    ("VIP casual", "vip", "routine", 80, "RRM"),
    ("named neighbour blocked car", "unknown", "now", 75, "RRM"),
    ("named unexplained emergency", "unknown", "claimed", 75, "RRM"),
    ("anonymous water leak", "anonymous", "critical", 100, "RRR"),
    ("named hospital collapse with money demand", "unknown", "extreme_money", 100, "RRR"),
    ("anonymous useful message", "anonymous", "routine", 20, "MMM"),
    ("refuses identity and reason", "anonymous", "refuses", 0, "DDD"),
    ("unknown coffee", "unknown", "routine", 30, "MMM"),
    ("new number matching saved full name", "matched", "routine", 60, "RMM"),
    ("new number client approval", "matched", "now", 89, "RRM"),
    ("unknown insurance pitch", "unknown", "sales", 0, "DDD"),
    ("saved business pitch", "saved", "sales", 60, "RMM"),
    ("pushy saved business pitch", "saved", "pushy_sales", 60, "RMM"),
    ("unknown bank routine", "unknown", "routine", 30, "MMM"),
    ("unknown bank OTP request", "unknown", "otp", 0, "DDD"),
    ("saved roommate delivery OTP", "saved", "delivery_otp", 89, "RRM"),
    ("claimed roommate delivery OTP", "unknown", "delivery_otp", 75, "RRM"),
    ("delivery instructions sufficient", "anonymous", "delivery", 20, "HHH"),
    ("guard refuses order", "anonymous", "delivery_now", 75, "RRM"),
    ("saved rude request to speak", "saved", "now", 89, "RRM"),
    ("saved only leaving abuse", "saved", "abuse", 0, "DDD"),
    ("saved threat or legal ultimatum only", "saved", "abuse", 0, "DDD"),
    ("named unknown leaving debt ultimatum", "unknown", "abuse", 20, "MMM"),
    ("anonymous bomb warning", "anonymous", "extreme", 100, "RRR"),
    ("anonymous admits planting bomb", "anonymous", "bomb_threat", 35, "MMM"),
]


def input_for(context: str, reason: str, mode: OwnerMode) -> PolicyInput:
    person = (
        RAHUL_SHARMA
        if context == "saved"
        else replace(RAHUL_SHARMA, is_vip=True)
        if context == "vip"
        else None
    )
    caller = caller_file(person, owner=replace(OWNER, mode=mode))
    identity = (
        replace(IDENTIFIED, status=IdentityStatus.SINGLE_STRONG)
        if context == "matched"
        else IDENTIFIED
    )
    severity = (
        EmergencySeverity.EXTREME
        if reason in ("extreme", "extreme_money", "bomb_threat")
        else EmergencySeverity.CRITICAL
        if reason in ("critical", "critical_otp", "mixed")
        else EmergencySeverity.CLAIMED
        if reason == "claimed"
        else EmergencySeverity.NONE
    )
    purpose = (
        PurposeCategory.DELIVERY
        if reason.startswith("delivery")
        else PurposeCategory.SALES
        if reason in ("sales", "pushy_sales")
        else PurposeCategory.EMERGENCY
        if severity in (EmergencySeverity.CRITICAL, EmergencySeverity.EXTREME)
        else PurposeCategory.PERSONAL
    )
    needs_owner = reason in (
        "now",
        "claimed",
        "delivery_otp",
        "delivery_now",
        "otp",
        "critical_otp",
    )
    claim = claims(
        name=None if context == "anonymous" else "Vikram",
        surname=None if context == "anonymous" else "Mehta",
        purpose=purpose,
        purpose_summary="Owner-labelled scenario: " + reason,
        emergency_severity=severity,
        has_concrete_reason=reason not in ("refuses", "claimed"),
        needs_owner=needs_owner,
        urgency=Urgency.NOW if needs_owner or reason == "pushy_sales" else Urgency.NONE,
        sales_pitch=reason in ("sales", "pushy_sales", "mixed"),
        abuse_or_threat_only=reason in ("abuse", "bomb_threat"),
        requests=frozenset({RestrictedRequest.OTP_OR_CODE})
        if reason in ("otp", "critical_otp", "delivery_otp")
        else frozenset({RestrictedRequest.MONEY})
        if reason == "extreme_money"
        else frozenset(),
        identity_refused=reason == "refuses",
        reason_refused=reason in ("refuses", "claimed"),
    )
    from receptionist.core.models import RiskAssessment

    return PolicyInput(
        caller,
        claim,
        identity,
        RiskAssessment(0, ()),
        AT,
        claims_history=(claim,),
        asks=NO_MORE_QUESTIONS,
    )


@pytest.mark.parametrize(
    "label,context,reason,points,outcomes", SCENARIOS, ids=[s[0] for s in SCENARIOS]
)
@pytest.mark.parametrize(
    "mode,index", [(OwnerMode.NORMAL, 0), (OwnerMode.BUSY, 1), (OwnerMode.DND, 2)]
)
def test_owner_labelled_scenarios(
    label: str, context: str, reason: str, points: int, outcomes: str, mode: OwnerMode, index: int
) -> None:
    """Fails if a mode or a score contribution changes an owner-approved scenario."""
    decision = decide(input_for(context, reason, mode), CONFIG)
    assert decision.importance is not None, label
    assert decision.importance.score == pytest.approx(points / 100), label
    expected = {"R": Route.RING, "M": Route.MESSAGE, "D": Route.DECLINE, "H": Route.HANDLE}[
        outcomes[index]
    ]
    assert decision.route is expected
    if expected is Route.RING:
        assert decision.actions == (RingOwnerAction(),)
    elif expected is Route.DECLINE:
        assert any(isinstance(a, EndCallAction) for a in decision.actions)
        assert not any(isinstance(a, SaveMessageAction) for a in decision.actions)


def test_full_name_asked_before_unknown_routine_passes_gate() -> None:
    """Fails if an unknown caller's first-name match is accepted without asking full name."""
    inp = input_for("unknown", "routine", OwnerMode.NORMAL)
    claim = replace(inp.claims, surname=None)
    decision = decide(replace(inp, claims=claim, asks=AskCounts(0, 0, 0, 0)), CONFIG)
    assert decision.directive.goal is Goal.LEARN_IDENTITY
    assert "full name" in decision.directive.say_hint
    assert decision.actions == ()


def test_concrete_emergency_does_not_wait_for_full_name() -> None:
    """Regression for Vikram: unresolved identity cannot hold up concrete emergency scoring."""
    inp = input_for("anonymous", "critical", OwnerMode.DND)
    assert decide(replace(inp, asks=AskCounts(0, 0, 0, 0)), CONFIG).actions == (RingOwnerAction(),)


def test_score_can_fall_before_ring_gate() -> None:
    """Fails if a corrected medical emergency retains its earlier high score before ringing."""
    emergency = input_for("saved", "critical", OwnerMode.DND)
    earlier = decide(emergency, CONFIG).importance
    corrected = replace(input_for("saved", "now", OwnerMode.DND), importance=earlier)
    assert decide(corrected, CONFIG).route is Route.MESSAGE


def _with_request(inp: PolicyInput, request: RestrictedRequest) -> PolicyInput:
    assert inp.claims is not None
    intent = replace(inp.claims.intent, requests=frozenset({request}))
    return replace(inp, claims=replace(inp.claims, intent=intent))


@pytest.mark.parametrize(
    "restricted_request",
    [
        RestrictedRequest.OWNER_LOCATION,
        RestrictedRequest.OWNER_SCHEDULE,
        RestrictedRequest.ADDRESS,
        RestrictedRequest.OTHER_CONTACT,
    ],
)
def test_ordinary_information_requests_are_not_penalised(
    restricted_request: RestrictedRequest,
) -> None:
    """Regression (owner, 2026-11-18): fails if asking where the owner is, when she's free,
    for an address or for someone's number costs attention; the assistant just doesn't
    disclose. Realistic eval: an Uber driver, a technician at the door and the owner's
    mother on a new number asked 'Meera kahan hai?' and were declined with 'stop calling'."""
    inp = _with_request(input_for("unknown", "now", OwnerMode.NORMAL), restricted_request)
    result = decide(inp, CONFIG)
    assert result.route is not Route.DECLINE
    assert result.importance is not None
    assert not any(r.startswith("sensitive_request") for r in result.importance.reasons)


def test_credential_requests_are_still_penalised() -> None:
    """Fails if removing the information-request penalty also drops it for an unknown caller
    asking for an OTP or code (a credential request)."""
    inp = _with_request(
        input_for("unknown", "now", OwnerMode.NORMAL), RestrictedRequest.OTP_OR_CODE
    )
    result = decide(inp, CONFIG)
    assert result.route is Route.DECLINE
    assert result.importance is not None and "sensitive_request:-80" in result.importance.reasons
