"""The Rules & Memory page's read port (web design §5.7): everything the receptionist knows
or learned, each item with the call it came from. Read DTOs only; no logic."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from receptionist.brain.ports.read_model import MAX_LIST_LIMIT
from receptionist.core.ids import CallId, ContactId, NumberE164, OrgId, RuleId
from receptionist.core.models import Resolution, RuleAction, RuleScope, RuleStatus

RULE_SCOPE_ORDER = (RuleScope.CONTACT, RuleScope.NUMBER, RuleScope.WORD)


@dataclass(frozen=True)
class RuleView:
    rule_id: RuleId
    scope: RuleScope
    target: str
    action: RuleAction
    instruction: str
    status: RuleStatus
    source: str
    origin_call_id: CallId | None
    replaces: RuleId | None  # set while this is a pending (or discarded) replacement
    replaced_by: RuleId | None  # the rule that replaced this one
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class OrgView:
    org_id: OrgId
    name: str
    aliases: tuple[str, ...]  # confirmed by the owner, sorted
    rejected_aliases: tuple[str, ...]  # stored by key, sorted
    linked_numbers: tuple[str, ...]  # learned by post-call; shown, never a rule
    alias_questions_enabled: bool


@dataclass(frozen=True)
class NumberMemoryView:
    number_e164: NumberE164
    call_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    identity_claims: tuple[str, ...]
    org_name: str | None
    last_resolution: Resolution | None
    forward_grant_expires_at: datetime | None  # only while still in the future
    decline_hold_expires_at: datetime | None  # only while still in the future


@dataclass(frozen=True)
class ContactView:
    contact_id: ContactId
    display_name: str
    aliases: tuple[str, ...]
    numbers_e164: tuple[str, ...]  # sorted
    relationship: str | None
    tags: tuple[str, ...]
    is_vip: bool
    notes: str | None
    spoken_form_override: str | None
    spoken_name: str  # how the call says it: the override, else its tokens, else the name


@dataclass(frozen=True)
class NameTokenView:
    token: str
    is_name: bool
    devanagari: str | None
    spoken_form: str
    source: str
    contact_count: int  # contacts whose name uses this token


class MemoryReader(Protocol):
    async def rules(self) -> tuple[RuleView, ...]:
        """Every rule in every status, by scope (`RULE_SCOPE_ORDER`), then `created_at DESC`,
        then `rule_id`."""
        ...

    async def orgs(self) -> tuple[OrgView, ...]:
        """Every company, by name key."""
        ...

    async def number_memories(self, limit: int) -> tuple[NumberMemoryView, ...]:
        """Remembered numbers, newest `last_seen_at` first (then number), at most `limit`
        (1..MAX_LIST_LIMIT); an expired grant or hold reads as None."""
        ...

    async def contacts(self) -> tuple[ContactView, ...]:
        """Every contact, by display name (case-insensitive), then id."""
        ...

    async def name_tokens(self) -> tuple[NameTokenView, ...]:
        """Every name token, by token."""
        ...


def check_number_limit(limit: int) -> None:
    """Shared input check for `MemoryReader.number_memories` implementations."""
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValueError(f"limit: expected 1..{MAX_LIST_LIMIT}, got {limit}")
