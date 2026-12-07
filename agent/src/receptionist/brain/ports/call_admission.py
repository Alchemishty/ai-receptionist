"""Shared call capacity across typed and voice calls (Plan 3d). The cap is durable and
atomic: the API process and each voice job process see the same slots.

Admission is a pre-accept control-plane step: it runs before a typed call is constructed or
a LiveKit assignment is accepted, never inside `CallActor.open`, the ring path or speech."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from receptionist.core.call_admission import CallTransport, PermitId, SlotPhase


@dataclass(frozen=True)
class CallPermit:
    """One reservation of one slot. `permit_id` is unguessable and fresh every time a slot
    is reused, so an old holder can never act on a newer occupant."""

    permit_id: PermitId
    slot_number: int
    transport: CallTransport
    reserved_at: datetime
    pending_expires_at: datetime
    owner_id: str | None = None  # set once claimed
    claimed_at: datetime | None = None


@dataclass(frozen=True)
class SlotView:
    """A slot as stored, for diagnostics, the reset check and reconciliation."""

    slot_number: int
    phase: SlotPhase  # effective at read time: a lapsed reservation reads as free
    transport: CallTransport | None
    owner_id: str | None


class CallCapacityExceeded(Exception):
    """Every slot is held. `retry_after_seconds` is a positive whole number."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"every call slot is in use; try again in {retry_after_seconds} seconds")
        self.retry_after_seconds = retry_after_seconds


class PermitUnavailable(Exception):
    """A claim can't be granted: the permit is unknown, already claimed (a replay), lapsed or
    cancelled. The message says which."""


class AdmissionUnavailable(Exception):
    """The capacity store didn't answer within its budget, or failed. Nothing was admitted."""


class CallAdmission(Protocol):
    async def reserve(self, transport: CallTransport) -> CallPermit:
        """Atomically take a free (or lapsed) slot with a fresh permit, its deadline the
        configured pending TTL. Raises `CallCapacityExceeded` when every slot is held."""
        ...

    async def claim(self, permit_id: PermitId, owner_id: str) -> CallPermit:
        """Turn the reservation into an active call owned by `owner_id`, exactly once and
        only before its deadline. Raises `PermitUnavailable` naming why otherwise; a second
        claim of the same permit (even by the same owner) is a replay and is refused."""
        ...

    async def release(self, permit_id: PermitId, owner_id: str) -> bool:
        """Free the slot of an active call, fenced by permit and owner: True if this call
        freed it, False if it was already free or held by someone else (idempotent)."""
        ...

    async def cancel_pending(self, permit_id: PermitId) -> bool:
        """Free an unclaimed reservation: True if cancelled, False if it was already gone or
        is now an active call (which a browser can never free this way)."""
        ...

    async def slots(self) -> tuple[SlotView, ...]:
        """Every slot, by number, with lapsed reservations shown as free."""
        ...

    async def reconcile_stranded(self) -> tuple[int, ...]:
        """Operator only, never over HTTP: free every held slot, returning their numbers.
        Call it only once every old API and voice runtime is stopped and their rooms are
        confirmed deleted; a slot is never recycled automatically."""
        ...
