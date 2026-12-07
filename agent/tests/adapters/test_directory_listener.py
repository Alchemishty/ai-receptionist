import asyncio

from receptionist.adapters.postgres.directory import take_batch


async def test_drop_inside_a_batch_ends_the_connection() -> None:
    """Fails if a dropped LISTEN connection is missed when notifications arrived just before
    it: the feed would keep waiting on a dead connection and the directory would stop
    reloading on change, without ever being flagged stale."""
    feed: asyncio.Queue[bool] = asyncio.Queue()
    for item in (True, True, False, True):
        feed.put_nowait(item)
    assert not await take_batch(feed)
    assert feed.empty()


async def test_burst_of_changes_is_one_batch() -> None:
    """Fails if a burst of notifications is yielded one by one instead of once."""
    feed: asyncio.Queue[bool] = asyncio.Queue()
    for _ in range(5):
        feed.put_nowait(True)
    assert await take_batch(feed)
    assert feed.empty()
