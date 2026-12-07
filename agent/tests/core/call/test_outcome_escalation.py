"""Reachable escalation regressions for outcomes with no prior evidence and live declines."""

from dataclasses import replace
from datetime import timedelta

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import RingOwner
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import NumberMemory, PurposeCategory
from receptionist.core.triage.types import (
    EmergencySeverity,
    ForwardGrant,
    Importance,
    Need,
    Relationship,
    Route,
    Urgency,
)
from tests.core.call.driver import AT, STRONG_NUMBER_MATCH, Call, of_type, only
from tests.core.factories import RAHUL_SHARMA, caller_file, claims


@pytest.mark.parametrize("emergency", [False, True])
def test_first_evidence_after_callback_timeout_can_escalate(emergency: bool) -> None:
    """A greeting-time Ring can time out before screening; first urgency/danger must rescore."""
    importance = Importance(0.8, Relationship.SAVED_CONTACT, Need.ROUTINE, ("grant_mode:normal",))
    memory = NumberMemory(
        NumberE164("+919990000001"),
        1,
        (),
        None,
        None,
        forward_grant=ForwardGrant(AT + timedelta(minutes=10), importance, CallId("previous")),
    )
    call = Call()
    initial = call.send(ev.CallerFileReady(replace(caller_file(), memory=memory)))
    assert len(of_type(initial, RingOwner)) == 1
    call.finish_current()
    call.fire(ev.TimerName.HANDOFF_TIMEOUT)
    call.finish_current()
    assert call.state.phase.outcome is Route.MESSAGE
    assert call.state.phase.outcome_claim is None
    call.turn("Someone collapsed" if emergency else "Ravi Rao here, I need an answer right now")
    call.finish_current()
    claim = claims(
        name="Ravi",
        surname="Rao",
        needs_owner=True,
        urgency=Urgency.NOW,
        purpose=PurposeCategory.EMERGENCY if emergency else PurposeCategory.PERSONAL,
        purpose_summary="Someone collapsed" if emergency else "Need an answer now",
        emergency_severity=EmergencySeverity.EXTREME if emergency else EmergencySeverity.NONE,
    )
    commands = call.screen(0, claim)
    assert len(of_type(commands, RingOwner)) == 1
    assert call.state.phase.outcome is Route.RING


@pytest.mark.parametrize(
    "emergency,decline_age_minutes,expected_ring",
    [(False, 0, False), (True, 0, True), (False, 31, True)],
)
def test_current_call_decline_hold_applies_until_expiry(
    emergency: bool,
    decline_age_minutes: int,
    expected_ring: bool,
) -> None:
    """Current-call declines block repeated urgency immediately, except danger or expiry."""
    call = Call()
    call.answer(caller_file(RAHUL_SHARMA))
    call.turn("I want to talk about dinner")
    call.finish_current()
    commands = call.screen(0, claims(purpose_summary="dinner plans"), STRONG_NUMBER_MATCH)
    ring = only(commands, RingOwner)
    call.send(ev.OwnerDeclined(ring.ring_id))
    call.finish_current()
    # A restored state may contain an older decline; its hold still has the configured expiry.
    call.state = replace(
        call.state,
        phase=replace(
            call.state.phase,
            owner_declined_at=AT - timedelta(minutes=decline_age_minutes),
        ),
    )
    call.turn("Someone collapsed" if emergency else "I need to talk now")
    call.finish_current()
    claim = claims(
        purpose=PurposeCategory.EMERGENCY if emergency else PurposeCategory.PERSONAL,
        purpose_summary="Someone collapsed" if emergency else "Need a dinner decision now",
        urgency=Urgency.NOW,
        needs_owner=True,
        emergency_severity=EmergencySeverity.EXTREME if emergency else EmergencySeverity.NONE,
    )
    commands = call.screen(1, claim, STRONG_NUMBER_MATCH)
    assert bool(of_type(commands, RingOwner)) is expected_ring
    assert call.state.phase.outcome is (Route.RING if expected_ring else Route.MESSAGE)
