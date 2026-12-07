"""Concurrent-call capacity (Plan 3d): a fixed set of slots, each `free → reserved → active
→ free`. A reservation (a typed start, or a voice ticket not yet claimed by a job) lapses at
its deadline; an active call never lapses by time, only by release or by the operator's
reconciliation after its runtime is proven stopped. Pure: stores apply these transitions."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import NewType

from receptionist.core.lifecycles import IllegalLifecycleTransition

PermitId = NewType("PermitId", str)


class CallTransport(StrEnum):
    TEXT_WEB = "text_web"
    VOICE_ROOM = "voice_room"


class SlotPhase(StrEnum):
    FREE = "free"
    RESERVED = "reserved"
    ACTIVE = "active"


class SlotAction(StrEnum):
    RESERVE = "reserve"  # a start request takes a free slot
    CLAIM = "claim"  # the call's runtime (registry or voice job) takes the reservation
    CANCEL = "cancel"  # the browser or a failed setup gives up a reservation
    EXPIRE = "expire"  # the reservation's deadline passed unclaimed
    RELEASE = "release"  # the claimed call finished and its resources closed
    RECONCILE = "reconcile"  # operator only, after every old runtime is proven stopped


_SLOT_TABLE: dict[tuple[SlotPhase, SlotAction], SlotPhase] = {
    (SlotPhase.FREE, SlotAction.RESERVE): SlotPhase.RESERVED,
    (SlotPhase.RESERVED, SlotAction.CLAIM): SlotPhase.ACTIVE,
    (SlotPhase.RESERVED, SlotAction.CANCEL): SlotPhase.FREE,
    (SlotPhase.RESERVED, SlotAction.EXPIRE): SlotPhase.FREE,
    (SlotPhase.RESERVED, SlotAction.RECONCILE): SlotPhase.FREE,
    (SlotPhase.ACTIVE, SlotAction.RELEASE): SlotPhase.FREE,
    (SlotPhase.ACTIVE, SlotAction.RECONCILE): SlotPhase.FREE,
}


def slot_transition(phase: SlotPhase, action: SlotAction) -> SlotPhase:
    target = _SLOT_TABLE.get((phase, action))
    if target is None:
        raise IllegalLifecycleTransition(f"capacity slot cannot {action} from {phase}")
    return target


def effective_phase(
    phase: SlotPhase, pending_expires_at: datetime | None, now: datetime
) -> SlotPhase:
    """The slot's phase at `now`: a reservation at or past its deadline is free (EXPIRE);
    an active call stays active whatever the time."""
    if phase is not SlotPhase.RESERVED:
        return phase
    if pending_expires_at is None:
        raise ValueError("capacity slot: a reservation has no pending_expires_at")
    if pending_expires_at <= now:
        return slot_transition(phase, SlotAction.EXPIRE)
    return phase


def retry_after_seconds(
    pending_expiries: Sequence[datetime], now: datetime, default_seconds: int
) -> int:
    """Whole seconds a refused caller should wait: until the soonest pending reservation
    lapses, never more than `default_seconds` (used when every slot is an active call)."""
    waits = [(expiry - now).total_seconds() for expiry in pending_expiries]
    soonest = min(waits, default=float(default_seconds))
    return max(1, min(default_seconds, math.ceil(soonest)))


@dataclass(frozen=True)
class AdmissionConfig:
    max_concurrent_calls: int
    pending_ttl_seconds: float  # a voice ticket's acceptance deadline
    capacity_retry_after_seconds: int  # Retry-After when only active calls hold the slots

    def __post_init__(self) -> None:
        if self.max_concurrent_calls < 1:
            raise ValueError(
                f"max_concurrent_calls: expected at least 1, got {self.max_concurrent_calls}"
            )
        if not (math.isfinite(self.pending_ttl_seconds) and self.pending_ttl_seconds > 0):
            raise ValueError(
                f"pending_ttl_seconds: expected a finite positive duration,"
                f" got {self.pending_ttl_seconds!r}"
            )
        if self.capacity_retry_after_seconds < 1:
            raise ValueError(
                "capacity_retry_after_seconds: expected at least 1,"
                f" got {self.capacity_retry_after_seconds}"
            )
