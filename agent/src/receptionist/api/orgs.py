"""Company actions as the API's routes see them: alias suggestions and confirmations.

`OrgService` suggests aliases with a chat model, and the API starts without one, so it is
built on first use (`LazyOrgs`); a failed build is `OrgsUnavailable` naming the cause and the
next request tries again. Company creation, rejected variants and the alias-question switch
need no model and go straight to the `OrgStore`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

from receptionist.brain.orgs import OrgService
from receptionist.core.ids import OrgId


class OrgsUnavailable(Exception):
    """The company service couldn't be built (no chat model): routes answer 503."""


class OrgActions(Protocol):
    async def suggest(self, name: str) -> tuple[str, ...]: ...
    async def confirm_alias(self, org_id: OrgId, alias: str) -> None: ...


class LazyOrgs:
    """An `OrgActions` that builds its `OrgService` on first use and keeps it."""

    def __init__(self, build: Callable[[], Awaitable[OrgService]]) -> None:
        self._build = build
        self._lock = asyncio.Lock()
        self._service: OrgService | None = None

    async def suggest(self, name: str) -> tuple[str, ...]:
        return await (await self._started()).suggest(name)

    async def confirm_alias(self, org_id: OrgId, alias: str) -> None:
        await (await self._started()).confirm_alias(org_id, alias)

    async def _started(self) -> OrgService:
        async with self._lock:
            if self._service is None:
                try:
                    self._service = await self._build()
                except Exception as error:  # a missing key or bad model config; retried later
                    raise OrgsUnavailable(
                        f"company suggestions need a chat model: {type(error).__name__}: {error}"
                    ) from error
            return self._service
