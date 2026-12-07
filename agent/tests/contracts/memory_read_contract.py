"""The Rules & Memory reader: the same scenarios against the route double and Postgres.
Each contract takes a reader already holding `rule_views()`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from receptionist.brain.ports.memory_read import (
    ContactView,
    MemoryReader,
    NameTokenView,
    NumberMemoryView,
    OrgView,
    RuleView,
)
from receptionist.core.ids import CallId, ContactId, NumberE164, OrgId, RuleId
from receptionist.core.models import Resolution, RuleAction, RuleScope, RuleStatus

T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)


def _view(
    rule_id: str,
    scope: RuleScope,
    minutes: int,
    status: RuleStatus = RuleStatus.ACTIVE,
    **fields: object,
) -> RuleView:
    values: dict[str, object] = {
        "rule_id": RuleId(rule_id),
        "scope": scope,
        "target": f"target-{rule_id}",
        "action": RuleAction.TAKE_MESSAGE,
        "instruction": f"rule {rule_id}",
        "status": status,
        "source": "owner",
        "origin_call_id": None,
        "replaces": None,
        "replaced_by": None,
        "created_at": T0 + timedelta(minutes=minutes),
        "updated_at": T0 + timedelta(minutes=minutes),
    }
    values.update(fields)
    return RuleView(**values)  # type: ignore[arg-type]


def rule_views() -> tuple[RuleView, ...]:
    return (
        _view("word-1", RuleScope.WORD, 1, target="hdfc bank"),
        _view("num-old", RuleScope.NUMBER, 1, RuleStatus.DISABLED, replaced_by=RuleId("num-new")),
        _view("num-new", RuleScope.NUMBER, 3, origin_call_id=CallId("call-a")),
        _view("num-draft", RuleScope.NUMBER, 5, RuleStatus.PROPOSED, replaces=RuleId("num-new")),
        _view("word-2", RuleScope.WORD, 2, target="landlord", action=RuleAction.ALWAYS_RING),
        _view("contact-1", RuleScope.CONTACT, 4, RuleStatus.PROPOSED),
    )


async def contract_rules_ordered_by_scope_then_newest(reader: MemoryReader) -> None:
    """Fails if rules aren't grouped Contact, Number, Word with the newest first, or a
    status, origin call or replacement link is lost."""
    rules = await reader.rules()
    assert [r.rule_id for r in rules] == [
        "contact-1",
        "num-draft",
        "num-new",
        "num-old",
        "word-2",
        "word-1",
    ]
    by_id = {r.rule_id: r for r in rules}
    expected = {r.rule_id: r for r in rule_views()}
    assert by_id == expected


NOW = datetime.now(UTC)  # Postgres judges expiry by now(); the double by its clock


def org_views() -> tuple[OrgView, ...]:
    return (
        OrgView(
            OrgId("org-zeta"),
            "Zeta Corp",
            (),
            (),
            (),
            False,
        ),
        OrgView(
            OrgId("org-acme"),
            "Acme Finance",
            ("acme", "acme fin"),
            ("acme bank",),
            ("+919990000301",),
            True,
        ),
    )


def number_views() -> tuple[NumberMemoryView, ...]:
    return (
        NumberMemoryView(
            NumberE164("+919990000401"),
            3,
            NOW - timedelta(days=9),
            NOW - timedelta(days=2),
            ("Ravi",),
            "Acme Finance",
            Resolution.MESSAGE_SAVED,
            NOW + timedelta(days=1),  # an active grant
            NOW - timedelta(days=1),  # an expired hold
        ),
        NumberMemoryView(
            NumberE164("+919990000402"),
            1,
            NOW - timedelta(days=1),
            NOW - timedelta(hours=1),
            (),
            None,
            None,
            None,
            NOW + timedelta(hours=1),
        ),
    )


CONTACT_TOKENS = (  # (contact_id, position, token) rows of `contact_name_tokens`
    ("contact-verma", 0, "rahul"),
    ("contact-verma", 1, "verma"),
    ("contact-sharma", 0, "rahul"),
    ("contact-sharma", 1, "sharma"),
)


def contact_views() -> tuple[ContactView, ...]:
    return (
        ContactView(
            ContactId("contact-verma"),
            "rahul verma",
            (),
            ("+919990000102",),
            None,
            (),
            False,
            None,
            None,
            "Rahul Verma",  # from its tokens: "rahul" as stored, "verma" capitalised
        ),
        ContactView(
            ContactId("contact-sharma"),
            "Rahul Sharma",
            (),
            ("+919990000101", "+919990000111"),
            "cousin",
            ("family",),
            True,
            "call after 6",
            "Raahul",
            "Raahul",  # the override wins
        ),
    )


def token_views() -> tuple[NameTokenView, ...]:
    return (
        NameTokenView("zeta", False, None, "Zeta", "llm", 0),
        NameTokenView("rahul", True, "राहुल", "Rahul", "owner", 2),
    )


async def contract_orgs_with_aliases(reader: MemoryReader) -> None:
    """Fails if a company loses its aliases, rejected variants, linked numbers or the alias
    question setting."""
    assert await reader.orgs() == (org_views()[1], org_views()[0])


async def contract_expired_grant_and_hold_are_not_shown(reader: MemoryReader) -> None:
    """Fails if an expired forward grant or decline hold is shown as active, an active one is
    hidden, or the newest number isn't first."""
    numbers = await reader.number_memories(limit=10)
    assert [n.number_e164 for n in numbers] == ["+919990000402", "+919990000401"]
    recent, older = numbers
    assert (recent.forward_grant_expires_at, recent.decline_hold_expires_at is not None) == (
        None,
        True,
    )
    assert (older.forward_grant_expires_at is not None, older.decline_hold_expires_at) == (
        True,
        None,
    )
    assert [n.number_e164 for n in await reader.number_memories(limit=1)] == ["+919990000402"]
    with pytest.raises(ValueError, match="limit"):
        await reader.number_memories(limit=0)


async def contract_contacts_with_numbers_and_spoken_names(reader: MemoryReader) -> None:
    """Fails if a contact loses a number, a field, its override, or the name the call says."""
    assert await reader.contacts() == (contact_views()[1], contact_views()[0])


async def contract_name_tokens_count_their_contacts(reader: MemoryReader) -> None:
    """Fails if a token's forms are lost or its contact count is wrong (the page says how many
    contacts one fix changes)."""
    assert await reader.name_tokens() == (token_views()[1], token_views()[0])


CONTRACTS = (
    contract_rules_ordered_by_scope_then_newest,
    contract_orgs_with_aliases,
    contract_expired_grant_and_hold_are_not_shown,
    contract_contacts_with_numbers_and_spoken_names,
    contract_name_tokens_count_their_contacts,
)
