"""Serves the owner's directory snapshot to calls and keeps it fresh (runtime design §8).

A lookup (`current()`) never waits: it returns the last snapshot that loaded. Reloads come
from the source's change feed, rate limited to one per `snapshot_coalesce_ms` with leading
and trailing edges (a change during a reload or the pause after it triggers one more), and
from a full reload every `snapshot_refresh_seconds`. A failed reload keeps the old snapshot.
"""

from __future__ import annotations

import asyncio

import structlog

from receptionist.brain.ports.call_runtime import Clock
from receptionist.brain.ports.directory import DirectorySnapshot, DirectorySource
from receptionist.brain.ports.system_notices import SystemNoticeSink
from receptionist.core.config import TimeoutConfig

_log = structlog.get_logger()


class Directory:
    def __init__(
        self,
        source: DirectorySource,
        clock: Clock,
        timeouts: TimeoutConfig,
        system_notices: SystemNoticeSink,
    ) -> None:
        self._source = source
        self._clock = clock
        self._timeouts = timeouts
        self._system_notices = system_notices
        self._snapshot: DirectorySnapshot | None = None
        self._last_loaded_seconds = 0.0  # monotonic time of the last successful load
        self._is_listener_down = False
        self._is_stale_logged = False
        self._dirty = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        """Load the first snapshot, then start listening. The worker isn't ready without it:
        raises RuntimeError naming the source (owner)."""
        try:
            snapshot = await self._load()
        except Exception as error:
            raise RuntimeError(
                f"DirectorySource: the first directory snapshot didn't load "
                f"({type(error).__name__}: {error}); calls can't be screened without it"
            ) from error
        self._replace(snapshot)
        self._tasks = [
            asyncio.create_task(self._listen(), name="directory-listen"),
            asyncio.create_task(self._reload_on_change(), name="directory-reload"),
            asyncio.create_task(self._refresh_periodically(), name="directory-refresh"),
        ]

    def current(self) -> DirectorySnapshot:
        if self._snapshot is None:
            raise RuntimeError("Directory.current() before start(): no snapshot has loaded yet")
        return self._snapshot

    def is_stale(self) -> bool:
        """No successful reload for `snapshot_stale_alert_seconds`, or the change feed is down."""
        age_seconds = self._clock.monotonic_seconds() - self._last_loaded_seconds
        return self._is_listener_down or age_seconds > self._timeouts.snapshot_stale_alert_seconds

    async def refresh_once(self) -> bool:
        """Reload now. False (old snapshot kept, failure logged) if the load fails."""
        await self._system_notices.tick()  # retry a stale notice's durable write
        try:
            snapshot = await self._load()
        except Exception as error:  # Any source failure: keep serving the last snapshot.
            _log.warning("directory_refresh_failed", error_type=type(error).__name__)
            self._check_stale()
            return False
        self._replace(snapshot)
        return True

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def _load(self) -> DirectorySnapshot:
        async with asyncio.timeout(self._timeouts.snapshot_refresh_seconds):
            return await self._source.load()

    def _replace(self, snapshot: DirectorySnapshot) -> None:
        self._snapshot = snapshot  # one step: a lookup sees the old snapshot or the new one
        self._last_loaded_seconds = self._clock.monotonic_seconds()
        _log.info("directory_loaded", snapshot_version=snapshot.version)
        self._check_stale()

    def _check_stale(self) -> None:
        """Log `directory_stale`, and raise one system notice, once per stale episode; the
        episode ends on a successful reload (triage Task 9)."""
        if not self.is_stale():
            self._is_stale_logged = False
        elif not self._is_stale_logged:
            self._is_stale_logged = True
            started = self._clock.now().isoformat()
            self._system_notices.raise_once(
                f"directory_stale:{started}",
                "Your contacts and rules couldn't be refreshed; calls use the last copy.",
            )
            _log.error(
                "directory_stale",
                seconds_since_load=round(
                    self._clock.monotonic_seconds() - self._last_loaded_seconds, 1
                ),
                is_listener_down=self._is_listener_down,
            )

    async def _listen(self) -> None:
        """Mark the snapshot dirty on every change. A lost feed is retried every
        `snapshot_coalesce_ms` until it's back; meanwhile the directory is stale."""
        while True:
            try:
                async for _ in self._source.changes():
                    if self._is_listener_down:
                        self._is_listener_down = False
                        _log.info("directory_listener_restored")
                        self._check_stale()
                    self._dirty.set()
                raise RuntimeError("the change feed ended")
            except Exception as error:  # Any feed failure: retry; the old snapshot stays.
                if not self._is_listener_down:
                    self._is_listener_down = True
                    _log.error("directory_listener_down", error_type=type(error).__name__)
                    self._check_stale()
            await asyncio.sleep(self._timeouts.snapshot_coalesce_ms / 1000)

    async def _reload_on_change(self) -> None:
        while True:
            await self._dirty.wait()
            self._dirty.clear()
            await self.refresh_once()
            await asyncio.sleep(self._timeouts.snapshot_coalesce_ms / 1000)

    async def _refresh_periodically(self) -> None:
        while True:
            await asyncio.sleep(self._timeouts.snapshot_refresh_seconds)
            self._dirty.set()
