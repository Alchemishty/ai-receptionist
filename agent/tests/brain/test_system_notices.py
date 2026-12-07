from receptionist.adapters.fakes.call_runtime import FakeOwnerChannel
from receptionist.adapters.fakes.notices import InMemoryNoticeStore, TriageTables
from receptionist.brain.system_notices import SystemNotices
from receptionist.core.config import TimeoutConfig


class _FlakyNotices(InMemoryNoticeStore):
    """A notice store whose writes fail a set number of times."""

    def __init__(self, failures: int) -> None:
        super().__init__(TriageTables())
        self.failures = failures

    async def create_system(self, key: str, text: str) -> None:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("db down")
        await super().create_system(key, text)


async def test_system_notice_pushed_and_retried_until_written() -> None:
    """Fails if a system notice isn't pushed to the owner at once, or its durable write isn't
    retried on each tick until it sticks, or it's pushed or written more than once."""
    channel = FakeOwnerChannel()
    store = _FlakyNotices(failures=2)
    notices = SystemNotices(store, channel, TimeoutConfig())
    notices.raise_once("directory_stale:1", "Contacts couldn't refresh.")
    notices.raise_once("directory_stale:1", "Contacts couldn't refresh.")
    await notices.flush_pushes()
    assert [n.notice_key for n in channel.system_notices] == ["directory_stale:1"]
    await notices.tick()
    await notices.tick()
    assert await store.list_unseen() == ()
    await notices.tick()
    await notices.tick()
    assert [n.notice_id for n in await store.list_unseen()] == ["directory_stale:1"]


async def test_failed_push_still_written() -> None:
    """Fails if a push that fails stops the durable notice (the owner still sees it listed)."""
    channel = FakeOwnerChannel(mode="fail")
    store = _FlakyNotices(failures=0)
    notices = SystemNotices(store, channel, TimeoutConfig())
    notices.raise_once("k", "text")
    await notices.flush_pushes()
    await notices.tick()
    assert [n.notice_id for n in await store.list_unseen()] == ["k"]
