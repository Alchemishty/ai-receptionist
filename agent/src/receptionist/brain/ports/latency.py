"""Optional, synchronous per-utterance timing read for the call's agent turn record."""

from collections.abc import Mapping
from typing import Protocol


class TurnLatencySource(Protocol):
    def take(self, utterance_id: str) -> Mapping[str, int]:
        """Return and forget stages for this utterance; empty if none were measured."""
        ...
