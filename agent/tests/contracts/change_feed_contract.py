"""The fake and Postgres change feeds must deliver identical subscription behavior."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from receptionist.brain.ports.live import ChangeEvent, ChangeFeed, Resync

CHANGE = ChangeEvent("calls", "INSERT", "call-1", "call-1")
type Publish = Callable[[ChangeEvent], Awaitable[None]]


async def contract_broadcast_and_unsubscribe(feed: ChangeFeed, publish: Publish) -> None:
    """Fails if one subscriber steals changes from another or closing one stops the others."""
    first, second = feed.subscribe(), feed.subscribe()
    first_read, second_read = asyncio.create_task(anext(first)), asyncio.create_task(anext(second))
    await asyncio.sleep(0)
    try:
        await publish(CHANGE)
        assert await asyncio.wait_for(first_read, 2) == CHANGE
        assert await asyncio.wait_for(second_read, 2) == CHANGE
        await first.aclose()
        read = asyncio.create_task(anext(second))
        await publish(CHANGE)
        assert await asyncio.wait_for(read, 2) == CHANGE
    finally:
        await second.aclose()


async def contract_overflow_requires_resync(feed: ChangeFeed, publish: Publish) -> None:
    """Fails if a slow tab loses changes silently or retains an unbounded event backlog."""
    subscription = feed.subscribe()
    read = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)
    await publish(CHANGE)
    assert await asyncio.wait_for(read, 2) == CHANGE
    for index in range(1001):
        await publish(ChangeEvent("calls", "UPDATE", f"call-{index}", f"call-{index}"))
    assert await asyncio.wait_for(anext(subscription), 2) == Resync("subscriber_overflow")
    await subscription.aclose()
