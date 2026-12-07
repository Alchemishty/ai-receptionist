"""The port for owner notices that aren't about a call (spec §7.5 `system`), such as a stale
directory: pushed at once, written durably until it sticks."""

from __future__ import annotations

from typing import Protocol


class SystemNoticeSink(Protocol):
    def raise_once(self, key: str, text: str) -> None:
        """Raise a system notice once per `key`: pushed to the owner now, written durably by
        `tick()`. Synchronous; never awaits."""
        ...

    async def tick(self) -> None:
        """Retry the durable writes still pending. Called on every directory refresh."""
        ...
