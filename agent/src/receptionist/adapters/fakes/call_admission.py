"""In-memory CallAdmission: the same slot transitions as the Postgres store, on the wall
clock. No await happens between reading and writing a slot, so each operation is atomic."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from receptionist.brain.ports.call_admission import (
    CallCapacityExceeded,
    CallPermit,
    PermitUnavailable,
    SlotView,
)
from receptionist.core.call_admission import (
    AdmissionConfig,
    CallTransport,
    PermitId,
    SlotAction,
    SlotPhase,
    effective_phase,
    retry_after_seconds,
    slot_transition,
)


@dataclass(frozen=True)
class _Slot:
    phase: SlotPhase = SlotPhase.FREE
    permit: CallPermit | None = None


def new_permit_id() -> PermitId:
    return PermitId(secrets.token_urlsafe(24))


class InMemoryCallAdmission:
    def __init__(self, config: AdmissionConfig) -> None:
        self._config = config
        self._slots: dict[int, _Slot] = {
            number: _Slot() for number in range(1, config.max_concurrent_calls + 1)
        }

    def _now(self) -> datetime:
        return datetime.now(UTC)

    def _phase(self, slot: _Slot, now: datetime) -> SlotPhase:
        expires = slot.permit.pending_expires_at if slot.permit else None
        return effective_phase(slot.phase, expires, now)

    async def reserve(self, transport: CallTransport) -> CallPermit:
        now = self._now()
        for number, slot in self._slots.items():
            phase = self._phase(slot, now)
            if phase is SlotPhase.FREE:
                permit = CallPermit(
                    new_permit_id(),
                    number,
                    transport,
                    now,
                    now + timedelta(seconds=self._config.pending_ttl_seconds),
                )
                self._slots[number] = _Slot(slot_transition(phase, SlotAction.RESERVE), permit)
                return permit
        pending = [
            s.permit.pending_expires_at
            for s in self._slots.values()
            if s.permit is not None and self._phase(s, now) is SlotPhase.RESERVED
        ]
        raise CallCapacityExceeded(
            retry_after_seconds(pending, now, self._config.capacity_retry_after_seconds)
        )

    def _find(self, permit_id: PermitId) -> tuple[int, _Slot] | None:
        for number, slot in self._slots.items():
            if slot.permit is not None and slot.permit.permit_id == permit_id:
                return number, slot
        return None

    async def claim(self, permit_id: PermitId, owner_id: str) -> CallPermit:
        now = self._now()
        found = self._find(permit_id)
        if found is None:
            raise PermitUnavailable("call permit is unknown, cancelled or released")
        number, slot = found
        phase = self._phase(slot, now)
        if phase is SlotPhase.ACTIVE:
            raise PermitUnavailable("call permit was already claimed (a replayed ticket)")
        if phase is SlotPhase.FREE or slot.permit is None:
            raise PermitUnavailable("call permit lapsed before a call claimed it")
        claimed = replace(slot.permit, owner_id=owner_id, claimed_at=now)
        self._slots[number] = _Slot(slot_transition(phase, SlotAction.CLAIM), claimed)
        return claimed

    async def release(self, permit_id: PermitId, owner_id: str) -> bool:
        found = self._find(permit_id)
        if found is None:
            return False
        number, slot = found
        if slot.phase is not SlotPhase.ACTIVE or slot.permit is None:
            return False
        if slot.permit.owner_id != owner_id:
            return False
        self._slots[number] = _Slot(slot_transition(slot.phase, SlotAction.RELEASE))
        return True

    async def cancel_pending(self, permit_id: PermitId) -> bool:
        found = self._find(permit_id)
        if found is None:
            return False
        number, slot = found
        if self._phase(slot, self._now()) is not SlotPhase.RESERVED:
            return False  # active (never cancelled by a browser) or already lapsed
        self._slots[number] = _Slot(slot_transition(slot.phase, SlotAction.CANCEL))
        return True

    async def slots(self) -> tuple[SlotView, ...]:
        now = self._now()
        views = []
        for number, slot in self._slots.items():
            phase = self._phase(slot, now)
            permit = slot.permit if phase is not SlotPhase.FREE else None
            views.append(
                SlotView(
                    number,
                    phase,
                    permit.transport if permit else None,
                    permit.owner_id if permit else None,
                )
            )
        return tuple(views)

    async def reconcile_stranded(self) -> tuple[int, ...]:
        now = self._now()
        freed = []
        for number, slot in self._slots.items():
            phase = self._phase(slot, now)
            if phase is not SlotPhase.FREE:
                self._slots[number] = _Slot(slot_transition(phase, SlotAction.RECONCILE))
                freed.append(number)
            elif slot.phase is not SlotPhase.FREE:
                self._slots[number] = _Slot(slot_transition(slot.phase, SlotAction.EXPIRE))
        return tuple(freed)
