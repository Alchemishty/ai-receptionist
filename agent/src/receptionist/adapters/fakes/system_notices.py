"""A system-notice sink that records what was raised, for tests that build a `Directory`."""

from __future__ import annotations


class RecordingSystemNotices:
    def __init__(self) -> None:
        self.raised: list[tuple[str, str]] = []  # (key, text), in order
        self.ticks = 0

    def raise_once(self, key: str, text: str) -> None:
        self.raised.append((key, text))

    async def tick(self) -> None:
        self.ticks += 1
