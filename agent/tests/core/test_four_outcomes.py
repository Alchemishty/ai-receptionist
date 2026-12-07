"""Regressions for outcome-led calls: record updates never restart the conversation."""

from dataclasses import replace

from receptionist.core.directive import Goal
from receptionist.core.models import OwnerMode, PurposeCategory
from receptionist.core.policy import decide
from receptionist.core.policy_input import PolicyInput, RingOwnerAction, SaveMessageAction
from receptionist.core.triage.types import (
    EmergencySeverity,
    MessageBrief,
    Route,
    SavedMessage,
    Urgency,
)
from tests.core.factories import CONFIG, OWNER, caller_file, claims
from tests.core.test_policy import AT, policy_input


def _message_input() -> PolicyInput:
    claim = claims(
        name="Ravi Rao",
        purpose=PurposeCategory.PERSONAL,
        purpose_summary="Dinner at eight",
        urgency=Urgency.NONE,
    )
    return policy_input(
        caller_file=caller_file(owner=replace(OWNER, mode=OwnerMode.BUSY)),
        claims=claim,
        outcome=Route.MESSAGE,
        outcome_claim=claim,
        message=SavedMessage(MessageBrief("Ravi Rao", "Dinner at eight", "+919990000001"), AT),
    )


def test_summary_change_updates_message_without_confirming() -> None:
    """A screener paraphrase must not reopen routing or read back the record and number."""
    inp = _message_input()
    assert inp.claims is not None
    changed = replace(
        inp.claims, intent=replace(inp.claims.intent, purpose_summary="Dinner plans for 8pm")
    )
    decision = decide(replace(inp, claims=changed, claims_history=(changed,)), CONFIG)
    assert decision.route is Route.MESSAGE
    assert decision.directive.goal is Goal.MESSAGE_FOLLOWUP
    assert len([a for a in decision.actions if isinstance(a, SaveMessageAction)]) == 1
    assert not any(isinstance(a, RingOwnerAction) for a in decision.actions)


def test_immediate_request_only_rings_when_score_crosses_threshold() -> None:
    """Urgency earns the fixed table contribution, not an unconditional escalation."""
    inp = _message_input()
    assert inp.claims is not None
    urgent = replace(
        inp.claims, intent=replace(inp.claims.intent, urgency=Urgency.NOW, needs_owner=True)
    )
    decision = decide(replace(inp, claims=urgent, claims_history=(urgent,)), CONFIG)
    assert decision.route is Route.RING  # named unknown 30 + immediate 45 = Busy 75
    dnd = replace(inp.caller_file, owner=replace(OWNER, mode=OwnerMode.DND))
    decision = decide(
        replace(inp, caller_file=dnd, claims=urgent, claims_history=(urgent,)), CONFIG
    )
    assert decision.route is Route.MESSAGE
    assert decision.directive.goal is Goal.MESSAGE_BUSY


def test_message_answers_operational_question_without_switching_to_handle() -> None:
    """Approved information may answer a question without replacing the selected Message."""
    inp = _message_input()
    delivery = claims(
        name="Ravi Rao",
        purpose=PurposeCategory.DELIVERY,
        purpose_summary="Where to leave the parcel",
    )
    decision = decide(replace(inp, claims=delivery, claims_history=(delivery,)), CONFIG)
    assert decision.route is Route.MESSAGE
    assert decision.directive.goal is Goal.MESSAGE_FOLLOWUP
    assert "delivery_faq" in decision.directive.disclosable


def test_new_concrete_emergency_reopens_message() -> None:
    """A saved message cannot hide new concrete danger; severity stays available to evals."""
    inp = _message_input()
    emergency = claims(
        name="Ravi Rao",
        purpose=PurposeCategory.EMERGENCY,
        emergency_severity=EmergencySeverity.EXTREME,
        has_concrete_reason=True,
        purpose_summary="Someone collapsed",
    )
    decision = decide(replace(inp, claims=emergency, claims_history=(emergency,)), CONFIG)
    assert decision.route is Route.RING
    assert any(isinstance(a, RingOwnerAction) for a in decision.actions)


def test_handle_precedes_low_attention() -> None:
    """A resolvable approved request must not be declined just because attention is low."""
    delivery = claims(
        name="Ravi Rao",
        purpose=PurposeCategory.DELIVERY,
        abuse_or_threat_only=True,
        purpose_summary="Leave parcel at front desk",
    )
    decision = decide(policy_input(claims=delivery), CONFIG)
    assert decision.resolution_score >= CONFIG.handle_min
    assert decision.route is Route.HANDLE
