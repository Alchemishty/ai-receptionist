"""The owner's directory at ring time: one in-memory snapshot, reloaded on change (runtime
design §8). `DirectorySource` loads it and reports changes; `brain/directory.py` serves it."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from receptionist.brain.ports.storage import RuleSet
from receptionist.core.identity.name_index import NameIndex
from receptionist.core.ids import ContactId, NumberE164
from receptionist.core.models import Contact, OwnerProfile, Rule, RuleScope, RuleStatus
from receptionist.core.orgs import OrgIndex

SNAPSHOT_KEYTERM_LIMIT = 100
"""Contact names kept for speech-to-text hints: VIPs first, then by call frequency."""


@dataclass(frozen=True)
class RuleIndex:
    """Active rules by target, each list in the stores' order (oldest first)."""

    by_number: Mapping[str, tuple[Rule, ...]]
    by_contact: Mapping[str, tuple[Rule, ...]]
    word_rules: tuple[Rule, ...]

    @classmethod
    def of(cls, rules: Iterable[Rule]) -> RuleIndex:
        """Index the active rules; proposed and disabled rules never apply to a call."""
        by_number: dict[str, list[Rule]] = {}
        by_contact: dict[str, list[Rule]] = {}
        words: list[Rule] = []
        for rule in rules:
            if rule.status is not RuleStatus.ACTIVE:
                continue
            match rule.scope:
                case RuleScope.NUMBER:
                    by_number.setdefault(rule.target, []).append(rule)
                case RuleScope.CONTACT:
                    by_contact.setdefault(rule.target, []).append(rule)
                case RuleScope.WORD:
                    words.append(rule)
        return cls(
            {key: tuple(found) for key, found in by_number.items()},
            {key: tuple(found) for key, found in by_contact.items()},
            tuple(words),
        )


@dataclass(frozen=True)
class DirectorySnapshot:
    owner: OwnerProfile
    contacts_by_number: Mapping[NumberE164, Contact]
    rules: RuleIndex
    blocked_numbers: frozenset[NumberE164]
    """The owner's manual blocks: never answered, above every rule."""
    keyterms: tuple[str, ...]
    version: str
    loaded_at: datetime
    names: NameIndex
    """Name tokens and every contact's tokens, for candidate search (identity design §3.2)."""
    contacts_by_id: Mapping[ContactId, Contact]
    """Every contact, numberless ones too; scoring and adjudication read details here."""
    org_index: OrgIndex
    """Saved companies by name and alias key, for canonical claims (identity design §3.3)."""

    def rules_for(self, number_e164: NumberE164 | None, contact_id: ContactId | None) -> RuleSet:
        return RuleSet(
            self.rules.by_number.get(number_e164, ()) if number_e164 else (),
            self.rules.by_contact.get(contact_id, ()) if contact_id else (),
            self.rules.word_rules,
        )


class DirectorySource(Protocol):
    async def load(self) -> DirectorySnapshot:
        """The whole directory, read consistently (one transaction). Raises `LookupError`
        when no owner profile is saved."""
        ...

    def changes(self) -> AsyncIterator[None]:
        """Yields once on (re)connecting, since changes may have been missed, then once per
        batch of changes. Raises when the change feed is lost and can't be restored."""
        ...
