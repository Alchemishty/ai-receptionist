"""One dedicated LISTEN connection fans out ID-only changes to bounded tab queues."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Literal

import asyncpg
import structlog
from pydantic import BaseModel, ConfigDict, ValidationError

from receptionist.adapters.postgres.pool import PostgresTarget, connect_listener
from receptionist.brain.ports.change_subscribers import ChangeSubscribers
from receptionist.brain.ports.live import ChangeEvent, Resync

LISTENER_APPLICATION_NAME = "receptionist-ui-listener"
_log = structlog.get_logger()


class _Payload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    table: str
    op: Literal["INSERT", "UPDATE", "DELETE"]
    id: str
    call_id: str | None


class PostgresChangeFeed:
    def __init__(
        self,
        target: PostgresTarget,
        reconnect_seconds: tuple[float, ...] = (0.5, 1, 2, 5),
    ) -> None:
        if not reconnect_seconds or any(
            not math.isfinite(delay) or delay <= 0 for delay in reconnect_seconds
        ):
            raise ValueError("reconnect_seconds: expected finite positive backoff values")
        self._target = target
        self._reconnect_seconds = reconnect_seconds
        self._subscribers = ChangeSubscribers()
        self._connection: asyncpg.Connection | None = None
        self._task: asyncio.Task[None] | None = None
        self._disconnected = asyncio.Event()
        self._is_connected = False
        self._is_stopped = False

    async def subscribe(self) -> AsyncGenerator[ChangeEvent | Resync, None]:
        initial = None if self._is_connected else Resync("listener_disconnected")
        async with aclosing(self._subscribers.subscribe(initial)) as subscription:
            async for event in subscription:
                yield event

    async def start(self) -> None:
        if self._is_stopped:
            raise RuntimeError("change feed: cannot restart after stop; create a new feed")
        if self._task is not None:
            return
        await self._connect()
        self._task = asyncio.create_task(self._listen())

    async def stop(self) -> None:
        self._is_stopped = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_connection()
        self._subscribers.close()

    async def _connect(self) -> None:
        self._disconnected.clear()
        connection = await connect_listener(self._target, LISTENER_APPLICATION_NAME)
        self._connection = connection
        try:
            connection.add_termination_listener(self._on_terminated)
            await connection.add_listener("ui_changed", self._on_change)
            self._is_connected = True
        except BaseException:
            await self._close_connection()
            raise

    def _on_terminated(
        self, connection: asyncpg.Connection | asyncpg.pool.PoolConnectionProxy[asyncpg.Record]
    ) -> None:
        self._is_connected = False
        if not self._is_stopped:
            self._subscribers.publish(Resync("listener_disconnected"))
        self._disconnected.set()

    async def _listen(self) -> None:
        while True:
            await self._disconnected.wait()
            _log.warning("ui_change_listener_disconnected")
            await self._close_connection()
            attempt = 0
            while True:
                await asyncio.sleep(
                    self._reconnect_seconds[min(attempt, len(self._reconnect_seconds) - 1)]
                )
                try:
                    await self._connect()
                except Exception as error:
                    _log.warning(
                        "ui_change_listener_reconnect_failed", error_type=type(error).__name__
                    )
                    attempt += 1
                    continue
                self._subscribers.publish(Resync("listener_reconnected"))
                break

    def _on_change(
        self,
        connection: asyncpg.Connection | asyncpg.pool.PoolConnectionProxy[asyncpg.Record],
        pid: int,
        channel: str,
        payload: object,
    ) -> None:
        if not isinstance(payload, str):
            _log.warning("ui_change_payload_invalid")
            return
        try:
            parsed = _Payload.model_validate_json(payload)
        except ValidationError:
            _log.warning("ui_change_payload_invalid")  # no caller-derived payload in logs
            return
        self._subscribers.publish(ChangeEvent(parsed.table, parsed.op, parsed.id, parsed.call_id))

    async def _close_connection(self) -> None:
        self._is_connected = False
        connection, self._connection = self._connection, None
        if connection is not None and not connection.is_closed():
            try:
                await connection.close(timeout=2)
            except (OSError, asyncpg.PostgresError, TimeoutError):
                connection.terminate()
