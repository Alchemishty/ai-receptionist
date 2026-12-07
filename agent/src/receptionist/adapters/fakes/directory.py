"""In-memory DirectorySource over the in-memory stores, with fault modes and a change feed
the test drives (`notify`, `drop_listener`). Same contract as the Postgres source."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Literal

from receptionist.adapters.fakes.call_runtime import FakeAdapterError
from receptionist.adapters.fakes.storage import InMemoryStores
from receptionist.brain.ports.directory import (
    SNAPSHOT_KEYTERM_LIMIT,
    DirectorySnapshot,
    RuleIndex,
)
from receptionist.core.identity.name_index import build_name_index
from receptionist.core.orgs import build_org_index

type SourceMode = Literal["ok", "fail", "hang"]


class InMemoryDirectorySource:
    def __init__(self, stores: InMemoryStores, mode: SourceMode = "ok") -> None:
        self._stores = stores
        self.mode: SourceMode = mode
        self.load_count = 0  # loads started, in every mode
        self.waiting_loads = 0  # loads held by `hold()`
        self.listeners = 0  # open `changes()` iterators
        self._versions = itertools.count(1)
        self._released = asyncio.Event()
        self._released.set()
        self._feeds: list[asyncio.Queue[bool]] = []  # True: a change; False: the feed is lost

    # --- test controls ----------------------------------------------------------------

    def notify(self) -> None:
        """A change was committed (the Postgres trigger's NOTIFY)."""
        for feed in self._feeds:
            feed.put_nowait(True)

    def drop_listener(self) -> None:
        """Lose every open change feed, as a dropped LISTEN connection does."""
        for feed in self._feeds:
            feed.put_nowait(False)

    def hold(self) -> None:
        """Make loads wait, after reading the data, until `release()`."""
        self._released.clear()

    def release(self) -> None:
        self._released.set()

    # --- DirectorySource --------------------------------------------------------------

    async def load(self) -> DirectorySnapshot:
        self.load_count += 1
        if self.mode == "fail":
            raise FakeAdapterError("load: fake directory source in fail mode")
        if self.mode == "hang":
            await asyncio.Event().wait()
        snapshot = await self._read()
        self.waiting_loads += 1
        try:
            await self._released.wait()
        finally:
            self.waiting_loads -= 1
        return snapshot

    async def _read(self) -> DirectorySnapshot:
        stores = self._stores
        owner = await stores.owner.get_profile()
        contacts = stores.contacts.all_contacts()
        return DirectorySnapshot(
            owner=owner,
            contacts_by_number=stores.contacts.contacts_by_number(),
            rules=RuleIndex.of(stores.rules.all_rules()),
            blocked_numbers=stores.blocks.numbers(),
            keyterms=tuple(await stores.contacts.keyterms(SNAPSHOT_KEYTERM_LIMIT)),
            version=f"fake-{next(self._versions)}",
            loaded_at=datetime.now(UTC),
            names=build_name_index(
                stores.contacts.name_token_rows(), stores.contacts.contact_token_rows(), contacts
            ),
            contacts_by_id={c.contact_id: c for c in contacts},
            org_index=build_org_index(await stores.orgs.all()),
        )

    async def changes(self) -> AsyncIterator[None]:
        feed: asyncio.Queue[bool] = asyncio.Queue()
        self._feeds.append(feed)
        self.listeners += 1
        try:
            yield  # connected: changes may have been missed
            while await feed.get():
                while not feed.empty():  # one yield per batch
                    if not feed.get_nowait():
                        raise FakeAdapterError("changes: fake change feed dropped")
                yield
            raise FakeAdapterError("changes: fake change feed dropped")
        finally:
            self.listeners -= 1
            self._feeds.remove(feed)
