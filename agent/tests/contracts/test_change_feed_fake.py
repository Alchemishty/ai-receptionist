"""In-memory ChangeFeed shares the production adapter's behavioral contracts."""

from receptionist.adapters.fakes.change_feed import InMemoryChangeFeed
from receptionist.brain.ports.live import ChangeEvent
from tests.contracts.change_feed_contract import (
    contract_broadcast_and_unsubscribe,
    contract_overflow_requires_resync,
)


async def test_fake_delivers_to_all_subscribers() -> None:
    """Fails if the fake diverges from the real feed on fanout or unsubscribe."""
    feed = InMemoryChangeFeed()

    async def publish(change: ChangeEvent) -> None:
        feed.publish(change)

    await contract_broadcast_and_unsubscribe(feed, publish)


async def test_fake_overflow_yields_resync() -> None:
    """Fails if fake tests conceal silent overflow in a slow browser tab."""
    feed = InMemoryChangeFeed()

    async def publish(change: ChangeEvent) -> None:
        feed.publish(change)

    await contract_overflow_requires_resync(feed, publish)
