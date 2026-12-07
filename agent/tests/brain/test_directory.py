"""The directory snapshot: first load, change-driven reloads, staleness (runtime design §8)."""

import asyncio
import math
import time
from collections.abc import AsyncIterator

import pytest
import structlog

from receptionist.adapters.fakes.call_runtime import FakeClock
from receptionist.adapters.fakes.directory import InMemoryDirectorySource
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.system_notices import RecordingSystemNotices
from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.directory import Directory
from receptionist.brain.ports.storage import ContactImportRow
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import NumberE164
from tests.core.factories import OWNER

COALESCE_MS = 100
FAST = TimeoutConfig(snapshot_coalesce_ms=COALESCE_MS, snapshot_refresh_seconds=30)


async def _stores() -> InMemoryStores:
    stores = in_memory_stores()
    await stores.owner.save_profile(OWNER)
    return stores


async def _add_contact(stores: InMemoryStores, i: int) -> NumberE164:
    number = NumberE164(f"+91999002{i:04d}")
    await stores.contacts.upsert_contacts(
        [ContactImportRow(f"Person {i}", (number,), None, (), False, None)]
    )
    return number


async def _until(condition, timeout_seconds: float = 2.0) -> None:  # type: ignore[no-untyped-def]  # test helper over a zero-argument predicate
    async with asyncio.timeout(timeout_seconds):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
async def started() -> AsyncIterator[tuple[Directory, InMemoryDirectorySource, InMemoryStores]]:
    stores = await _stores()
    source = InMemoryDirectorySource(stores)
    directory = Directory(source, SystemClock(), FAST, RecordingSystemNotices())
    await directory.start()
    try:
        yield directory, source, stores
    finally:
        await directory.close()


async def test_start_fails_loudly_without_first_snapshot() -> None:
    """Fails if the worker becomes ready without a directory (owner): every call would be
    screened as an unknown caller, or crash on the first lookup. The error must name
    `DirectorySource`."""
    source = InMemoryDirectorySource(await _stores(), mode="fail")
    directory = Directory(source, SystemClock(), FAST, RecordingSystemNotices())
    with pytest.raises(RuntimeError, match="DirectorySource"):
        await directory.start()
    with pytest.raises(RuntimeError, match="start"):
        directory.current()


async def test_start_fails_loudly_without_owner_profile() -> None:
    """Fails if a directory with no owner profile starts, so the greeting would name a
    placeholder owner."""
    directory = Directory(
        InMemoryDirectorySource(in_memory_stores()), SystemClock(), FAST, RecordingSystemNotices()
    )
    with pytest.raises(RuntimeError, match=r"DirectorySource.*owner profile"):
        await directory.start()


async def test_change_reloads_snapshot(
    started: tuple[Directory, InMemoryDirectorySource, InMemoryStores],
) -> None:
    """Fails if an owner edit never reaches calls until the periodic refresh."""
    directory, source, stores = started
    number = await _add_contact(stores, 1)
    assert number not in directory.current().contacts_by_number
    source.notify()
    await _until(lambda: number in directory.current().contacts_by_number)


async def test_burst_and_change_during_reload(
    started: tuple[Directory, InMemoryDirectorySource, InMemoryStores],
) -> None:
    """Review Focus 4. Fails if a bulk import's thousand notifications cause a reload each
    (or only one, so a long import never refreshes), if the last change of a burst is lost,
    or if a change that lands during a reload is dropped instead of reloaded after it."""
    directory, source, stores = started
    loads_before = source.load_count
    began = time.monotonic()
    for i in range(1000):
        if i % 100 == 0:
            await _add_contact(stores, i)
        source.notify()
        await asyncio.sleep(0.001)
    elapsed_ms = (time.monotonic() - began) * 1000
    last = await _add_contact(stores, 1000)
    source.notify()
    await _until(lambda: last in directory.current().contacts_by_number)
    burst_loads = source.load_count - loads_before
    assert 2 <= burst_loads <= math.ceil(elapsed_ms / COALESCE_MS) + 1

    # A change during a reload: exactly one more reload after it, which sees the change.
    await asyncio.sleep(COALESCE_MS * 2 / 1000)  # let the rate limit expire
    loads_before = source.load_count
    source.hold()
    source.notify()
    await _until(lambda: source.waiting_loads == 1)
    during = await _add_contact(stores, 2000)
    source.notify()
    source.release()
    await _until(lambda: during in directory.current().contacts_by_number)
    await asyncio.sleep(COALESCE_MS * 3 / 1000)
    assert source.load_count - loads_before == 2


async def test_calls_between_reloads_use_previous_snapshot(
    started: tuple[Directory, InMemoryDirectorySource, InMemoryStores],
) -> None:
    """Fails if a lookup during a reload waits for it or sees a half-built snapshot; the
    previous snapshot must be served until the new one replaces it in one step."""
    directory, source, stores = started
    before = directory.current()
    source.hold()
    await _add_contact(stores, 1)
    source.notify()
    await _until(lambda: source.waiting_loads == 1)
    assert directory.current() is before
    source.release()
    await _until(lambda: directory.current() is not before)
    assert directory.current().version != before.version


async def test_stale_snapshot_still_served_and_flagged() -> None:
    """Fails if a failing database empties the directory (every caller unknown) instead of
    serving the last snapshot (owner), or if 300 s without a successful refresh goes
    unflagged and unlogged."""
    clock = FakeClock()
    source = InMemoryDirectorySource(await _stores())
    directory = Directory(source, clock, TimeoutConfig(), RecordingSystemNotices())
    await directory.start()
    try:
        before = directory.current()
        source.mode = "fail"
        clock.advance(299)
        assert not await directory.refresh_once()
        assert not directory.is_stale()
        with structlog.testing.capture_logs() as logs:
            clock.advance(2)
            assert not await directory.refresh_once()
            assert not await directory.refresh_once()
        assert directory.is_stale()
        assert directory.current() is before
        stale = [r for r in logs if r["event"] == "directory_stale"]
        assert len(stale) == 1 and stale[0]["log_level"] == "error"
        source.mode = "ok"
        assert await directory.refresh_once()
        assert not directory.is_stale()
        assert directory.current() is not before
    finally:
        await directory.close()


async def test_listener_down_flags_stale_and_recovers() -> None:
    """Fails if a lost change feed goes unnoticed (edits silently stop reaching calls until
    the periodic refresh), or if the directory stops listening for good after one loss."""
    source = InMemoryDirectorySource(await _stores())
    directory = Directory(source, SystemClock(), FAST, RecordingSystemNotices())
    await directory.start()
    try:
        await _until(lambda: source.listeners == 1)
        with structlog.testing.capture_logs() as logs:
            source.drop_listener()
            await _until(directory.is_stale)
        assert any(r["event"] == "directory_listener_down" for r in logs)
        await _until(lambda: not directory.is_stale())
        assert source.listeners == 1
    finally:
        await directory.close()


async def test_close_stops_reloading() -> None:
    """Fails if a closed directory keeps its listener and reload tasks running after the
    worker shuts down."""
    source = InMemoryDirectorySource(await _stores())
    directory = Directory(source, SystemClock(), FAST, RecordingSystemNotices())
    await directory.start()
    await _until(lambda: source.listeners == 1)
    await directory.close()
    loads = source.load_count
    source.notify()
    await asyncio.sleep(COALESCE_MS * 2 / 1000)
    assert source.load_count == loads and source.listeners == 0


async def test_stale_directory_one_notice_per_episode() -> None:
    """Fails if a stale directory raises no owner notice (runtime §15, C2), raises one per
    failed refresh, doesn't tick the durable write on refreshes, or doesn't raise a new one
    for a later stale episode."""
    clock = FakeClock()
    source = InMemoryDirectorySource(await _stores())
    sink = RecordingSystemNotices()
    directory = Directory(source, clock, TimeoutConfig(), sink)
    await directory.start()
    try:
        source.mode = "fail"
        clock.advance(301)
        assert not await directory.refresh_once()
        assert not await directory.refresh_once()
        assert len(sink.raised) == 1 and sink.raised[0][0].startswith("directory_stale:")
        assert sink.ticks == 2
        source.mode = "ok"
        assert await directory.refresh_once()  # the episode ends
        source.mode = "fail"
        clock.advance(301)
        assert not await directory.refresh_once()
        assert len(sink.raised) == 2 and sink.raised[0] != sink.raised[1]
    finally:
        await directory.close()
