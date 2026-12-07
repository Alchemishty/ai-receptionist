"""The call's write queue: one consumer writes every item in put order (runtime design §7.4).

`put` never waits, so nothing on the call's path awaits the database. Each write is retried on
transient errors and dropped on permanent ones, with an error log naming the item. During an
outage a breaker swaps the full attempts for one short probe per item. The post-call job is
held until the call has ended and released last, so it reads a complete call (D1).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

import structlog

from receptionist.brain.ports.call_runtime import (
    CallOpened,
    EventLogged,
    LlmCallRecorded,
    TurnRecorded,
    WriteItem,
)
from receptionist.brain.ports.storage import (
    CallStore,
    DecisionRecord,
    FinishResult,
    JobKind,
    JobQueue,
    PermanentStorageError,
    TransientStorageError,
)
from receptionist.brain.ports.tracing import Tracer
from receptionist.core.call.commands import (
    CallEnded,
    DecisionRecorded,
    EnqueuePostCall,
    MessageSaved,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId
from receptionist.core.policy_input import (
    Action,
    EndCallAction,
    RingOwnerAction,
    SaveMessageAction,
)

_log = structlog.get_logger()


@dataclass(frozen=True)
class _WriteAttempt:
    is_written: bool
    attempts: int
    error_type: str | None


def _key(item: WriteItem) -> str:
    """The item's idempotency key, for logs. Never call content."""
    match item:
        case CallOpened(call):
            return call.call_id
        case EventLogged(event):
            return event.event_id
        case TurnRecorded(turn):
            return str(turn.turn_seq)
        case DecisionRecorded():
            return str(item.decision_seq)
        case LlmCallRecorded(record):
            return record.llm_call_id
        case CallEnded() | EnqueuePostCall() | MessageSaved():
            return type(item).__name__


def decision_record(item: DecisionRecorded) -> DecisionRecord:
    claims = item.claims
    return DecisionRecord(
        item.decision_seq,
        item.turn_index,
        item.directive.goal.value,
        item.directive.say_hint,
        item.rules_fired,
        item.identity.status.value,
        item.identity.verification.value,
        item.risk.score,
        item.risk.red_flags,
        claims.intent.purpose.value if claims is not None else None,
        claims.intent.purpose_confidence if claims is not None else None,
        item.conflicting_rules,
        item.risk.weak_signals,
        item.relationship.value if item.relationship else None,
        item.need.value if item.need else None,
        item.importance.score if item.importance else None,
        item.mode.value if item.mode else None,
        tuple(_action_name(action) for action in item.actions),
    )


def _action_name(action: Action) -> str:
    match action:
        case RingOwnerAction():
            return "ring_owner"
        case SaveMessageAction():
            return "save_message"
        case EndCallAction(resolution=resolution):
            return f"end_call:{resolution.value}"


class WriteQueue:
    """Implements `WriteSink`. Attach it to the call's task group before the first `put`;
    `drain()` before `stop()` at the end of the call."""

    def __init__(
        self,
        calls: CallStore,
        jobs: JobQueue,
        timeouts: TimeoutConfig,
        on_finished: Callable[[FinishResult], None] | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        if timeouts.write_attempts < 1:
            raise ValueError(f"write_attempts must be >= 1, got {timeouts.write_attempts}")
        if len(timeouts.write_retry_backoff_ms) < timeouts.write_attempts - 1:
            raise ValueError(
                f"write_retry_backoff_ms has {len(timeouts.write_retry_backoff_ms)} waits; "
                f"write_attempts={timeouts.write_attempts} needs {timeouts.write_attempts - 1}"
            )
        self._tracer = tracer
        self._calls = calls
        self._jobs = jobs
        self._timeouts = timeouts
        self._on_finished = on_finished  # gets what the finish inserted (mode notices)
        self._queue: asyncio.Queue[WriteItem] = asyncio.Queue()
        self._consumer: asyncio.Task[None] | None = None
        self._held: EnqueuePostCall | None = None
        self._call_id: CallId | None = None
        self._is_call_not_recorded = False
        self._is_breaker_open = False
        self._is_stopped = False
        self._is_post_call_pending = False  # released, not yet written or dropped
        self._fallback_writes: set[asyncio.Task[None]] = set()

    def attach(self, group: asyncio.TaskGroup) -> None:
        if self._consumer is not None:
            raise RuntimeError("WriteQueue.attach() was already called for this call")
        self._consumer = group.create_task(self._consume())

    def put(self, item: WriteItem) -> None:
        if self._is_stopped:
            # A late item (an LLM row from a stream cancelled at the very end) still gets
            # written, directly and unordered, rather than lost.
            _log.warning("write_after_stop", item=type(item).__name__, key=_key(item))
            task = asyncio.ensure_future(self._write_after_stop(item))
            self._fallback_writes.add(task)
            task.add_done_callback(self._fallback_writes.discard)
            return
        self._queue.put_nowait(item)

    def hold_final(self, item: EnqueuePostCall) -> None:
        """Keep the post-call job back until `release_final`, so every late item goes first."""
        self._held = item

    def release_final(self) -> None:
        """Queue the held post-call job behind everything put so far. Nothing held (a blocked
        number gets no post-call job) means nothing to release."""
        if self._held is not None:
            self._queue.put_nowait(self._held)
            self._held = None
            self._is_post_call_pending = True

    async def drain(self) -> None:
        """Wait until every queued item is written or dropped, bounded by
        write_drain_seconds. A hung store must not hang the end of the call."""
        try:
            async with asyncio.timeout(self._timeouts.write_drain_seconds):
                await self._queue.join()
        except TimeoutError:
            _log.error(
                "write_drain_timed_out",
                pending_items=self._queue.qsize(),
                drain_seconds=self._timeouts.write_drain_seconds,
            )

    def stop(self) -> None:
        """Stop the consumer. A post-call job still held or queued is lost: logged as
        `post_call_not_enqueued`, so the call shows as pending rather than silently."""
        if self._held is not None or self._is_post_call_pending:
            _log.error("post_call_not_enqueued", reason="stopped_before_written")
            self._held = None
            self._is_post_call_pending = False
        self._is_stopped = True
        if self._consumer is not None:
            self._consumer.cancel()

    # --- consumer ---------------------------------------------------------------------

    async def _write_after_stop(self, item: WriteItem) -> None:
        try:
            await self._write(item)
        except Exception as error:  # never an unobserved task exception
            _log.error("write_crashed", item=type(item).__name__, error_type=type(error).__name__)

    async def _consume(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                await self._write(item)
            except Exception as error:  # last line of defence: the consumer must outlive a bug
                _log.error(
                    "write_crashed", item=type(item).__name__, error_type=type(error).__name__
                )
            finally:
                self._queue.task_done()
            if isinstance(item, EnqueuePostCall):
                self._is_post_call_pending = False  # written, or dropped with its own log

    async def _write(self, item: WriteItem) -> None:
        if isinstance(item, CallOpened):
            self._call_id = item.call.call_id
        elif self._call_id is None:
            _log.error("write_before_call_opened", item=type(item).__name__, key=_key(item))
            return
        if self._is_call_not_recorded:
            if isinstance(item, EnqueuePostCall):
                _log.error("post_call_not_enqueued", reason="call_not_recorded")
            return
        outcome = await self._attempt_all(item)
        if outcome.is_written:
            return
        _log.error(
            "write_dropped",
            item=type(item).__name__,
            key=_key(item),
            attempts=outcome.attempts,
            error_type=outcome.error_type,
            breaker_open=self._is_breaker_open,
        )
        if isinstance(item, CallOpened):
            self._is_call_not_recorded = True
            _log.error("call_not_recorded", call_id=item.call.call_id)
        if isinstance(item, EnqueuePostCall):
            _log.error("post_call_not_enqueued", error_type=outcome.error_type)

    async def _attempt_all(self, item: WriteItem) -> _WriteAttempt:
        if self._is_breaker_open:
            # During an outage each item gets one short probe instead of the full attempts.
            try:
                error_type = await self._attempt(item, self._timeouts.write_probe_ms)
            except _Permanent as permanent:
                return _WriteAttempt(False, 1, permanent.error_type)
            if error_type is None:
                self._close_breaker()
                return _WriteAttempt(True, 1, None)
            return _WriteAttempt(False, 1, error_type)
        attempts = self._timeouts.write_attempts
        error_type = None
        for attempt in range(1, attempts + 1):
            try:
                error_type = await self._attempt(item, self._timeouts.db_background_write_ms)
            except _Permanent as permanent:
                return _WriteAttempt(False, attempt, permanent.error_type)
            if error_type is None:
                return _WriteAttempt(True, attempt, None)
            if attempt < attempts:
                await asyncio.sleep(self._timeouts.write_retry_backoff_ms[attempt - 1] / 1000)
        self._open_breaker()
        return _WriteAttempt(False, attempts, error_type)

    async def _attempt(self, item: WriteItem, bound_ms: int) -> str | None:
        """One bounded try. Returns None on success, the error type on a transient failure,
        and raises _Permanent for a failure that retrying can't fix."""
        try:
            async with asyncio.timeout(bound_ms / 1000):
                await self._store(item)
        except (TransientStorageError, TimeoutError) as error:
            return type(error).__name__
        except PermanentStorageError as error:
            raise _Permanent(type(error).__name__) from error
        except Exception as error:  # a bug-shaped store error: retrying won't fix it
            raise _Permanent(type(error).__name__) from error
        return None

    async def _store(self, item: WriteItem) -> None:
        call_id = self._call_id
        if call_id is None:
            raise PermanentStorageError("write before CallOpened")
        match item:
            case CallOpened(call):
                await self._calls.create(call)
            case EventLogged(event):
                await self._calls.append_event(call_id, event)
            case TurnRecorded(turn):
                await self._calls.append_turn(call_id, turn)
            case DecisionRecorded():
                await self._calls.append_decision(call_id, decision_record(item))
                if self._tracer is not None and item.importance is not None:
                    try:
                        async with self._tracer.span(
                            "policy.score",
                            turn_index=item.turn_index,
                            attention_points=round(item.importance.score * 100, 6),
                            resolution_points=round(item.resolution_score * 100, 6),
                            components="; ".join(item.importance.reasons),
                            mode=item.mode.value if item.mode else None,
                            goal=item.directive.goal.value,
                            outcome=item.outcome.value if item.outcome else None,
                        ):
                            pass
                    except Exception as error:
                        _log.warning("score_trace_failed", error_type=type(error).__name__)

            case LlmCallRecorded(record):
                await self._calls.append_llm_call(call_id, record)
            case MessageSaved(saved):
                await self._calls.save_message(call_id, saved)
            case CallEnded():
                finished = await self._calls.finish_call(call_id, item)
                if self._on_finished is not None:
                    self._on_finished(finished)
            case EnqueuePostCall():
                await self._jobs.enqueue(JobKind.POST_CALL, {"call_id": call_id})

    def _open_breaker(self) -> None:
        if not self._is_breaker_open:
            self._is_breaker_open = True
            _log.error("write_breaker_opened")

    def _close_breaker(self) -> None:
        self._is_breaker_open = False
        _log.info("write_breaker_closed")


class _Permanent(Exception):
    def __init__(self, error_type: str) -> None:
        super().__init__(error_type)
        self.error_type = error_type
