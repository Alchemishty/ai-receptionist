"""StaticMemoryReader: an in-memory MemoryReader for the API route tests. It orders and
filters like the Postgres reader (checked by `memory_read_contract`)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

from receptionist.brain.ports.memory_read import (
    RULE_SCOPE_ORDER,
    ContactView,
    NameTokenView,
    NumberMemoryView,
    OrgView,
    RuleView,
    check_number_limit,
)


class StaticMemoryReader:
    def __init__(
        self,
        rules: Sequence[RuleView] = (),
        *,
        orgs: Sequence[OrgView] = (),
        numbers: Sequence[NumberMemoryView] = (),
        contacts: Sequence[ContactView] = (),
        tokens: Sequence[NameTokenView] = (),
        now: datetime | None = None,  # the clock expired grants and holds are judged by
    ) -> None:
        self._rules = tuple(rules)
        self._orgs = tuple(orgs)
        self._numbers = tuple(numbers)
        self._contacts = tuple(contacts)
        self._tokens = tuple(tokens)
        self._now = now

    async def rules(self) -> tuple[RuleView, ...]:
        by_time = sorted(self._rules, key=lambda r: r.rule_id)
        by_time.sort(key=lambda r: r.created_at, reverse=True)
        by_time.sort(key=lambda r: RULE_SCOPE_ORDER.index(r.scope))
        return tuple(by_time)

    async def orgs(self) -> tuple[OrgView, ...]:
        return tuple(sorted(self._orgs, key=lambda o: o.name.casefold()))

    async def number_memories(self, limit: int) -> tuple[NumberMemoryView, ...]:
        check_number_limit(limit)
        now = self._now or datetime.now(UTC)

        def active(at: datetime | None) -> datetime | None:
            return at if at is not None and at > now else None

        ordered = sorted(self._numbers, key=lambda n: n.number_e164)
        ordered.sort(key=lambda n: n.last_seen_at, reverse=True)
        return tuple(
            replace(
                n,
                forward_grant_expires_at=active(n.forward_grant_expires_at),
                decline_hold_expires_at=active(n.decline_hold_expires_at),
            )
            for n in ordered[:limit]
        )

    async def contacts(self) -> tuple[ContactView, ...]:
        return tuple(sorted(self._contacts, key=lambda c: (c.display_name.lower(), c.contact_id)))

    async def name_tokens(self) -> tuple[NameTokenView, ...]:
        return tuple(sorted(self._tokens, key=lambda t: t.token))
