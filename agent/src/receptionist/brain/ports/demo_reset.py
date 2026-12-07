"""Reset to demo (web design §5.8): one transaction clears every call, rule, memory and
contact and the owner profile, then writes the demo contacts, so the app returns to onboarding
(redesign spec §8.3). It refuses while a call is live."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from receptionist.brain.ports.storage import ContactImportRow, ContactWriteResult

LIVE_CALL_WINDOW_MINUTES = 30  # an unfinished call older than this crashed; it doesn't block


class CallLive(Exception):
    """A call is in progress; nothing was cleared. The message says which and since when."""


class DemoReset(Protocol):
    async def reset(self, contacts: Sequence[ContactImportRow]) -> ContactWriteResult:
        """In one transaction: refuse with `CallLive` when any call capacity slot is held (a
        pending voice ticket or a claimed call; a lapsed ticket doesn't count) or any call is
        unfinished and started within `LIVE_CALL_WINDOW_MINUTES` (checked before anything is
        deleted, with new reservations and calls held off until commit; the slots themselves
        are kept); clear calls and everything hanging off them, notices, rings,
        reviews, rules, number memory, companies, contacts, labels, spans and LLM calls; keep
        name tokens, pronunciation entries, jobs other than post-call, the worker heartbeat
        and the migrations; delete the owner profile; then import `contacts`."""
        ...
