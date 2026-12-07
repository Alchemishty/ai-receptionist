"""RingAnswerStore is atomic and distinguishes a missing ring from a closed ring."""

import asyncio

import pytest

from receptionist.brain.ports.live import RingAnswer, RingAnswerStore, RingNotRinging, RingStatus


async def contract_first_answer_wins(store: RingAnswerStore) -> None:
    """Fails if two tabs can both answer the same ringing ring."""
    outcomes = await asyncio.gather(
        store.answer("r1", RingAnswer.ACCEPT),
        store.answer("r1", RingAnswer.DECLINE),
        return_exceptions=True,
    )
    assert sum(isinstance(item, RingStatus) for item in outcomes) == 1
    assert sum(isinstance(item, RingNotRinging) for item in outcomes) == 1


async def contract_cancel_and_missing_are_distinct(store: RingAnswerStore) -> None:
    """Fails if a cancelled ring can be answered or a missing ring is confused with conflict."""
    with pytest.raises(RingNotRinging, match="ring cancelled is cancelled"):
        await store.answer("cancelled", RingAnswer.ACCEPT)
    with pytest.raises(KeyError, match="no ring with id missing"):
        await store.answer("missing", RingAnswer.DECLINE)


CONTRACTS = [contract_first_answer_wins, contract_cancel_and_missing_are_distinct]
