"""Fault injection uses real Postgres transactions, including lost statement/commit replies."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


@dataclass
class DeliveryFault:
    mode: str
    injected: bool = False
    failed: asyncio.Event = field(default_factory=asyncio.Event)
    allow_retry: asyncio.Event = field(default_factory=asyncio.Event)
    on_claim: Callable[[], None] = lambda: None


class FaultPool:
    def __init__(self, pool, fault: DeliveryFault):
        self.pool, self.fault = pool, fault

    @asynccontextmanager
    async def acquire(self):
        async with self.pool.acquire() as connection:
            yield FaultConnection(connection, self.fault)


class FaultConnection:
    def __init__(self, connection, fault):
        self.connection, self.fault = connection, fault
        self.claimed = False

    def transaction(self):
        return FaultTransaction(self.connection.transaction(), self)

    async def fetchrow(self, *args):
        if self.fault.injected:
            await self.fault.allow_retry.wait()
        row = await self.connection.fetchrow(*args)
        self.claimed = row is not None
        if row is not None and not self.fault.injected:
            if self.fault.mode == "query_reply_lost":
                self.fault.injected = True
                self.fault.failed.set()
                raise OSError("test UPDATE response lost")
            if self.fault.mode == "registration_changed":
                self.fault.injected = True
                self.fault.on_claim()
                self.fault.failed.set()
        return row


class FaultTransaction:
    def __init__(self, transaction, connection):
        self.transaction, self.connection = transaction, connection

    async def __aenter__(self):
        return await self.transaction.__aenter__()

    async def __aexit__(self, kind, error, traceback):
        fault = self.connection.fault
        if (
            kind is None
            and self.connection.claimed
            and not fault.injected
            and fault.mode in {"commit_reply_lost", "commit_rolled_back"}
        ):
            failure = OSError("test COMMIT response lost")
            if fault.mode == "commit_rolled_back":
                await self.transaction.__aexit__(OSError, failure, None)
            else:
                await self.transaction.__aexit__(None, None, None)
            fault.injected = True
            fault.failed.set()
            raise failure
        return await self.transaction.__aexit__(kind, error, traceback)
