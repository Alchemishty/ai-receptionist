"""Builds the caller file at ring time (runtime design §8): the directory snapshot in memory,
plus the number facts read under their own budget. Nothing else is awaited."""

from __future__ import annotations

import asyncio

import structlog

from receptionist.brain.directory import Directory
from receptionist.brain.ports.directory import DirectorySnapshot
from receptionist.brain.ports.storage import NumberMemoryStore
from receptionist.brain.ports.tracing import Span, Tracer
from receptionist.core.config import TimeoutConfig
from receptionist.core.identity.name_index import romanised_keyterm
from receptionist.core.ids import NumberE164
from receptionist.core.models import CallerFile, NumberMemory
from receptionist.core.phone import Parsed, normalize_number

BRAND_KEYTERMS = (
    "Zomato",
    "Swiggy",
    "Blinkit",
    "Zepto",
    "Amazon",
    "Flipkart",
    "Delhivery",
    "Blue Dart",
    "Dunzo",
    "BigBasket",
)
MAX_KEYTERMS = 100
_MEMORY = "memory"
_log = structlog.get_logger()


class ContextService:
    def __init__(
        self,
        directory: Directory,
        memory: NumberMemoryStore,
        timeouts: TimeoutConfig,
        tracer: Tracer,
    ) -> None:
        self._directory = directory
        self._memory = memory
        self._timeouts = timeouts
        self._tracer = tracer

    async def build_caller_file(self, raw_number: str) -> CallerFile:
        normalized = normalize_number(raw_number)
        number = NumberE164(normalized.number_e164) if isinstance(normalized, Parsed) else None
        snapshot = self._directory.current()
        async with self._tracer.span("context.build", is_number_parsed=number is not None) as span:
            memory, missing = await self._number_facts(number, span)
            caller_file = _caller_file(snapshot, raw_number, number, memory, missing)
            span.set(
                is_known_contact=caller_file.contact is not None,
                is_blocked=caller_file.is_blocked,
                snapshot_version=snapshot.version,
                missing=",".join(sorted(missing)),
            )
            return caller_file

    async def _number_facts(
        self, number: NumberE164 | None, span: Span
    ) -> tuple[NumberMemory | None, frozenset[str]]:
        """The number's memory within `number_facts_ms`; late or failed, it's marked missing."""
        if number is None:
            return None, frozenset()
        budget_ms = self._timeouts.number_facts_ms
        try:
            async with asyncio.timeout(budget_ms / 1000):
                return await self._memory.get(number), frozenset()
        except TimeoutError:
            span.error(f"number memory read exceeded {budget_ms} ms")
            # Decision 12: the grant and hold can't be seen; watch how often this happens.
            _log.warning(
                "number_facts_missing", fact=_MEMORY, reason="timeout", elapsed_ms=budget_ms
            )
        except Exception as error:  # Any read failure: continue without the memory.
            span.error(f"number memory read failed: {type(error).__name__}")
            _log.warning(
                "number_facts_missing",
                fact=_MEMORY,
                reason="error",
                error_type=type(error).__name__,
            )
        return None, frozenset({_MEMORY})


def _caller_file(
    snapshot: DirectorySnapshot,
    raw_number: str,
    number: NumberE164 | None,
    memory: NumberMemory | None,
    missing: frozenset[str],
) -> CallerFile:
    owner = snapshot.owner
    contact = snapshot.contacts_by_number.get(number) if number else None
    rule_set = snapshot.rules_for(number, contact.contact_id if contact else None)
    keyterms = [
        romanised_keyterm(term, snapshot.names)
        for term in (
            owner.spoken_name,
            *([contact.display_name] if contact else []),
            *BRAND_KEYTERMS,
            *snapshot.keyterms,
        )
    ]
    return CallerFile(
        number_e164=number,
        raw_number=raw_number,
        contact=contact,
        memory=memory,
        number_rules=rule_set.number_rules,
        contact_rules=rule_set.contact_rules,
        word_rules=rule_set.word_rules,
        owner=owner,
        is_blocked=number is not None and number in snapshot.blocked_numbers,
        keyterms=tuple(dict.fromkeys(keyterms))[:MAX_KEYTERMS],
        is_degraded=bool(missing),
        snapshot_version=snapshot.version,
        missing=missing,
        family_names=family_names(snapshot),
    )


MAX_FAMILY_NAMES = 20
"""Bounds the screener's family list, so a large address book can't bloat every turn."""


def family_names(snapshot: DirectorySnapshot) -> tuple[str, ...]:
    """Saved contacts tagged family, as "Name (relationship)", sorted by name: the people a
    caller may legitimately ask for on the owner's phone."""
    found = sorted(
        (
            f"{c.display_name} ({c.relationship})" if c.relationship else c.display_name
            for c in snapshot.contacts_by_id.values()
            if any(tag.casefold() == "family" for tag in c.tags)
        ),
        key=str.casefold,
    )
    return tuple(found[:MAX_FAMILY_NAMES])
