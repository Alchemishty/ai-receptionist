"""Existing owner phone fake exercises the same async contract as the durable adapter."""

import pytest

from receptionist.adapters.fakes.call_runtime import FakeOwnerChannel
from tests.contracts.owner_channel_contract import CONTRACTS, ChannelHarness


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda item: item.__name__)
async def test_owner_channel_fake_meets_contract(contract) -> None:
    """Fails if fake owner behavior diverges from durable ring retry/cancel/answer semantics."""
    channel = FakeOwnerChannel()

    async def answer(ring_id):
        if channel.ringing_id == ring_id:
            channel.answer()

    async def card(ring_id):
        return channel.cards[-1] if channel.ringing_id == ring_id else None

    def unregister(ring_id):
        if channel.ringing_id == ring_id:
            channel.ringing_id = None

    await contract(ChannelHarness(channel, answer, card, unregister))
