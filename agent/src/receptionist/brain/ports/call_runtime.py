"""Ports of the non-blocking call runtime (runtime design §7.3, §7.5, §7.6, §9).

Every result reaches the call through a synchronous `EventSink`; adapters never await the
call.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from receptionist.brain.ports.storage import LlmCallRecord, NewCall, TurnRecord
from receptionist.core.call.commands import (
    CallEnded,
    DecisionRecorded,
    EnqueuePostCall,
    HandoffCard,
    MessageSaved,
)
from receptionist.core.call.events import Event, TimerName
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice

type EventSink = Callable[[Event], None]
"""Puts an event on the call's queue without waiting (the actor's `submit`)."""


class Clock(Protocol):
    """`brain` reads time only through this port (runtime design §9)."""

    def now(self) -> datetime: ...
    def monotonic_seconds(self) -> float: ...


class SpeechOutput(Protocol):
    """Awaited only inside the speech supervisor's tasks."""

    async def speak(self, utterance_id: str, sentence: str) -> None:
        """Play one sentence; returns when it has finished playing."""
        ...

    async def stop(self) -> None: ...


class OwnerChannel(Protocol):
    """The owner's phone. A ring is upserted by `ring_id`, so a retried attempt updates the
    one card; answers are submitted to the bound sink stamped with the ringing `ring_id`."""

    def bind(self, sink: EventSink) -> None: ...
    async def ring(
        self, call_id: CallId, ring_id: str, attempt: int, card: HandoffCard
    ) -> None: ...
    async def cancel(self, call_id: CallId, ring_id: str) -> None: ...
    async def notify(self, call_id: CallId, effect_id: str, notice: OwnerNotice) -> None: ...
    async def notify_system(self, notice: OwnerNotice) -> None:
        """A notice that isn't about a call (spec §7.5 `system`): no call, no effect id."""
        ...


class Timers(Protocol):
    """Synchronous commands. A timer that fires submits `TimerFired(timer, generation)` with
    the generation it was started with; starting a running timer replaces it."""

    def bind(self, sink: EventSink) -> None: ...
    def start(self, timer: TimerName, seconds: float, generation: int) -> None: ...
    def cancel(self, timer: TimerName) -> None: ...
    def cancel_all(self) -> None: ...


# --- Write items (runtime design §7.4) --------------------------------------------------


@dataclass(frozen=True)
class CallOpened:
    call: NewCall


@dataclass(frozen=True)
class EventLogged:
    event: Event


@dataclass(frozen=True)
class TurnRecorded:
    turn: TurnRecord


@dataclass(frozen=True)
class LlmCallRecorded:
    record: LlmCallRecord


type WriteItem = (
    CallOpened
    | EventLogged
    | TurnRecorded
    | DecisionRecorded
    | MessageSaved
    | LlmCallRecorded
    | CallEnded
    | EnqueuePostCall
)


class WriteSink(Protocol):
    """The call's write queue as producers see it: `put` never waits."""

    def put(self, item: WriteItem) -> None: ...
