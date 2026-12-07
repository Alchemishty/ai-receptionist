"""AdmissionGate: every capacity operation bounded by `TimeoutConfig.admission_ms` (Plan 3d).

A store that hangs or fails becomes `AdmissionUnavailable` (the API answers 503
`admission_unavailable`) before any call is constructed or vendor request made. Capacity and
permit refusals pass through unchanged. Used only on the pre-accept control plane and in
post-call cleanup, never on the actor's loop or the ring path."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import structlog

from receptionist.brain.ports.call_admission import (
    AdmissionUnavailable,
    CallAdmission,
    CallPermit,
    SlotView,
)
from receptionist.brain.ports.storage import StorageError
from receptionist.core.call_admission import CallTransport, PermitId
from receptionist.core.config import TimeoutConfig

_log = structlog.get_logger()


class AdmissionGate:
    def __init__(self, admission: CallAdmission, timeouts: TimeoutConfig) -> None:
        self._admission = admission
        self._budget_seconds = timeouts.admission_ms / 1000

    async def _bounded[T](self, operation: str, run: Callable[[], Awaitable[T]]) -> T:
        try:
            async with asyncio.timeout(self._budget_seconds):
                return await run()
        except (TimeoutError, StorageError) as error:
            _log.error(
                "admission_unavailable", operation=operation, error_type=type(error).__name__
            )
            raise AdmissionUnavailable(
                f"call admission {operation} unavailable ({type(error).__name__})"
            ) from error

    async def reserve(self, transport: CallTransport) -> CallPermit:
        return await self._bounded("reserve", lambda: self._admission.reserve(transport))

    async def claim(self, permit_id: PermitId, owner_id: str) -> CallPermit:
        return await self._bounded("claim", lambda: self._admission.claim(permit_id, owner_id))

    async def release(self, permit_id: PermitId, owner_id: str) -> bool:
        return await self._bounded("release", lambda: self._admission.release(permit_id, owner_id))

    async def cancel_pending(self, permit_id: PermitId) -> bool:
        return await self._bounded(
            "cancel_pending", lambda: self._admission.cancel_pending(permit_id)
        )

    async def slots(self) -> tuple[SlotView, ...]:
        return await self._bounded("slots", self._admission.slots)

    async def reconcile_stranded(self) -> tuple[int, ...]:
        return await self._bounded("reconcile_stranded", self._admission.reconcile_stranded)
