"""Overflow must invalidate stale rows without discarding transport availability state."""

import asyncio

import pytest

from receptionist.brain.ports.change_subscribers import SUBSCRIBER_QUEUE_LIMIT, ChangeSubscribers
from receptionist.brain.ports.live import ChangeEvent, Resync


@pytest.mark.parametrize("reason", ["listener_disconnected", "listener_reconnected"])
async def test_full_queue_preserves_listener_lifecycle_resync(reason: str) -> None:
    """Fails if overflow hides database loss or recovery, leaving a tab's Live status false."""
    subscribers = ChangeSubscribers()
    subscription = subscribers.subscribe()
    read = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)
    change = ChangeEvent("calls", "UPDATE", "c1", "c1")
    subscribers.publish(change)
    assert await read == change
    for _ in range(SUBSCRIBER_QUEUE_LIMIT):
        subscribers.publish(change)
    subscribers.publish(Resync(reason))
    assert await anext(subscription) == Resync(reason)
    await subscription.aclose()


@pytest.mark.parametrize("latest_reason", ["listener_disconnected", "listener_reconnected"])
async def test_later_change_overflow_preserves_latest_queued_listener_state(
    latest_reason: str,
) -> None:
    """Fails if a backlog erases queued recovery, leaving the owner permanently reconnecting."""
    subscribers = ChangeSubscribers()
    subscription = subscribers.subscribe()
    read = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)
    change = ChangeEvent("calls", "UPDATE", "c1", "c1")
    subscribers.publish(change)
    assert await read == change
    previous = (
        "listener_disconnected"
        if latest_reason == "listener_reconnected"
        else "listener_reconnected"
    )
    subscribers.publish(Resync(previous))
    subscribers.publish(Resync(latest_reason))
    for _ in range(SUBSCRIBER_QUEUE_LIMIT - 1):
        subscribers.publish(change)
    assert await anext(subscription) == Resync(latest_reason)
    await subscription.aclose()


async def test_stop_ends_waiting_subscriptions_and_refuses_new_ones() -> None:
    """Fails if shutdown leaves SSE reads hanging or accepts a subscription that cannot update."""
    subscribers = ChangeSubscribers()
    subscription = subscribers.subscribe()
    read = asyncio.create_task(anext(subscription))
    await asyncio.sleep(0)
    subscribers.close()
    with pytest.raises(StopAsyncIteration):
        await read
    with pytest.raises(RuntimeError, match="change feed: cannot subscribe after stop"):
        await anext(subscribers.subscribe())
