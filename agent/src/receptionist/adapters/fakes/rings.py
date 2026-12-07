"""Atomic in-memory owner answer store for route and shared port-contract tests."""

from receptionist.brain.ports.live import RingAnswer, RingNotRinging, RingStatus


class InMemoryRingAnswerStore:
    def __init__(self) -> None:
        self.statuses: dict[str, RingStatus] = {}

    async def answer(self, ring_id: str, answer: RingAnswer) -> RingStatus:
        if ring_id not in self.statuses:
            raise KeyError(f"no ring with id {ring_id}")
        status = self.statuses[ring_id]
        if status is not RingStatus.RINGING:
            raise RingNotRinging(ring_id, status)
        result = RingStatus.ACCEPTED if answer is RingAnswer.ACCEPT else RingStatus.DECLINED
        self.statuses[ring_id] = result
        return result
