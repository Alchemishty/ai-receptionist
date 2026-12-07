"""Bounded fanout shared by ChangeFeed implementations: slow tabs must resync."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass

from receptionist.brain.ports.live import ChangeEvent, Resync

SUBSCRIBER_QUEUE_LIMIT = 1000


@dataclass(frozen=True)
class _Closed:
    pass


type _Item = ChangeEvent | Resync | _Closed


class ChangeSubscribers:
    def __init__(self) -> None:
        self._queues: set[asyncio.Queue[_Item]] = set()
        self._is_closed = False
        self._listener_status: Resync | None = None

    async def subscribe(
        self, initial: Resync | None = None
    ) -> AsyncGenerator[ChangeEvent | Resync, None]:
        if self._is_closed:
            raise RuntimeError("change feed: cannot subscribe after stop")
        queue: asyncio.Queue[_Item] = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_LIMIT)
        self._queues.add(queue)
        if initial is not None:
            queue.put_nowait(initial)
        try:
            while True:
                item = await queue.get()
                if isinstance(item, _Closed):
                    return
                yield item
        finally:
            self._queues.discard(queue)

    def publish(self, event: ChangeEvent | Resync) -> None:
        if isinstance(event, Resync) and event.reason in {
            "listener_disconnected",
            "listener_reconnected",
        }:
            self._listener_status = event
        for queue in self._queues:
            if queue.full():
                self._clear(queue)
                # Keep the latest listener state even if later changes overflow it away.
                resync = event if isinstance(event, Resync) else Resync("subscriber_overflow")
                queue.put_nowait(self._listener_status or resync)
            else:
                queue.put_nowait(event)

    def close(self) -> None:
        self._is_closed = True
        for queue in self._queues:
            self._clear(queue)
            queue.put_nowait(_Closed())

    @staticmethod
    def _clear(queue: asyncio.Queue[_Item]) -> None:
        while not queue.empty():
            queue.get_nowait()
