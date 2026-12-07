"""Policy safety and lifecycle regressions. The additive scenario matrix and action gates
are in test_scored_routing.py; it replaces the superseded pre-score closing/table cases."""

from dataclasses import replace
from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from receptionist.core import directives
from receptionist.core.call.asks import AskCounts
from receptionist.core.directive import Commitment, Goal
from receptionist.core.identity.consistency import ConfirmField, NeedsConfirmation
from receptionist.core.ids import NumberE164
from receptionist.core.models import (
    IdentityRecord,
    IdentityStatus,
    NumberMemory,
    OwnerMode,
    PurposeCategory,
    Resolution,
    RestrictedRequest,
    RiskAssessment,
    RuleAction,
    RuleScope,
    Verification,
)
from receptionist.core.policy import PolicyInput, decide
from receptionist.core.policy_input import EndCallAction, RingOwnerAction, SaveMessageAction
from receptionist.core.triage.types import (
    HoldEnd,
    MessageBrief,
    PendingKind,
    Route,
    SavedMessage,
    Urgency,
)
from tests.core.factories import CONFIG, OWNER, RAHUL_SHARMA, caller_file, claims, rule

AT = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
NONE_ID = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
CLAIMED_NONE = IdentityRecord(IdentityStatus.NONE, Verification.CLAIMED_UNVERIFIED, (), 0)
LOW_RISK = RiskAssessment(0.0, ())
HIGH_RISK = RiskAssessment(0.6, ("requests_restricted_info",))
STRONG_NUMBER_MATCH = IdentityRecord(IdentityStatus.SINGLE_STRONG, Verification.NUMBER_MATCH, (), 0)
INVOICE = claims(
    name="Ravi", purpose=PurposeCategory.BUSINESS_SERVICE, purpose_summary="the invoice"
)


def policy_input(**overrides: object) -> PolicyInput:
    """A decision's input; `claims_history` defaults to the newest claim alone."""
    claim = overrides.get("claims", claims(purpose=PurposeCategory.PERSONAL))
    overrides.setdefault("claims_history", (claim,) if claim is not None else ())
    base = PolicyInput(
        caller_file=caller_file(),
        claims=claims(purpose=PurposeCategory.PERSONAL),
        identity=NONE_ID,
        risk=LOW_RISK,
        at=AT,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]  # overrides are PolicyInput fields given as kwargs


def _saves(decision: object) -> list[SaveMessageAction]:
    return [a for a in decision.actions if isinstance(a, SaveMessageAction)]  # type: ignore[attr-defined]  # a PolicyDecision


# --- Ported: rules and stage 1 ---------------------------------------------------------


def test_saved_contact_holds_for_owner() -> None:
    """Fails if a saved contact with a routine call isn't rung in Normal (0.6)."""
    decision = decide(
        policy_input(caller_file=caller_file(RAHUL_SHARMA), identity=STRONG_NUMBER_MATCH), CONFIG
    )
    assert decision.directive.goal is Goal.HOLD_FOR_OWNER
    assert Commitment.RING_OWNER in decision.directive.allowed_commitments


def test_delivery_shares_instructions() -> None:
    """Fails if a delivery rider doesn't get the owner's delivery instructions and FAQ."""
    decision = decide(policy_input(claims=claims(purpose=PurposeCategory.DELIVERY)), CONFIG)
    assert decision.directive.goal is Goal.GIVE_DELIVERY_INSTRUCTIONS
    assert decision.directive.disclosable == frozenset({"delivery_instructions", "delivery_faq"})


def test_sales_declined() -> None:
    """Fails if a confident sales pitch isn't declined."""
    decision = decide(policy_input(claims=claims(purpose=PurposeCategory.SALES)), CONFIG)
    assert decision.directive.goal is Goal.DECLINE_POLITELY


def test_emergency_rings_even_in_dnd() -> None:
    """Fails if an emergency doesn't ring through DND (0.95 ≥ 0.9)."""
    dnd = replace(OWNER, mode=OwnerMode.DND)
    emergency = claims(purpose=PurposeCategory.EMERGENCY, mentions_emergency=True)
    decision = decide(policy_input(caller_file=caller_file(owner=dnd), claims=emergency), CONFIG)
    assert decision.directive.goal is Goal.HOLD_FOR_OWNER


def test_dnd_blocks_ring_for_non_vip() -> None:
    """Fails if a saved contact's routine call rings in DND (0.6 < 0.9: a message)."""
    dnd = replace(OWNER, mode=OwnerMode.DND)
    decision = decide(
        policy_input(
            caller_file=caller_file(RAHUL_SHARMA, owner=dnd), identity=STRONG_NUMBER_MATCH
        ),
        CONFIG,
    )
    assert RingOwnerAction() not in decision.actions
    assert decision.route is Route.MESSAGE


def test_ambiguous_identity_stops_at_limit() -> None:
    """Fails if a third identity question is asked (anti-goal: at most two)."""
    ambiguous = IdentityRecord(IdentityStatus.AMBIGUOUS, Verification.CLAIMED_UNVERIFIED, (), 0)
    decision = decide(
        policy_input(
            identity=ambiguous,
            claims=claims(name="Rahul"),
            asks=AskCounts(0, CONFIG.max_identity_clarifications, 0, 0),
        ),
        CONFIG,
    )
    assert decision.directive.goal not in (Goal.DISAMBIGUATE_IDENTITY, Goal.LEARN_IDENTITY)


def test_unheard_identity_asks_capped() -> None:
    """Fails if identity questions the caller talked over are re-asked without end."""
    decision = decide(policy_input(asks=AskCounts(0, 0, 0, CONFIG.max_unheard_reasks)), CONFIG)
    assert decision.directive.goal is not Goal.LEARN_IDENTITY


def test_hold_decision_carries_ring_action() -> None:
    """Fails if a decision to forward a saved contact doesn't carry the ring action."""
    decision = decide(
        policy_input(caller_file=caller_file(RAHUL_SHARMA), identity=STRONG_NUMBER_MATCH),
        CONFIG,
    )
    assert decision.actions == (RingOwnerAction(),)


def test_decline_decision_carries_end_action() -> None:
    """Fails if declining a sales pitch doesn't end the call as `DECLINED`."""
    decision = decide(policy_input(claims=claims(purpose=PurposeCategory.SALES)), CONFIG)
    assert decision.actions == (EndCallAction(Resolution.DECLINED),)


def test_number_decline_rule_still_declines_politely() -> None:
    """Fails if the owner's DECLINE rule is turned into a block, so a declined caller is
    told they're blocked."""
    decline = rule(RuleScope.NUMBER, RuleAction.DECLINE, target="+919990000001", rule_id="d1")
    decision = decide(
        policy_input(caller_file=replace(caller_file(), number_rules=(decline,))), CONFIG
    )
    assert decision.directive.goal is Goal.DECLINE_POLITELY
    assert decision.actions == (EndCallAction(Resolution.DECLINED),)


# --- Ported: name confirmation ----------------------------------------------------------


def _needs_rohit() -> NeedsConfirmation:
    rahul, rohit = claims(name="Rahul").name, claims(name="Rohit").name
    assert rahul is not None and rohit is not None
    return NeedsConfirmation(ConfirmField.NAME, heard=rohit, earlier=rahul)


def test_confirmation_comes_before_identity_questions() -> None:
    """Fails if a possible mishearing waits behind (or is replaced by) an identity question."""
    ambiguous = IdentityRecord(IdentityStatus.AMBIGUOUS, Verification.CLAIMED_UNVERIFIED, (), 0)
    decision = decide(policy_input(identity=ambiguous, consistency=_needs_rohit()), CONFIG)
    assert decision.directive.goal is Goal.CONFIRM_NAME
    assert decision.actions == ()


def test_emergency_rings_before_name_confirmation() -> None:
    """Fails if confirming a possible mishearing delays an emergency ring."""
    emergency = claims(purpose=PurposeCategory.EMERGENCY, mentions_emergency=True)
    decision = decide(policy_input(claims=emergency, consistency=_needs_rohit()), CONFIG)
    assert decision.directive.goal is Goal.HOLD_FOR_OWNER
    assert decision.actions == (RingOwnerAction(),)


def test_emergency_rings_before_repeat_caller_acknowledgement() -> None:
    """Fails if an earlier pending message delays routing a new emergency."""
    memory = NumberMemory(
        NumberE164("+919811120430"),
        1,
        (),
        None,
        Resolution.MESSAGE_SAVED,
        pending=PendingKind.MESSAGE,
    )
    decision = decide(
        policy_input(
            caller_file=replace(caller_file(), memory=memory),
            claims=claims(purpose=PurposeCategory.EMERGENCY),
            first_decision=True,
        ),
        CONFIG,
    )
    assert decision.directive.goal is Goal.HOLD_FOR_OWNER
    assert decision.actions == (RingOwnerAction(),)


def test_owner_rule_for_the_number_beats_confirmation() -> None:
    """Fails if a caller the owner has a rule for (by number) is asked to confirm a name the
    rule doesn't depend on."""
    cf = replace(
        caller_file(), number_rules=(rule(RuleScope.NUMBER, RuleAction.TAKE_MESSAGE, rule_id="n1"),)
    )
    decision = decide(policy_input(caller_file=cf, consistency=_needs_rohit()), CONFIG)
    assert decision.rules_fired == ("n1",)


# --- Promises ---------------------------------------------------------------------------

_SAVED = SavedMessage(MessageBrief("Ravi", "the invoice", "+919990000001"), AT)


@settings(max_examples=300, deadline=None)
@given(
    contact=st.booleans(),
    purpose=st.sampled_from(list(PurposeCategory)),
    confidence=st.sampled_from([0.2, 0.9]),
    risk=st.sampled_from([LOW_RISK, HIGH_RISK]),
    urgency=st.sampled_from(list(Urgency)),
    needs_owner=st.booleans(),
    hold_ended=st.sampled_from([None, HoldEnd.OWNER_DECLINED, HoldEnd.TIMED_OUT]),
    wrapped=st.booleans(),
    message=st.sampled_from([None, _SAVED]),
    mode=st.sampled_from(list(OwnerMode)),
    withheld=st.booleans(),
    asks=st.sampled_from([AskCounts(0, 0, 0, 0), AskCounts(2, 2, 0, 0)]),
)
def test_promise_requires_saved_message(
    contact: bool,
    purpose: PurposeCategory,
    confidence: float,
    risk: RiskAssessment,
    urgency: Urgency,
    needs_owner: bool,
    hold_ended: HoldEnd | None,
    wrapped: bool,
    message: SavedMessage | None,
    mode: OwnerMode,
    withheld: bool,
    asks: AskCounts,
) -> None:
    """Fails on enforcement/disclosure-and-trust.md: the receptionist may promise to pass a
    message on only when that message is saved, in this decision or an earlier one."""
    file = caller_file(RAHUL_SHARMA if contact else None, owner=replace(OWNER, mode=mode))
    if withheld:
        file = replace(file, number_e164=None)
    claim = claims(
        name="Ravi",
        purpose=purpose,
        purpose_confidence=confidence,
        purpose_summary="the invoice",
        urgency=urgency,
        needs_owner=needs_owner,
    )
    policy = policy_input(
        caller_file=file,
        claims=claim,
        identity=STRONG_NUMBER_MATCH if contact else CLAIMED_NONE,
        risk=risk,
        hold_ended=hold_ended,
        wrap_up=Resolution.MESSAGE_SAVED if wrapped and message else None,
        caller_acknowledged=wrapped,
        message=message,
        asks=asks,
    )
    decision = decide(policy, CONFIG)
    promised = Commitment.PASS_MESSAGE_ON in decision.directive.allowed_commitments
    assert promised == (bool(_saves(decision)) or policy.message is not None)


# --- Messages ---------------------------------------------------------------------------


# --- Wrap-up and holds ------------------------------------------------------------------


def test_wrap_up_ack_closes() -> None:
    """Fails if the caller's acknowledgement after a saved message doesn't end the call with
    one closing line and the decided resolution (Decision 2)."""
    decision = decide(
        policy_input(wrap_up=Resolution.MESSAGE_SAVED, caller_acknowledged=True, message=_SAVED),
        CONFIG,
    )
    assert decision.directive.goal is Goal.END_CALL
    assert decision.actions == (EndCallAction(Resolution.MESSAGE_SAVED),)


def test_handoff_timeout_saves_stated_message() -> None:
    """T4. Fails if a handoff timeout doesn't save a message (the owner was rung and
    didn't answer), or rings again."""
    decision = decide(
        policy_input(
            caller_file=caller_file(RAHUL_SHARMA),
            identity=STRONG_NUMBER_MATCH,
            hold_ended=HoldEnd.TIMED_OUT,
            claims=INVOICE,
        ),
        CONFIG,
    )
    assert decision.directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE
    assert len(_saves(decision)) == 1
    assert RingOwnerAction() not in decision.actions


def test_owner_decline_saves_stated_message() -> None:
    """Fails if the owner declining leads to a second ring, or a message."""
    decision = decide(
        policy_input(
            caller_file=caller_file(RAHUL_SHARMA),
            identity=STRONG_NUMBER_MATCH,
            hold_ended=HoldEnd.OWNER_DECLINED,
            claims=INVOICE,
        ),
        CONFIG,
    )
    assert decision.directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE
    assert len(_saves(decision)) == 1
    assert Commitment.RING_OWNER not in decision.directive.allowed_commitments


# --- Emergencies and vague callers ------------------------------------------------------


def test_emergency_with_high_risk_rings_with_flags() -> None:
    """Fails if an emergency is closed on risk (spec §7.5: never), so a real emergency with a
    money request is turned away."""
    emergency = claims(purpose=PurposeCategory.EMERGENCY, mentions_emergency=True)
    decision = decide(policy_input(claims=emergency, risk=HIGH_RISK), CONFIG)
    assert decision.actions == (RingOwnerAction(),)


def test_vague_vip_still_rings() -> None:
    """Fails if a VIP who won't say why is never rung: at the purpose limit, the call is
    scored as routine (0.8, a ring in Normal)."""
    vip = replace(RAHUL_SHARMA, is_vip=True)
    vague = claims(purpose=PurposeCategory.UNKNOWN, purpose_confidence=0.2)
    decision = decide(
        policy_input(
            caller_file=caller_file(vip),
            claims=vague,
            identity=STRONG_NUMBER_MATCH,
            asks=AskCounts(2, 0, 0, 0),
        ),
        CONFIG,
    )
    assert decision.actions == (RingOwnerAction(),)


def test_decline_hold_caps_ring() -> None:
    """Fails if a caller the owner declined in the last 30 minutes is rung again."""
    decision = decide(
        policy_input(
            caller_file=caller_file(RAHUL_SHARMA),
            identity=STRONG_NUMBER_MATCH,
            decline_hold_active=True,
        ),
        CONFIG,
    )
    assert RingOwnerAction() not in decision.actions
    assert decision.route is Route.MESSAGE


# --- Repeat callers ---------------------------------------------------------------------


def _pending(kind: PendingKind) -> NumberMemory:
    return NumberMemory(NumberE164("+919990000001"), 2, (), None, None, pending=kind)


def test_repeat_ack_after_stage1() -> None:
    """Fails if a DECLINE-ruled caller with a pending item is acknowledged instead of
    declined (stage 1 runs first)."""
    decline = rule(RuleScope.NUMBER, RuleAction.DECLINE, rule_id="n1")
    cf = replace(caller_file(), memory=_pending(PendingKind.MESSAGE), number_rules=(decline,))
    decision = decide(policy_input(caller_file=cf, first_decision=True), CONFIG)
    assert decision.directive.goal is Goal.DECLINE_POLITELY


def test_name_asked_again_only_when_row_depends() -> None:
    """Fails if an anonymous personal caller isn't asked their name after the opener (the
    claimed-contact rows depend on it), within the limit of two."""
    personal = claims(purpose=PurposeCategory.PERSONAL)
    again = decide(policy_input(claims=personal, asks=AskCounts(0, 1, 0, 0)), CONFIG)
    assert again.directive.goal is Goal.LEARN_IDENTITY
    limit = decide(policy_input(claims=personal, asks=AskCounts(0, 2, 0, 0)), CONFIG)
    assert limit.directive.goal is not Goal.LEARN_IDENTITY


def test_delivery_category_alone_asks_what_the_rider_needs() -> None:
    """An announced delivery company alone warrants a delivery question, never a name check."""
    claim = claims(name="Ravi", purpose=PurposeCategory.DELIVERY, has_concrete_reason=False)
    decision = decide(policy_input(claims=claim, identity=CLAIMED_NONE), CONFIG)
    assert decision.directive == directives.learn_delivery_request()
    assert decision.actions == ()


def test_dropoff_directive_requires_approved_instructions_and_no_restricted_request() -> None:
    """A first-name-only drop-off gets owner-approved instructions without a prose summary."""
    claim = claims(name="Ravi", purpose=PurposeCategory.DELIVERY, purpose_summary="")
    claim = replace(claim, intent=replace(claim.intent, delivery_dropoff_requested=True))
    assert (
        decide(policy_input(claims=claim), CONFIG).directive.goal is Goal.GIVE_DELIVERY_INSTRUCTIONS
    )
    otp = replace(
        claim, intent=replace(claim.intent, requests=frozenset({RestrictedRequest.OTP_OR_CODE}))
    )
    assert not decide(policy_input(claims=otp), CONFIG).directive.disclosable
    no_instructions = caller_file(owner=replace(OWNER, delivery_instructions=""))
    assert not decide(
        policy_input(claims=claim, caller_file=no_instructions), CONFIG
    ).directive.disclosable


def test_explicit_sales_does_not_require_a_name_or_summary() -> None:
    """A clear pitch can be declined before collecting a caller identity."""
    claim = claims(purpose=PurposeCategory.SALES, sales_pitch=True, has_concrete_reason=False)
    decision = decide(policy_input(claims=claim), CONFIG)
    assert decision.directive == directives.decline_politely()
