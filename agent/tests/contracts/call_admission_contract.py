"""CallAdmission scenarios shared by the in-memory fake and the Postgres store (Plan 3d
Task 2). Each contract takes a factory building a fresh store for an `AdmissionConfig`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from receptionist.brain.ports.call_admission import (
    CallAdmission,
    CallCapacityExceeded,
    PermitUnavailable,
    SlotView,
)
from receptionist.core.call_admission import AdmissionConfig, CallTransport, PermitId, SlotPhase

MakeAdmission = Callable[[AdmissionConfig], Awaitable[CallAdmission]]
TEXT, VOICE = CallTransport.TEXT_WEB, CallTransport.VOICE_ROOM
LONG = AdmissionConfig(
    max_concurrent_calls=2, pending_ttl_seconds=60, capacity_retry_after_seconds=30
)
SHORT_TTL_SECONDS = 0.3
SHORT = AdmissionConfig(2, SHORT_TTL_SECONDS, 30)


async def _lapse() -> None:
    await asyncio.sleep(SHORT_TTL_SECONDS + 0.2)


async def contract_cap_holds_across_transports(make: MakeAdmission) -> None:
    """Fails if a third call is admitted while a typed call and a pending voice ticket hold
    both slots, or the refusal has no positive Retry-After bounded by the ticket's TTL."""
    admission = await make(LONG)
    typed = await admission.reserve(TEXT)
    await admission.claim(typed.permit_id, "typed-session-1")
    ticket = await admission.reserve(VOICE)
    assert {typed.slot_number, ticket.slot_number} == {1, 2}
    with pytest.raises(CallCapacityExceeded) as raised:
        await admission.reserve(TEXT)
    assert 1 <= raised.value.retry_after_seconds <= 30


async def contract_permits_are_fresh_per_use(make: MakeAdmission) -> None:
    """Fails if permit ids repeat, so a cancelled ticket's id could act on the slot's next
    occupant."""
    admission = await make(LONG)
    first = await admission.reserve(VOICE)
    assert await admission.cancel_pending(first.permit_id) is True
    second = await admission.reserve(VOICE)
    assert second.slot_number == first.slot_number
    assert second.permit_id != first.permit_id
    assert len(first.permit_id) >= 32


async def contract_claim_is_exactly_once(make: MakeAdmission) -> None:
    """Fails if a replayed ticket (same permit claimed again, by the same or another job)
    starts a second paid call, or an unknown permit is accepted."""
    admission = await make(LONG)
    permit = await admission.reserve(VOICE)
    claimed = await admission.claim(permit.permit_id, "job-1")
    assert (claimed.owner_id, claimed.permit_id) == ("job-1", permit.permit_id)
    assert claimed.claimed_at is not None
    for owner in ("job-1", "job-2"):
        with pytest.raises(PermitUnavailable, match="already claimed"):
            await admission.claim(permit.permit_id, owner)
    with pytest.raises(PermitUnavailable, match="unknown"):
        await admission.claim(PermitId("not-a-permit"), "job-3")


async def contract_lapsed_reservation_frees_and_cannot_be_claimed(make: MakeAdmission) -> None:
    """Fails if a voice ticket that no job claimed in time still blocks capacity, or a job
    arriving after the deadline can still start the call."""
    admission = await make(SHORT)
    first = await admission.reserve(VOICE)
    await admission.reserve(VOICE)
    await _lapse()
    with pytest.raises(PermitUnavailable, match=r"lapsed|unknown"):
        await admission.claim(first.permit_id, "late-job")
    again = await admission.reserve(TEXT)
    assert again.permit_id != first.permit_id


async def contract_browser_cannot_cancel_an_active_call(make: MakeAdmission) -> None:
    """Fails if the pending-cancellation route can free a claimed, running call's slot."""
    admission = await make(LONG)
    permit = await admission.reserve(VOICE)
    await admission.claim(permit.permit_id, "job-1")
    assert await admission.cancel_pending(permit.permit_id) is False
    assert [s.phase for s in await admission.slots()] == [SlotPhase.ACTIVE, SlotPhase.FREE]
    pending = await admission.reserve(VOICE)
    assert await admission.cancel_pending(pending.permit_id) is True
    assert await admission.cancel_pending(pending.permit_id) is False  # already gone


async def contract_release_is_fenced_and_idempotent(make: MakeAdmission) -> None:
    """Fails if an old holder's release frees a newer occupant of the same slot, the wrong
    owner can free a call, an unclaimed reservation is 'released', or a repeat errors."""
    admission = await make(LONG)
    old = await admission.reserve(TEXT)
    await admission.claim(old.permit_id, "session-old")
    assert await admission.release(old.permit_id, "someone-else") is False
    assert await admission.release(old.permit_id, "session-old") is True
    assert await admission.release(old.permit_id, "session-old") is False
    newer = await admission.reserve(TEXT)
    assert newer.slot_number == old.slot_number
    assert await admission.release(newer.permit_id, "session-new") is False  # not claimed
    await admission.claim(newer.permit_id, "session-new")
    assert await admission.release(old.permit_id, "session-old") is False
    views = await admission.slots()
    assert views[0] == SlotView(newer.slot_number, SlotPhase.ACTIVE, TEXT, "session-new")


async def contract_active_call_never_lapses(make: MakeAdmission) -> None:
    """Fails if an active call's slot is recycled by time (say during a database outage),
    letting a third call overlap two live ones."""
    admission = await make(SHORT)
    first = await admission.reserve(VOICE)
    await admission.claim(first.permit_id, "job-1")
    second = await admission.reserve(TEXT)
    await admission.claim(second.permit_id, "session-1")
    await _lapse()
    with pytest.raises(CallCapacityExceeded) as raised:
        await admission.reserve(TEXT)
    assert raised.value.retry_after_seconds == 30  # no reservation will lapse sooner


async def contract_reconcile_frees_every_held_slot(make: MakeAdmission) -> None:
    """Fails if the operator's reconciliation leaves a stranded slot held, or reports slots
    it didn't free."""
    admission = await make(LONG)
    active = await admission.reserve(VOICE)
    await admission.claim(active.permit_id, "crashed-job")
    await admission.reserve(TEXT)
    assert await admission.reconcile_stranded() == (1, 2)
    assert [s.phase for s in await admission.slots()] == [SlotPhase.FREE, SlotPhase.FREE]
    assert await admission.reconcile_stranded() == ()
    assert await admission.release(active.permit_id, "crashed-job") is False


async def contract_slots_respect_the_configured_cap(make: MakeAdmission) -> None:
    """Fails if a cap of one still admits two calls, or the view lists the wrong slots."""
    admission = await make(AdmissionConfig(1, 60, 30))
    await admission.reserve(TEXT)
    with pytest.raises(CallCapacityExceeded):
        await admission.reserve(VOICE)
    assert [(s.slot_number, s.phase) for s in await admission.slots()] == [(1, SlotPhase.RESERVED)]


CONTRACTS = [
    contract_cap_holds_across_transports,
    contract_permits_are_fresh_per_use,
    contract_claim_is_exactly_once,
    contract_lapsed_reservation_frees_and_cannot_be_claimed,
    contract_browser_cannot_cancel_an_active_call,
    contract_release_is_fenced_and_idempotent,
    contract_active_call_never_lapses,
    contract_reconcile_frees_every_held_slot,
    contract_slots_respect_the_configured_cap,
]
