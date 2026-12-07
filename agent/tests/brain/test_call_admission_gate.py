"""AdmissionGate: a hung or failed capacity store refuses the start (503) within the
`admission_ms` budget, before any call or vendor work (Plan 3d Task 2)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest
from structlog.testing import capture_logs

from receptionist.adapters.fakes.call_admission import InMemoryCallAdmission
from receptionist.brain.call_admission import AdmissionGate
from receptionist.brain.ports.call_admission import (
    AdmissionUnavailable,
    CallCapacityExceeded,
    CallPermit,
    PermitUnavailable,
    SlotView,
)
from receptionist.brain.ports.storage import TransientStorageError
from receptionist.core.call_admission import AdmissionConfig, CallTransport, PermitId
from receptionist.core.config import TimeoutConfig

CONFIG = AdmissionConfig(2, 60, 30)
FAST = replace(TimeoutConfig(), admission_ms=50)


class _BrokenAdmission:
    """Every operation hangs forever or raises a transient storage error."""

    def __init__(self, mode: str) -> None:
        self._mode = mode

    async def _fail(self) -> None:
        if self._mode == "hang":
            await asyncio.Event().wait()
        raise TransientStorageError("call_slots.reserve failed: ConnectionResetError")

    async def reserve(self, transport: CallTransport) -> CallPermit:
        await self._fail()
        raise AssertionError("unreachable")

    async def claim(self, permit_id: PermitId, owner_id: str) -> CallPermit:
        await self._fail()
        raise AssertionError("unreachable")

    async def release(self, permit_id: PermitId, owner_id: str) -> bool:
        await self._fail()
        return False

    async def cancel_pending(self, permit_id: PermitId) -> bool:
        await self._fail()
        return False

    async def slots(self) -> tuple[SlotView, ...]:
        await self._fail()
        return ()

    async def reconcile_stranded(self) -> tuple[int, ...]:
        await self._fail()
        return ()


@pytest.mark.parametrize("mode", ["hang", "fail"])
@pytest.mark.parametrize(
    "operation", ["reserve", "claim", "release", "cancel_pending", "slots", "reconcile_stranded"]
)
async def test_unavailable_store_is_admission_unavailable_within_budget(
    mode: str, operation: str
) -> None:
    """Fails if a hung capacity store holds a start request open past `admission_ms` (the
    browser waits, then the call starts late), or a storage failure escapes untyped instead
    of the named 503 cause."""
    gate = AdmissionGate(_BrokenAdmission(mode), FAST)
    calls = {
        "reserve": lambda: gate.reserve(CallTransport.TEXT_WEB),
        "claim": lambda: gate.claim(PermitId("p"), "job"),
        "release": lambda: gate.release(PermitId("p"), "job"),
        "cancel_pending": lambda: gate.cancel_pending(PermitId("p")),
        "slots": gate.slots,
        "reconcile_stranded": gate.reconcile_stranded,
    }
    started = time.monotonic()
    with capture_logs() as logs, pytest.raises(AdmissionUnavailable, match=operation):
        async with asyncio.timeout(2):  # an unbounded gate fails here instead of hanging
            await calls[operation]()
    assert time.monotonic() - started < 1.0
    assert [(log["event"], log["operation"]) for log in logs] == [
        ("admission_unavailable", operation)
    ]
    assert logs[0]["error_type"] == ("TimeoutError" if mode == "hang" else "TransientStorageError")


async def test_capacity_and_permit_refusals_pass_through_unchanged() -> None:
    """Fails if a full house (429 with Retry-After) or a replayed ticket is misreported as an
    outage (503), or a healthy store's answers are altered."""
    gate = AdmissionGate(InMemoryCallAdmission(CONFIG), FAST)
    first = await gate.reserve(CallTransport.TEXT_WEB)
    await gate.reserve(CallTransport.VOICE_ROOM)
    with pytest.raises(CallCapacityExceeded):
        await gate.reserve(CallTransport.TEXT_WEB)
    claimed = await gate.claim(first.permit_id, "session-1")
    assert claimed.owner_id == "session-1"
    with pytest.raises(PermitUnavailable, match="already claimed"):
        await gate.claim(first.permit_id, "session-1")
    assert await gate.release(first.permit_id, "session-1") is True


def test_admission_budget_default_and_validation() -> None:
    """Fails if the admission budget isn't the planned 1,000 ms, or a non-positive budget
    (every start refused, or none bounded) is accepted."""
    assert TimeoutConfig().admission_ms == 1000
    with pytest.raises(ValueError, match="admission_ms"):
        TimeoutConfig(admission_ms=0)


def test_gate_is_a_complete_call_admission() -> None:
    """Fails if the gate leaves an admission operation unbounded (Task 2 review M1): every
    `CallAdmission` method must exist on the gate."""
    from receptionist.brain.ports.call_admission import CallAdmission

    protocol_methods = {n for n in vars(CallAdmission) if not n.startswith("_")}
    assert protocol_methods <= set(dir(AdmissionGate))
