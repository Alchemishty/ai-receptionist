"""Onboarding's brain pieces: the greeting preview and the demo seed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from receptionist.adapters.fakes.storage import InMemoryDemoReset, InMemoryStores, in_memory_stores
from receptionist.brain.onboarding import (
    apply_demo_owner,
    demo_seed,
    greeting_preview,
    reset_to_demo,
)
from receptionist.core.greeting import greeting
from receptionist.core.ids import ContactId
from receptionist.core.models import (
    CallerFile,
    Contact,
    OwnerMode,
    OwnerProfile,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.triage.grant import CallbackGreeting

OWNER = OwnerProfile(
    "Asha Rao", "Aasha Rao", "she", "her", "Asha's assistant", OwnerMode.NORMAL, ""
)


def _call_file(contact: Contact | None) -> CallerFile:
    return CallerFile(None, "", contact, None, (), (), (), OWNER, False, ())


def test_greeting_preview_matches_call_greeting() -> None:
    """Fails if the onboarding preview drifts from what a call actually says, for an unknown
    caller or a saved contact (in English and Hindi)."""
    rahul = Contact(ContactId("c1"), "Rahul Sharma", (), "Rahul Sharma", None, (), False, None)
    for language in ("en", "hi"):
        assert greeting_preview(OWNER, None, language).removeprefix("Hello? ") == greeting(
            _call_file(None), CallbackGreeting.NONE, language
        )
        assert greeting_preview(OWNER, "Rahul Sharma", language).removeprefix(
            "Hello? "
        ) == greeting(_call_file(rahul), CallbackGreeting.NONE, language)
    assert greeting_preview(OWNER, "  ") == greeting_preview(OWNER, None)
    assert "Rahul" not in greeting_preview(OWNER, "Rahul Sharma")


def test_demo_seed_is_aditya_with_fifty_contacts() -> None:
    """Fails if the demo seed drifts from the redesign's owner (Aditya, he/him) or its 50
    contacts saved the way a phone saves them: no relationship column, no VIP preset."""
    setup = demo_seed()
    assert setup.owner.display_name == "Aditya Kulkarni"
    assert setup.owner.spoken_name == "Aaditya Kulkarni"
    assert (setup.owner.pronoun_subject, setup.owner.pronoun_object) == ("he", "him")
    assert setup.owner.delivery_faq
    assert len(setup.contacts.rows) == 50
    assert not any(row.is_vip for row in setup.contacts.rows)
    assert all(row.relationship in ("", None) for row in setup.contacts.rows)


def test_demo_seed_vips_and_rule_targets_are_saved_contacts() -> None:
    """Fails if Use the demo owner would star, or write a rule for, a contact that isn't in
    the demo list."""
    setup = demo_seed()
    names = {row.display_name for row in setup.contacts.rows}
    assert set(setup.vip_names) == {"Aai ❤️", "Baba", "Sayali Tai", "Priya Manager"}
    assert set(setup.vip_names) <= names
    for rule in setup.rules:
        if rule.scope is RuleScope.CONTACT:
            assert rule.target_name in names


def test_demo_seed_rejects_unknown_vip(tmp_path: Path) -> None:
    """Fails if a VIP name that matches no demo contact is accepted silently."""
    seed = json.loads((Path(__file__).resolve().parents[3] / "db/seed/demo_owner.json").read_text())
    seed["vip_names"] = ["Nobody Here"]
    (tmp_path / "demo_owner.json").write_text(json.dumps(seed))
    (tmp_path / "mock_contacts.csv").write_text("name,phones\nGood,9990000101\n")
    with pytest.raises(ValueError, match="Nobody Here"):
        demo_seed(tmp_path)


def test_demo_seed_names_a_broken_file(tmp_path: Path) -> None:
    """Fails if a broken seed file gives a vague error instead of naming the file."""
    (tmp_path / "demo_owner.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match=r"demo_owner\.json"):
        demo_seed(tmp_path)


async def test_reset_to_demo_queues_only_unknown_tokens() -> None:
    """Fails if a reset leaves the demo contacts' new names untransliterated, or re-queues
    tokens the kept name-token table already knows."""
    stores = in_memory_stores()

    reset = InMemoryDemoReset(stores)
    report = await reset_to_demo(reset, stores.contacts, stores.jobs)
    assert report.imported == len(demo_seed().contacts.rows)
    assert report.queued_tokens  # an empty token table: every name token is new
    again = await reset_to_demo(reset, stores.contacts, stores.jobs)
    assert again.queued_tokens == report.queued_tokens  # nothing transliterated meanwhile


@pytest.mark.parametrize(
    "field,value", [("display_name", None), ("spoken_name", 12), ("pronoun_subject", " ")]
)
def test_demo_seed_rejects_invalid_owner_fields(tmp_path: Path, field: str, value: object) -> None:
    """Fails if malformed fixed seed data reaches a destructive reset as a valid owner."""
    seed = json.loads((Path(__file__).resolve().parents[3] / "db/seed/demo_owner.json").read_text())
    seed[field] = value
    (tmp_path / "demo_owner.json").write_text(json.dumps(seed))
    (tmp_path / "mock_contacts.csv").write_text("name,phones\nGood,9990000101\n")
    with pytest.raises(ValueError, match=rf"(?s)demo_owner\.json.*{field}"):
        demo_seed(tmp_path)


def test_demo_seed_rejects_partial_or_empty_contact_seed(tmp_path: Path) -> None:
    """Fails if bad fixed demo rows are silently skipped before destructive reset."""
    source = Path(__file__).resolve().parents[3] / "db/seed/demo_owner.json"
    (tmp_path / "demo_owner.json").write_text(source.read_text())
    for text in ("name,phones\nGood,9990000101\nBad,12\n", "name,phones\n"):
        (tmp_path / "mock_contacts.csv").write_text(text)
        with pytest.raises(ValueError, match=r"mock_contacts\.csv"):
            demo_seed(tmp_path)


async def _reset_stores() -> InMemoryStores:
    stores = in_memory_stores()
    await reset_to_demo(InMemoryDemoReset(stores), stores.contacts, stores.jobs)
    return stores


async def _apply(stores: InMemoryStores) -> None:
    await apply_demo_owner(
        demo_seed(), stores.owner, stores.contacts, stores.contacts, stores.rules
    )


async def test_demo_owner_sets_profile_vips_rules_and_setup() -> None:
    """Fails if Use the demo owner leaves out any part of Aditya's setup: profile, the four
    VIP stars, the pre-parsed rules (active, so they apply without a review) or the setup
    marker that takes Try it past onboarding."""
    stores = await _reset_stores()
    assert await stores.owner.setup_completed_at() is None
    await _apply(stores)
    assert (await stores.owner.get_profile()).display_name == "Aditya Kulkarni"
    assert await stores.owner.setup_completed_at() is not None
    vips = sorted(c.display_name for c in stores.contacts._contacts if c.is_vip)
    assert vips == sorted(["Aai ❤️", "Baba", "Sayali Tai", "Priya Manager"])
    rules = list(stores.rules._rules.values())
    assert sorted(r.instruction for r in rules) == sorted(r.instruction for r in demo_seed().rules)
    assert all(r.status is RuleStatus.ACTIVE and r.source == "demo" for r in rules)
    assert {(r.scope, r.target, r.action) for r in rules} == {
        (RuleScope.WORD, "society office", RuleAction.ALWAYS_RING),
        (RuleScope.WORD, "landlord", RuleAction.TAKE_MESSAGE),
        (RuleScope.WORD, "hdfc bank", RuleAction.TAKE_MESSAGE),
    }


async def test_demo_owner_twice_does_not_duplicate_rules() -> None:
    """Fails if pressing Use the demo owner again (or after editing the setup) adds the demo
    rules a second time."""
    stores = await _reset_stores()
    await _apply(stores)
    await _apply(stores)
    assert len(stores.rules._rules) == len(demo_seed().rules)


async def test_demo_owner_without_demo_contacts_names_the_missing_contact() -> None:
    """Fails if Use the demo owner on a directory without the demo contacts stars nothing
    silently instead of saying which contact is missing."""
    stores = in_memory_stores()
    with pytest.raises(LookupError, match="Aai"):
        await _apply(stores)
