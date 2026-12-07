"""The in-memory ring-answer store must meet the durable adapter's contract."""

import pytest

from receptionist.adapters.fakes.rings import InMemoryRingAnswerStore
from receptionist.brain.ports.live import RingStatus
from tests.contracts.ring_answers_contract import CONTRACTS


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda item: item.__name__)
async def test_fake_ring_answers_meet_contract(contract) -> None:
    """Fails if route tests accept double answers or confuse missing and cancelled rings."""
    store = InMemoryRingAnswerStore()
    store.statuses.update(r1=RingStatus.RINGING, cancelled=RingStatus.CANCELLED)
    await contract(store)
