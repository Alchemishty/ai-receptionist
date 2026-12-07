"""The capacity slot lifecycle and admission arithmetic (Plan 3d Task 2), pure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from receptionist.core.call_admission import (
    AdmissionConfig,
    SlotAction,
    SlotPhase,
    effective_phase,
    retry_after_seconds,
    slot_transition,
)
from receptionist.core.lifecycles import IllegalLifecycleTransition

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)

LEGAL = {
    (SlotPhase.FREE, SlotAction.RESERVE): SlotPhase.RESERVED,
    (SlotPhase.RESERVED, SlotAction.CLAIM): SlotPhase.ACTIVE,
    (SlotPhase.RESERVED, SlotAction.CANCEL): SlotPhase.FREE,
    (SlotPhase.RESERVED, SlotAction.EXPIRE): SlotPhase.FREE,
    (SlotPhase.RESERVED, SlotAction.RECONCILE): SlotPhase.FREE,
    (SlotPhase.ACTIVE, SlotAction.RELEASE): SlotPhase.FREE,
    (SlotPhase.ACTIVE, SlotAction.RECONCILE): SlotPhase.FREE,
}


@pytest.mark.parametrize(("phase", "action"), list(LEGAL))
def test_legal_slot_transitions(phase: SlotPhase, action: SlotAction) -> None:
    """Fails if a permit can't move through reserve → claim → release, or a pending ticket
    can't be cancelled or expire back to free."""
    assert slot_transition(phase, action) is LEGAL[(phase, action)]


@pytest.mark.parametrize(
    ("phase", "action"),
    [(p, a) for p in SlotPhase for a in SlotAction if (p, a) not in LEGAL],
)
def test_every_other_slot_transition_is_illegal(phase: SlotPhase, action: SlotAction) -> None:
    """Fails if, for example, an active call can be cancelled by its browser, expire by a
    timer, be reserved over, or a free slot can be 'released' (a stale owner freeing a newer
    occupant)."""
    with pytest.raises(IllegalLifecycleTransition, match=f"{action}.*{phase}"):
        slot_transition(phase, action)


def test_expired_reservation_reads_as_free_but_active_never_expires() -> None:
    """Fails if a pending ticket past its deadline still blocks capacity, or if an active
    call is ever treated as reclaimable by time (a DB outage must not admit a third call)."""
    past = NOW - timedelta(seconds=1)
    future = NOW + timedelta(seconds=1)
    assert effective_phase(SlotPhase.RESERVED, past, NOW) is SlotPhase.FREE
    assert effective_phase(SlotPhase.RESERVED, NOW, NOW) is SlotPhase.FREE
    assert effective_phase(SlotPhase.RESERVED, future, NOW) is SlotPhase.RESERVED
    assert effective_phase(SlotPhase.ACTIVE, past, NOW) is SlotPhase.ACTIVE
    assert effective_phase(SlotPhase.ACTIVE, None, NOW) is SlotPhase.ACTIVE
    assert effective_phase(SlotPhase.FREE, None, NOW) is SlotPhase.FREE


def test_reserved_slot_without_deadline_is_refused() -> None:
    """Fails if corrupt slot data (a reservation with no deadline) is silently treated as
    free or as held forever."""
    with pytest.raises(ValueError, match="pending_expires_at"):
        effective_phase(SlotPhase.RESERVED, None, NOW)


def test_retry_after_is_the_soonest_pending_expiry_rounded_up() -> None:
    """Fails if Retry-After is zero, fractional, or ignores a ticket about to lapse."""
    expiries = [NOW + timedelta(seconds=41.2), NOW + timedelta(seconds=7.1)]
    assert retry_after_seconds(expiries, NOW, default_seconds=30) == 8
    assert retry_after_seconds([NOW + timedelta(milliseconds=10)], NOW, 30) == 1


def test_retry_after_defaults_when_every_slot_is_an_active_call() -> None:
    """Fails if a full house of active calls gives no positive Retry-After."""
    assert retry_after_seconds([], NOW, default_seconds=30) == 30
    assert retry_after_seconds([NOW + timedelta(seconds=90)], NOW, 30) == 30  # capped


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_concurrent_calls": 0}, "max_concurrent_calls"),
        ({"pending_ttl_seconds": 0}, "pending_ttl_seconds"),
        ({"pending_ttl_seconds": float("inf")}, "pending_ttl_seconds"),
        ({"capacity_retry_after_seconds": 0}, "capacity_retry_after_seconds"),
    ],
)
def test_admission_config_refuses_unusable_values(kwargs: dict[str, float], message: str) -> None:
    """Fails if a cap of zero (no call ever admitted), a pending deadline that never lapses,
    or a zero Retry-After is accepted."""
    values: dict[str, float] = {
        "max_concurrent_calls": 2,
        "pending_ttl_seconds": 60,
        "capacity_retry_after_seconds": 30,
    }
    values.update(kwargs)
    with pytest.raises(ValueError, match=message):
        AdmissionConfig(**values)
