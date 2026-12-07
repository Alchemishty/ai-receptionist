"""Typed browser calls (web design §5.4a): one `CallActor` per call, run in the API process.

A typed line submits the same caller events as the text console (`textmode/cli.py:
handle_line`). The receptionist's lines are stored as turns by the actor and reach the tab
through `ui_changed`, so `TextLineOutput` has nothing to play.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

import structlog

from receptionist.brain.call.actor import CallActor
from receptionist.brain.call_admission import AdmissionGate
from receptionist.brain.ports.call_admission import AdmissionUnavailable
from receptionist.core.call.events import (
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
)
from receptionist.core.call_admission import CallTransport, PermitId
from receptionist.core.ids import CallId
from receptionist.core.language import language_signal

_log = structlog.get_logger()
SHUTDOWN_SECONDS = 15.0  # hang up live typed calls and wait this long for their finish
_SHUTDOWN_POLL_SECONDS = 0.05
RETAINED_RECOVERY = (
    "the slot stays held: reconcile once the API is stopped (Plan 3d release runbook)"
)


class TextLineOutput:
    """`SpeechOutput` for typed calls: a sentence is "played" at once (the stored turn is the
    output), and there is nothing to stop."""

    async def speak(self, utterance_id: str, sentence: str) -> None:
        return None

    async def stop(self) -> None:
        return None


@dataclass(frozen=True)
class TextCallSession:
    """One typed call's actor (not yet opened) and the closer for its per-call resources."""

    actor: CallActor
    aclose: Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class TextCallStarted:
    call_id: CallId
    answered: bool  # False: a blocked number, already finished as blocked


class TextCalls(Protocol):
    """What the simulator routes need from the registry."""

    async def start(self, raw_number: str) -> TextCallStarted: ...
    def submit_line(self, call_id: CallId, text: str) -> None: ...
    def hang_up(self, call_id: CallId) -> None: ...
    @property
    def live_call_count(self) -> int:
        """Typed calls running in this process now (Reset to demo refuses while any is)."""
        ...


@dataclass(frozen=True)
class _HeldSlot:
    """A typed call's claimed capacity slot."""

    permit_id: PermitId
    owner_id: str


@dataclass
class _LiveCall:
    actor: CallActor
    task: asyncio.Task[None] | None = None
    next_turn_index: int = 1
    is_hung_up: bool = False


class TextCallRegistry:
    """Live typed calls by id. A finished call is removed once its actor has closed.

    With `admission` (public guardrails), each call reserves and claims a capacity slot
    before its session is built and releases it only after its actor and resources closed.
    A failure to close keeps the slot (logged `call_capacity_retained`)."""

    def __init__(
        self,
        build_session: Callable[[], Awaitable[TextCallSession]],
        admission: AdmissionGate | None = None,
    ) -> None:
        self._build_session = build_session
        self._admission = admission
        self._calls: dict[CallId, _LiveCall] = {}
        self._starting = 0  # starts in flight: shutdown waits for them too
        self._is_closed = False

    @property
    def live_call_count(self) -> int:
        return len(self._calls)

    async def start(self, raw_number: str) -> TextCallStarted:
        """Open and run a call. Raises LookupError before onboarding (no owner profile), and
        `CallCapacityExceeded` / `AdmissionUnavailable` before anything is built."""
        if self._is_closed:
            raise RuntimeError("TextCallRegistry: closed; no new typed calls")
        self._starting += 1
        try:
            held = await self._admit()
            return await self._start(raw_number, held)
        finally:
            self._starting -= 1

    def submit_line(self, call_id: CallId, text: str) -> None:
        """One caller turn: speech started, speech ended and the final turn, as text mode."""
        line = text.strip()
        if not line:
            raise ValueError("text: a typed line must not be blank")
        live = self._live(call_id)
        turn_index = live.next_turn_index
        live.next_turn_index += 1
        live.actor.submit(CallerSpeechStarted())
        live.actor.submit(CallerSpeechEnded())
        live.actor.submit(CallerTurnFinal(turn_index, line, language_signal(line)))

    def hang_up(self, call_id: CallId) -> None:
        self._hang_up(self._live(call_id))

    async def aclose(self, timeout_seconds: float = SHUTDOWN_SECONDS) -> None:
        """Refuse new calls, hang up every live call (including ones whose start was in flight)
        and wait up to `timeout_seconds` for each to finish; then cancel what remains, which
        still closes each actor so its call row is finished."""
        self._is_closed = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while self._calls or self._starting:
            for live in self._calls.values():
                self._hang_up(live)
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            tasks = [live.task for live in self._calls.values() if live.task is not None]
            if tasks:
                await asyncio.wait(tasks, timeout=min(remaining, _SHUTDOWN_POLL_SECONDS))
            else:
                await asyncio.sleep(_SHUTDOWN_POLL_SECONDS)
        pending = [live.task for live in self._calls.values() if live.task is not None]
        for task in pending:
            _log.error("text_call_shutdown_timed_out", task=task.get_name())
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def _admit(self) -> _HeldSlot | None:
        if self._admission is None:
            return None
        permit = await self._admission.reserve(CallTransport.TEXT_WEB)
        held = _HeldSlot(permit.permit_id, f"text-{uuid.uuid4().hex}")
        try:
            await self._admission.claim(held.permit_id, held.owner_id)
        except AdmissionUnavailable:
            # The claim may have committed with its reply lost: cancel frees only a slot that
            # is still a reservation; an active one stays held for reconciliation.
            if not await self._cancel(held):
                self._retain(held, "claim_uncertain")
            raise
        except BaseException:
            await self._cancel(held)
            raise
        return held

    async def _start(self, raw_number: str, held: _HeldSlot | None) -> TextCallStarted:
        try:
            session = await self._build_session()
        except BaseException:
            await self._release(held)  # nothing was built: a definite pre-start failure
            raise
        try:
            if self._is_closed:
                raise RuntimeError("TextCallRegistry: closed while the call was being built")
            opened = await session.actor.open(raw_number)
        except BaseException:
            try:
                await _discard(session)
            except BaseException:
                self._retain(held, "discard_failed")
                raise
            await self._release(held)
            raise
        live = _LiveCall(session.actor)
        self._calls[opened.call_id] = live
        live.task = asyncio.create_task(
            self._run(opened.call_id, session, held), name=f"text-call-{opened.call_id}"
        )
        if self._is_closed:  # shutdown began while open() ran: end this call too
            self._hang_up(live)
        if not opened.answer:  # blocked: the actor ends the call without speaking (A6)
            await asyncio.shield(live.task)
        return TextCallStarted(opened.call_id, opened.answer)

    def _hang_up(self, live: _LiveCall) -> None:
        if not live.is_hung_up:
            live.is_hung_up = True
            live.actor.submit(CallerHungUp())

    def _live(self, call_id: CallId) -> _LiveCall:
        live = self._calls.get(call_id)
        if live is None or live.actor.result is not None:
            raise KeyError(f"call {call_id} is not live")
        return live

    async def _cancel(self, held: _HeldSlot) -> bool:
        """Cancel the reservation: True if it was freed now."""
        if self._admission is None:
            return True
        try:
            return await self._admission.cancel_pending(held.permit_id)
        except AdmissionUnavailable:
            _log.error("call_capacity_cancel_failed", recovery="a reservation lapses unclaimed")
            return False

    async def _release(self, held: _HeldSlot | None) -> None:
        if held is None or self._admission is None:
            return
        try:
            freed = await self._admission.release(held.permit_id, held.owner_id)
        except AdmissionUnavailable:
            self._retain(held, "release_unavailable")
            return
        if not freed:
            _log.warning("call_capacity_already_free", owner_id=held.owner_id)

    def _retain(self, held: _HeldSlot | None, reason: str) -> None:
        if held is not None:
            _log.error(
                "call_capacity_retained",
                owner_id=held.owner_id,
                reason=reason,
                recovery=RETAINED_RECOVERY,
            )

    async def _run(self, call_id: CallId, session: TextCallSession, held: _HeldSlot | None) -> None:
        actor_closed = True  # run() closes the actor itself when it returns normally
        try:
            await session.actor.run()
        except asyncio.CancelledError:
            # Shutdown timed out: still finish the call row.
            actor_closed = await _close_actor(session, call_id)
            raise
        except Exception as error:
            _log.error(
                "text_call_failed",
                call_id=call_id,
                error_type=type(error).__name__,
                error_message=str(error),
            )
            actor_closed = await _close_actor(session, call_id)
        finally:
            self._calls.pop(call_id, None)
            try:
                await session.aclose()
            except BaseException:
                self._retain(held, "session_close_failed")
                raise
            if actor_closed:
                await self._release(held)
            else:
                self._retain(held, "actor_close_failed")


async def _close_actor(session: TextCallSession, call_id: CallId) -> bool:
    """Close the actor after a failed run; False (logged) if closing failed too."""
    try:
        await session.actor.close()
    except Exception as error:
        _log.error("text_call_close_failed", call_id=call_id, error_type=type(error).__name__)
        return False
    return True


async def _discard(session: TextCallSession) -> None:
    """A call that failed to open: stop whatever the actor started, then its resources."""
    try:
        await session.actor.close()
    finally:
        await session.aclose()
