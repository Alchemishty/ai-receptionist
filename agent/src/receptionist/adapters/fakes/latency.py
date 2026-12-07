"""In-memory TurnLatencySource for runtime tests."""

from collections.abc import Mapping


class InMemoryTurnLatencySource:
    def __init__(self) -> None:
        self._stages: dict[str, Mapping[str, int]] = {}
        self.taken: list[str] = []

    def record(self, utterance_id: str, stages: Mapping[str, int]) -> None:
        self._stages[utterance_id] = dict(stages)

    def take(self, utterance_id: str) -> Mapping[str, int]:
        self.taken.append(utterance_id)
        return self._stages.pop(utterance_id, {})
