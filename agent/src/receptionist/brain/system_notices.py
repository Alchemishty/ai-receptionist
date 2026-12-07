"""System notices (spec §7.5 kind `system`): pushed to the owner at once through the owner
channel, bounded by `owner_channel_call_ms`, and written to `owner_notices` on each `tick()`
until the write succeeds (triage Task 9; closes runtime design §15 C2)."""

from __future__ import annotations

import asyncio

import structlog

from receptionist.brain.ports.call_runtime import OwnerChannel
from receptionist.brain.ports.storage import NoticeStore
from receptionist.core.config import TimeoutConfig
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import NoticeKind

_log = structlog.get_logger()


class SystemNotices:
    """Implements `SystemNoticeSink`."""

    def __init__(
        self, notices: NoticeStore, owner_channel: OwnerChannel, timeouts: TimeoutConfig
    ) -> None:
        self._notices = notices
        self._owner_channel = owner_channel
        self._timeouts = timeouts
        self._raised: set[str] = set()
        self._unwritten: dict[str, str] = {}  # key → text, until the durable write succeeds
        self._pushes: set[asyncio.Task[None]] = set()

    def raise_once(self, key: str, text: str) -> None:
        if key in self._raised:
            return
        self._raised.add(key)
        self._unwritten[key] = text
        notice = OwnerNotice(key, NoticeKind.SYSTEM, text, None, (), None, ())
        task = asyncio.get_running_loop().create_task(self._push(notice))
        self._pushes.add(task)
        task.add_done_callback(self._pushes.discard)

    async def tick(self) -> None:
        for key, text in list(self._unwritten.items()):
            try:
                await self._notices.create_system(key, text)
            except Exception as error:  # Any store failure: retried on the next tick.
                _log.warning("system_notice_write_failed", key=key, error_type=type(error).__name__)
                continue
            del self._unwritten[key]

    async def flush_pushes(self) -> None:
        """Wait for pushes in flight (tests and shutdown)."""
        if self._pushes:
            await asyncio.gather(*self._pushes, return_exceptions=True)

    async def _push(self, notice: OwnerNotice) -> None:
        try:
            async with asyncio.timeout(self._timeouts.owner_channel_call_ms / 1000):
                await self._owner_channel.notify_system(notice)
        except Exception as error:  # A failed push: the durable notice still lists it.
            _log.warning(
                "system_notice_push_failed", key=notice.notice_key, error_type=type(error).__name__
            )
