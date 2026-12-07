"""Durable owner rings and retryable, process-local routing of answers to live actors."""

from __future__ import annotations

import asyncio
import math
from dataclasses import asdict, dataclass

import asyncpg
import structlog

from receptionist.adapters.postgres.errors import storage_errors
from receptionist.adapters.postgres.pool import PostgresTarget, connect_listener
from receptionist.brain.ports.call_runtime import EventSink
from receptionist.brain.ports.live import RingAnswer, RingNotRinging, RingStatus
from receptionist.core.call.commands import HandoffCard
from receptionist.core.call.events import OwnerAnswered, OwnerDeclined
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice

LISTENER_APPLICATION_NAME = "receptionist-owner-answer-listener"
_log = structlog.get_logger()


class PostgresRingAnswerStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def answer(self, ring_id: str, answer: RingAnswer) -> RingStatus:
        status = RingStatus.ACCEPTED if answer is RingAnswer.ACCEPT else RingStatus.DECLINED
        with storage_errors("answer_owner_ring"):
            row = await self._pool.fetchrow(
                "UPDATE owner_rings SET status=$2, answered_at=now(), updated_at=now()"
                " WHERE ring_id=$1 AND status='ringing' RETURNING ring_id",
                ring_id,
                status.value,
            )
            if row is not None:
                return status
            existing = await self._pool.fetchval(
                "SELECT status FROM owner_rings WHERE ring_id=$1", ring_id
            )
        if existing is None:
            raise KeyError(f"no ring with id {ring_id}")
        raise RingNotRinging(ring_id, RingStatus(existing))


@dataclass(frozen=True)
class _Registration:
    sink: EventSink


class _RegistrationChanged(Exception):
    """Roll back a claim whose actor unregistered while the query was in flight."""


class PostgresOwnerAnswers:
    def __init__(
        self, pool: asyncpg.Pool, target: PostgresTarget, *, retry_seconds: float = 0.1
    ) -> None:
        if not math.isfinite(retry_seconds) or retry_seconds <= 0:
            raise ValueError("retry_seconds: expected a finite positive duration")
        self._pool = pool
        self._target = target
        self._retry_seconds = retry_seconds
        self._registrations: dict[str, _Registration] = {}
        self._pending: set[str] = set()
        # Only uncertain commits retain a guard; confirmed durable marks remove it.
        self._submitted: set[str] = set()
        self._wake = asyncio.Event()
        self._lost = asyncio.Event()
        self._connection: asyncpg.Connection | None = None
        self._tasks: tuple[asyncio.Task[None], ...] = ()
        self._is_stopped = False

    def register(self, ring_id: str, sink: EventSink) -> None:
        if self._is_stopped:
            raise RuntimeError(f"ring {ring_id}: cannot register after owner answers stop")
        current = self._registrations.get(ring_id)
        if current is not None and current.sink != sink:
            raise ValueError(f"ring {ring_id}: already registered to another sink")
        if current is None:
            self._registrations[ring_id] = _Registration(sink)
        self._pending.add(ring_id)  # catches the INSERT→register notification race
        self._wake.set()

    def unregister(self, ring_id: str) -> None:
        self._registrations.pop(ring_id, None)
        if ring_id not in self._submitted:
            self._pending.discard(ring_id)

    async def start(self) -> None:
        if self._is_stopped:
            raise RuntimeError("owner answers: cannot restart after stop")
        if self._tasks:
            return
        await self._connect()
        self._tasks = (
            asyncio.create_task(self._listen(), name="owner_answer_listen"),
            asyncio.create_task(self._deliver_pending(), name="owner_answer_deliver"),
        )
        for task in self._tasks:
            task.add_done_callback(_log_task_failure)
        self._scan()

    async def stop(self) -> None:
        self._is_stopped = True
        tasks, self._tasks = self._tasks, ()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._close_connection()
        self._registrations.clear()
        self._pending.clear()
        self._submitted.clear()

    def _scan(self) -> None:
        self._pending.update(self._registrations)
        self._pending.update(self._submitted)
        self._wake.set()

    async def _connect(self) -> None:
        self._lost.clear()
        connection = await connect_listener(self._target, LISTENER_APPLICATION_NAME)
        self._connection = connection
        try:
            connection.add_termination_listener(lambda _: self._lost.set())
            await connection.add_listener("owner_answer", self._on_answer)
        except BaseException:
            await self._close_connection()
            raise

    def _on_answer(
        self,
        connection: asyncpg.Connection | asyncpg.pool.PoolConnectionProxy[asyncpg.Record],
        pid: int,
        channel: str,
        payload: object,
    ) -> None:
        if isinstance(payload, str) and payload in self._registrations:
            self._pending.add(payload)
            self._wake.set()

    async def _listen(self) -> None:
        while True:
            await self._lost.wait()
            _log.warning("owner_answer_listener_disconnected")
            await self._close_connection()
            while True:
                await asyncio.sleep(self._retry_seconds)
                try:
                    await self._connect()
                except Exception as error:
                    _log.warning(
                        "owner_answer_listener_reconnect_failed", error_type=type(error).__name__
                    )
                    continue
                self._scan()
                break

    async def _deliver_pending(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            pending = tuple(self._pending)
            self._pending.difference_update(pending)
            for ring_id in pending:
                try:
                    await self._deliver(ring_id)
                except _RegistrationChanged:
                    pass  # transaction rolled back; a new register scheduled its own scan
                except Exception as error:
                    _log.warning(
                        "owner_answer_delivery_failed",
                        ring_id=ring_id,
                        error_type=type(error).__name__,
                    )
                    if ring_id in self._registrations or ring_id in self._submitted:
                        self._pending.add(ring_id)
            if self._pending:
                await asyncio.sleep(self._retry_seconds)
                self._wake.set()

    async def _deliver(self, ring_id: str) -> None:
        registration = self._registrations.get(ring_id)
        if registration is None and ring_id not in self._submitted:
            return
        async with self._pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "UPDATE owner_rings SET delivered_at=now() WHERE ring_id=$1"
                " AND status IN ('accepted','declined') AND delivered_at IS NULL RETURNING status",
                ring_id,
            )
            if row is not None and ring_id not in self._submitted:
                if registration is None or self._registrations.get(ring_id) is not registration:
                    raise _RegistrationChanged(
                        f"ring {ring_id}: registration changed during delivery"
                    )
                status = RingStatus(row["status"])
                event = (
                    OwnerAnswered(ring_id)
                    if status is RingStatus.ACCEPTED
                    else OwnerDeclined(ring_id)
                )
                # No await between sink submission and the local guard. The production
                # actor's submit never raises; a lost COMMIT reply must not replay this event.
                registration.sink(event)
                self._submitted.add(ring_id)
        self._submitted.discard(
            ring_id
        )  # commit confirmed, or an earlier commit was already durable

    async def _close_connection(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None and not connection.is_closed():
            try:
                await connection.close(timeout=2)
            except (OSError, asyncpg.PostgresError, TimeoutError):
                connection.terminate()


def _log_task_failure(task: asyncio.Task[None]) -> None:
    """A dead listener or delivery task stops all owner answers, so it must never die quietly."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        _log.error(
            "owner_answer_task_failed",
            task=task.get_name(),
            error_type=type(error).__name__,
            error_message=str(error),
        )


class PostgresOwnerChannel:
    def __init__(self, pool: asyncpg.Pool, answers: PostgresOwnerAnswers) -> None:
        self._pool = pool
        self._answers = answers
        self._sink: EventSink | None = None
        self._rings: set[str] = set()

    def bind(self, sink: EventSink) -> None:
        self._sink = sink

    async def ring(self, call_id: CallId, ring_id: str, attempt: int, card: HandoffCard) -> None:
        """Upsert by ring_id; a retry never reopens a closed row. Core retries only a ring that is
        still active, so a cancelled or answered ring_id is never rung again."""
        if self._sink is None:
            raise RuntimeError(f"ring {ring_id}: PostgresOwnerChannel.bind() required before ring")
        with storage_errors("ring_owner"):
            await self._pool.execute(
                "INSERT INTO owner_rings (ring_id, call_id, attempt, card, status)"
                " VALUES ($1, $2, $3, $4, 'ringing')"
                " ON CONFLICT (ring_id) DO UPDATE"
                " SET attempt=EXCLUDED.attempt, card=EXCLUDED.card, updated_at=now()",
                ring_id,
                call_id,
                attempt,
                asdict(card),
            )
        self._answers.register(ring_id, self._sink)
        self._rings.add(ring_id)

    async def cancel(self, call_id: CallId, ring_id: str) -> None:
        with storage_errors("cancel_owner_ring"):
            await self._pool.execute(
                "UPDATE owner_rings SET status='cancelled', updated_at=now()"
                " WHERE ring_id=$1 AND call_id=$2 AND status='ringing'",
                ring_id,
                call_id,
            )
        self._answers.unregister(ring_id)
        self._rings.discard(ring_id)

    async def notify(self, call_id: CallId, effect_id: str, notice: OwnerNotice) -> None:
        _log.info(
            "owner_notice_pushed_via_row",
            call_id=call_id,
            effect_id=effect_id,
        )

    async def notify_system(self, notice: OwnerNotice) -> None:
        _log.info("owner_notice_pushed_via_row", effect_id=notice.notice_key)

    async def aclose(self) -> None:
        for ring_id in self._rings:
            self._answers.unregister(ring_id)
        self._rings.clear()
