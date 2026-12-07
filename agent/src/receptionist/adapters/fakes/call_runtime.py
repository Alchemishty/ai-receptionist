"""Doubles for the new call runtime ports, with fault modes (runtime design §7.3 to §7.5, §10).

Each fake takes a `mode` for every method (`ok`, `hang` or `fail`), optional `method_modes`
overriding it per method, and `fail_times`: the first N calls of each method fail even in `ok`
mode. Every attempt is recorded in `calls` before its fault applies, so tests can count tries.
`hang` never returns until cancelled; `fail` raises (`FakeAdapterError`, or a storage error for
the store, the only kinds its port allows). `set_mode` changes one method's mode mid-test.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Literal, get_args

from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.brain.ports.call_runtime import EventSink
from receptionist.brain.ports.storage import (
    CallBundle,
    DecisionRecord,
    FinishResult,
    LlmCallRecord,
    LoggedEvent,
    NewCall,
    PermanentStorageError,
    PostCallReport,
    TransientStorageError,
    TurnRecord,
)
from receptionist.core.call.commands import CallEnded, HandoffCard
from receptionist.core.call.events import OwnerAnswered, OwnerDeclined, TimerFired, TimerName
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import SavedMessage

type FakeMode = Literal["ok", "hang", "fail"]
_MODES: tuple[str, ...] = get_args(FakeMode.__value__)


class FakeAdapterError(Exception):
    """Raised by a fake in `fail` mode, or while `fail_times` lasts."""


class _Faults:
    """Applies one fake's fault modes, per method."""

    def __init__(
        self,
        owner: str,
        methods: frozenset[str],
        mode: FakeMode,
        fail_times: int,
        method_modes: Mapping[str, FakeMode] | None,
        error: Callable[[str], Exception],
    ) -> None:
        overrides = dict(method_modes or {})
        unknown = sorted(set(overrides) - methods)
        if unknown:
            raise ValueError(f"{owner}: method_modes names unknown methods {unknown}")
        bad_modes = sorted(m for m in (mode, *overrides.values()) if m not in _MODES)
        if bad_modes:
            raise ValueError(f"{owner}: unknown modes {bad_modes}; expected one of {_MODES}")
        if fail_times < 0:
            raise ValueError(f"{owner}: fail_times must be >= 0, got {fail_times}")
        self._owner = owner
        self._modes = {method: overrides.get(method, mode) for method in methods}
        self._failures_left = dict.fromkeys(methods, fail_times)
        self._shared_failures_left = 0
        self._error = error

    def set_mode(self, method: str, mode: FakeMode) -> None:
        if method not in self._modes:
            raise ValueError(f"{self._owner}: no method {method!r}")
        if mode not in _MODES:
            raise ValueError(f"{self._owner}: unknown mode {mode!r}; expected one of {_MODES}")
        self._modes[method] = mode

    def fail_next(self, calls: int) -> None:
        """The next `calls` calls fail, whichever methods they are (one outage)."""
        if calls < 0:
            raise ValueError(f"{self._owner}: fail_next needs calls >= 0, got {calls}")
        self._shared_failures_left = calls

    async def apply(self, method: str) -> None:
        mode = self._modes[method]
        if mode == "hang":
            await asyncio.get_running_loop().create_future()  # never resolved; cancel ends it
        if mode == "fail":
            raise self._error(f"{self._owner}.{method} failed: fail mode")
        if self._shared_failures_left > 0:
            self._shared_failures_left -= 1
            raise self._error(f"{self._owner}.{method} failed: fail_next")
        if self._failures_left[method] > 0:
            self._failures_left[method] -= 1
            raise self._error(f"{self._owner}.{method} failed: fail_times")


def _require_sink(sink: EventSink | None, owner: str) -> EventSink:
    if sink is None:
        raise RuntimeError(f"{owner}.bind() must be called before it can submit events")
    return sink


class FakeClock:
    """A clock that moves only when the test calls `advance`."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
        self._monotonic = 1000.0

    def now(self) -> datetime:
        return self._now

    def monotonic_seconds(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._monotonic += seconds


class FakeTimers:
    """Timers that fire only when the test calls `fire`."""

    def __init__(self) -> None:
        self.running: dict[TimerName, tuple[float, int]] = {}  # timer → (seconds, generation)
        self.started: list[tuple[TimerName, float, int]] = []
        self._sink: EventSink | None = None

    def bind(self, sink: EventSink) -> None:
        self._sink = sink

    def start(self, timer: TimerName, seconds: float, generation: int) -> None:
        self.running[timer] = (seconds, generation)
        self.started.append((timer, seconds, generation))

    def cancel(self, timer: TimerName) -> None:
        self.running.pop(timer, None)

    def cancel_all(self) -> None:
        self.running.clear()

    def fire(self, timer: TimerName) -> bool:
        """Fire a running timer with its stored generation. False if it isn't running."""
        if timer not in self.running:
            return False
        sink = _require_sink(self._sink, "FakeTimers")
        _, generation = self.running.pop(timer)
        sink(TimerFired(timer, generation))
        return True


class FakeOwnerChannel:
    """`calls` records `ring:<ring_id>:<attempt>`, `cancel:<ring_id>` and `notify:<effect_id>`
    in order. A ring that returns shows its card (upserted by ring_id); `answer` submits with
    the ringing ring_id."""

    def __init__(
        self,
        mode: FakeMode = "ok",
        fail_times: int = 0,
        *,
        method_modes: Mapping[str, FakeMode] | None = None,
    ) -> None:
        self._faults = _Faults(
            "FakeOwnerChannel",
            frozenset({"ring", "cancel", "notify", "notify_system"}),
            mode,
            fail_times,
            method_modes,
            FakeAdapterError,
        )
        self.calls: list[str] = []
        self.cards: list[HandoffCard] = []
        self.notices: list[tuple[str, OwnerNotice]] = []
        self.system_notices: list[OwnerNotice] = []
        self.ringing_id: str | None = None
        self._sink: EventSink | None = None

    def bind(self, sink: EventSink) -> None:
        self._sink = sink

    async def ring(self, call_id: CallId, ring_id: str, attempt: int, card: HandoffCard) -> None:
        self.calls.append(f"ring:{ring_id}:{attempt}")
        await self._faults.apply("ring")
        self.cards.append(card)
        self.ringing_id = ring_id

    async def cancel(self, call_id: CallId, ring_id: str) -> None:
        self.calls.append(f"cancel:{ring_id}")
        await self._faults.apply("cancel")
        if self.ringing_id == ring_id:
            self.ringing_id = None

    async def notify(self, call_id: CallId, effect_id: str, notice: OwnerNotice) -> None:
        self.calls.append(f"notify:{effect_id}")
        await self._faults.apply("notify")
        self.notices.append((effect_id, notice))

    async def notify_system(self, notice: OwnerNotice) -> None:
        self.calls.append(f"notify_system:{notice.notice_key}")
        await self._faults.apply("notify_system")
        self.system_notices.append(notice)

    def answer(self, accept: bool = True) -> bool:
        """The owner taps Accept (or Decline). False, and nothing submitted, unless ringing."""
        if self.ringing_id is None:
            return False
        sink = _require_sink(self._sink, "FakeOwnerChannel")
        ring_id, self.ringing_id = self.ringing_id, None
        sink(OwnerAnswered(ring_id) if accept else OwnerDeclined(ring_id))
        return True


class FakeSpeechOutput:
    """`calls` records `speak:<utterance_id>` and `stop`; `spoken` holds only played
    sentences and `stops` only completed stops."""

    def __init__(
        self,
        mode: FakeMode = "ok",
        fail_times: int = 0,
        *,
        method_modes: Mapping[str, FakeMode] | None = None,
    ) -> None:
        self._faults = _Faults(
            "FakeSpeechOutput",
            frozenset({"speak", "stop"}),
            mode,
            fail_times,
            method_modes,
            FakeAdapterError,
        )
        self.calls: list[str] = []
        self.spoken: list[tuple[str, str]] = []
        self.stops = 0

    async def speak(self, utterance_id: str, sentence: str) -> None:
        self.calls.append(f"speak:{utterance_id}")
        await self._faults.apply("speak")
        self.spoken.append((utterance_id, sentence))

    async def stop(self) -> None:
        self.calls.append("stop")
        await self._faults.apply("stop")
        self.stops += 1

    def sentences(self) -> list[str]:
        return [sentence for _, sentence in self.spoken]


type StoreErrorKind = Literal["transient", "permanent"]
_STORE_ERRORS: dict[str, Callable[[str], Exception]] = {
    "transient": TransientStorageError,
    "permanent": PermanentStorageError,
}


class FakeCallStore:
    """An `InMemoryCallStore` behind fault modes; failures raise the storage error of kind
    `error`. `calls` records each attempt as `method:key` (reads as `method`); `committed`
    records each write that succeeded, in order, and may be a log shared with other doubles.
    `store` is the store underneath, for reading back without faults."""

    def __init__(
        self,
        mode: FakeMode = "ok",
        fail_times: int = 0,
        *,
        method_modes: Mapping[str, FakeMode] | None = None,
        fail_calls: int = 0,
        error: StoreErrorKind = "transient",
        commit_log: list[str] | None = None,
        store: InMemoryCallStore | None = None,
    ) -> None:
        if error not in _STORE_ERRORS:
            raise ValueError(f"FakeCallStore: unknown error kind {error!r}")
        self._faults = _Faults(
            "FakeCallStore",
            frozenset(
                {
                    "create",
                    "append_event",
                    "append_turn",
                    "append_decision",
                    "append_llm_call",
                    "unattached_llm_calls",
                    "finish_call",
                    "save_message",
                    "load_for_post_call",
                    "save_post_call",
                }
            ),
            mode,
            fail_times,
            method_modes,
            _STORE_ERRORS[error],
        )
        self._faults.fail_next(fail_calls)
        self.calls: list[str] = []
        self.committed: list[str] = commit_log if commit_log is not None else []
        self.store = store if store is not None else InMemoryCallStore()

    def set_mode(self, method: str, mode: FakeMode) -> None:
        self._faults.set_mode(method, mode)

    def fail_next(self, calls: int) -> None:
        self._faults.fail_next(calls)

    async def _enter(self, method: str, key: str | None = None) -> str:
        entry = method if key is None else f"{method}:{key}"
        self.calls.append(entry)
        await self._faults.apply(method)
        return entry

    async def create(self, call: NewCall) -> None:
        entry = await self._enter("create", call.call_id)
        await self.store.create(call)
        self.committed.append(entry)

    async def append_event(self, call_id: CallId, event: LoggedEvent) -> None:
        entry = await self._enter("append_event", event.event_id)
        await self.store.append_event(call_id, event)
        self.committed.append(entry)

    async def append_turn(self, call_id: CallId, turn: TurnRecord) -> None:
        entry = await self._enter("append_turn", str(turn.turn_seq))
        await self.store.append_turn(call_id, turn)
        self.committed.append(entry)

    async def append_decision(self, call_id: CallId, decision: DecisionRecord) -> None:
        entry = await self._enter("append_decision", str(decision.decision_seq))
        await self.store.append_decision(call_id, decision)
        self.committed.append(entry)

    async def append_llm_call(self, call_id: CallId | None, record: LlmCallRecord) -> None:
        entry = await self._enter("append_llm_call", record.llm_call_id)
        await self.store.append_llm_call(call_id, record)
        self.committed.append(entry)

    async def unattached_llm_calls(self, limit: int) -> list[LlmCallRecord]:
        await self._enter("unattached_llm_calls")
        return await self.store.unattached_llm_calls(limit)

    async def finish_call(self, call_id: CallId, ended: CallEnded) -> FinishResult:
        entry = await self._enter("finish_call", call_id)
        result = await self.store.finish_call(call_id, ended)
        self.committed.append(entry)
        return result

    async def save_message(self, call_id: CallId, saved: SavedMessage) -> None:
        entry = await self._enter("save_message", call_id)
        await self.store.save_message(call_id, saved)
        self.committed.append(entry)

    async def load_for_post_call(self, call_id: CallId) -> CallBundle:
        await self._enter("load_for_post_call")
        return await self.store.load_for_post_call(call_id)

    async def save_post_call(self, call_id: CallId, report: PostCallReport) -> None:
        entry = await self._enter("save_post_call", call_id)
        await self.store.save_post_call(call_id, report)
        self.committed.append(entry)
