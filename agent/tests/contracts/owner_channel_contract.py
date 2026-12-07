"""Behavior shared by the existing fake owner phone and durable Postgres channel."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from receptionist.brain.ports.call_runtime import OwnerChannel
from receptionist.core.call.commands import HandoffCard
from receptionist.core.call.events import Event, OwnerAnswered
from receptionist.core.ids import CallId

CARD = HandoffCard("Rahul", "+919990000101", "number_match", "catch up", ())


@dataclass
class ChannelHarness:
    channel: OwnerChannel
    answer: Callable[[str], Awaitable[None]]
    card: Callable[[str], Awaitable[HandoffCard | None]]
    unregister: Callable[[str], None]


async def contract_retry_updates_one_card(harness: ChannelHarness) -> None:
    """Fails if retrying a ring creates a second active card or loses its updated purpose."""
    harness.channel.bind(lambda event: None)
    await harness.channel.ring(CallId("c1"), "r1", 1, CARD)
    updated = replace(CARD, purpose_line="revised purpose")
    await harness.channel.ring(CallId("c1"), "r1", 2, updated)
    assert await harness.card("r1") == updated


async def contract_cancel_prevents_answer(harness: ChannelHarness) -> None:
    """Fails if a cancelled ring remains actionable or submits an owner answer."""
    events: list[Event] = []
    harness.channel.bind(events.append)
    await harness.channel.ring(CallId("c1"), "r1", 1, CARD)
    await harness.channel.cancel(CallId("c1"), "r1")
    await harness.answer("r1")
    await asyncio.sleep(0.03)
    assert events == []
    assert await harness.card("r1") is None


async def contract_answer_delivered_once(harness: ChannelHarness) -> None:
    """Fails if retries or repeated taps send duplicate answers to the bound actor."""
    events: list[Event] = []
    harness.channel.bind(events.append)
    await harness.channel.ring(CallId("c1"), "r1", 1, CARD)
    await harness.answer("r1")
    async with asyncio.timeout(2):
        while not events:
            await asyncio.sleep(0.005)
    await harness.answer("r1")
    await asyncio.sleep(0.03)
    assert events == [OwnerAnswered("r1")]


async def contract_unregistered_answer_ignored(harness: ChannelHarness) -> None:
    """Fails if an answer owned by another/no actor reaches this process's sink."""
    events: list[Event] = []
    harness.channel.bind(events.append)
    await harness.channel.ring(CallId("c1"), "r1", 1, CARD)
    harness.unregister("r1")
    await harness.answer("r1")
    await asyncio.sleep(0.03)
    assert events == []


CONTRACTS = [
    contract_retry_updates_one_card,
    contract_cancel_prevents_answer,
    contract_answer_delivered_once,
    contract_unregistered_answer_ignored,
]
