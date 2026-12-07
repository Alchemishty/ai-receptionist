"""Controllable in-memory browser change notifications, using the same bounded fanout."""

from collections.abc import AsyncGenerator

from receptionist.brain.ports.change_subscribers import ChangeSubscribers
from receptionist.brain.ports.live import ChangeEvent, Resync


class InMemoryChangeFeed:
    def __init__(self) -> None:
        self._subscribers = ChangeSubscribers()

    def subscribe(self) -> AsyncGenerator[ChangeEvent | Resync, None]:
        return self._subscribers.subscribe()

    def publish(self, event: ChangeEvent | Resync) -> None:
        self._subscribers.publish(event)

    def close(self) -> None:
        self._subscribers.close()
