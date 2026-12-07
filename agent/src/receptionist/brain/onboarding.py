"""Onboarding (web design §5.8): the greeting preview and the demo owner's seed data."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, StringConstraints

from receptionist.brain.contact_import import ParsedContacts, parse_contacts_csv, queue_new_tokens
from receptionist.brain.ports.demo_reset import DemoReset
from receptionist.brain.ports.storage import (
    ContactDirectory,
    ContactImportRow,
    ContactWriter,
    JobQueue,
    NameTokenStore,
    OwnerStore,
    RuleStore,
)
from receptionist.core.greeting import PICKUP_HELLO, greeting
from receptionist.core.ids import ContactId, RuleId
from receptionist.core.models import (
    CallerFile,
    Contact,
    OwnerMode,
    OwnerProfile,
    Rule,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.triage.grant import CallbackGreeting

SEED_DIRECTORY = Path(__file__).resolve().parents[4] / "db" / "seed"
PREVIEW_CONTACT_ID = ContactId("greeting-preview")


def greeting_preview(owner: OwnerProfile, caller_name: str | None, language: str = "en") -> str:
    """The greeting a call opens with, from the same pure `core.greeting.greeting`: for a
    saved contact named `caller_name`, or an unknown caller when None. No memory, rules or
    callback window; never blocked."""
    contact = None
    if caller_name is not None and caller_name.strip():
        name = caller_name.strip()
        contact = Contact(PREVIEW_CONTACT_ID, name, (), name, None, (), False, None)
    caller_file = CallerFile(
        number_e164=None,
        raw_number="",
        contact=contact,
        memory=None,
        number_rules=(),
        contact_rules=(),
        word_rules=(),
        owner=owner,
        is_blocked=False,
        keyterms=(),
    )
    return f"{PICKUP_HELLO} {greeting(caller_file, CallbackGreeting.NONE, language)}"


_SeedText = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200)
]


class _DemoRule(BaseModel):
    instruction: _SeedText
    scope: RuleScope
    target_name: _SeedText
    action: RuleAction


class _DemoOwner(BaseModel):
    display_name: _SeedText
    spoken_name: _SeedText
    pronoun_subject: _SeedText
    pronoun_object: _SeedText
    mode: OwnerMode
    delivery_instructions: _SeedText
    delivery_faq: str = ""
    vip_names: tuple[_SeedText, ...] = ()
    rules: tuple[_DemoRule, ...] = ()


@dataclass(frozen=True)
class DemoRule:
    """A demo rule stored pre-parsed (redesign spec §8.3), so Use the demo owner needs no LLM.
    `target_name` is a demo contact's display name (contact scope), an E.164 number (number)
    or a word or phrase (word)."""

    instruction: str
    scope: RuleScope
    target_name: str
    action: RuleAction


@dataclass(frozen=True)
class DemoSetup:
    owner: OwnerProfile
    contacts: ParsedContacts
    vip_names: tuple[str, ...]  # demo contacts Use the demo owner stars
    rules: tuple[DemoRule, ...]

    def contacts_with_vips(self) -> tuple[ContactImportRow, ...]:
        """The demo contacts with the demo VIPs starred: the fully set-up demo owner's list
        (text mode, the voice harness). Reset to demo imports the plain rows instead."""
        vips = set(self.vip_names)
        return tuple(
            replace(row, is_vip=True) if row.display_name in vips else row
            for row in self.contacts.rows
        )


def demo_seed(seed_directory: Path = SEED_DIRECTORY) -> DemoSetup:
    """Validate the complete fixed demo seed before a destructive reset can begin."""
    owner_path = seed_directory / "demo_owner.json"
    contacts_path = seed_directory / "mock_contacts.csv"
    try:
        seed = _DemoOwner.model_validate_json(owner_path.read_text(encoding="utf-8"))
        owner = OwnerProfile(
            seed.display_name,
            seed.spoken_name,
            seed.pronoun_subject,
            seed.pronoun_object,
            "",
            seed.mode,
            seed.delivery_instructions,
            delivery_faq=seed.delivery_faq,
        )
    except (OSError, ValueError) as error:
        raise ValueError(f"{owner_path}: not a usable demo owner ({error})") from error
    try:
        contacts = parse_contacts_csv(contacts_path.read_text(encoding="utf-8"))
        if contacts.errors:
            reasons = "; ".join(
                f"row {error.row_number}: {error.message}" for error in contacts.errors
            )
            raise ValueError(reasons)
        if not contacts.rows:
            raise ValueError("no contact rows")
    except (OSError, ValueError) as error:
        raise ValueError(f"{contacts_path}: not a usable demo contact list ({error})") from error
    names = {row.display_name for row in contacts.rows}
    targets = [r.target_name for r in seed.rules if r.scope is RuleScope.CONTACT]
    unknown = [name for name in (*seed.vip_names, *targets) if name not in names]
    if unknown:
        names_text = ", ".join(map(str, unknown))
        raise ValueError(f"{owner_path}: VIP or rule target names no demo contact: {names_text}")
    rules = tuple(DemoRule(r.instruction, r.scope, r.target_name, r.action) for r in seed.rules)
    return DemoSetup(owner, contacts, tuple(seed.vip_names), rules)


@dataclass(frozen=True)
class DemoResetReport:
    imported: int
    queued_tokens: tuple[str, ...]  # demo names sent for transliteration after the commit


async def reset_to_demo(
    reset: DemoReset, tokens: NameTokenStore, jobs: JobQueue
) -> DemoResetReport:
    """Reset to the demo owner and contacts in one transaction (raises `CallLive` while a call
    is live, clearing nothing), then queue transliteration for the demo names' unseen tokens."""
    setup = demo_seed()
    result = await reset.reset(setup.contacts.rows)
    queued = await queue_new_tokens([row.display_name for row in setup.contacts.rows], tokens, jobs)
    return DemoResetReport(result.imported, queued)


DEMO_RULE_SOURCE = "demo"


async def apply_demo_owner(
    setup: DemoSetup,
    owner: OwnerStore,
    directory: ContactDirectory,
    writer: ContactWriter,
    rules: RuleStore,
) -> None:
    """Use the demo owner (redesign spec §8.3): save Aditya's profile, star the demo VIPs,
    add the pre-parsed demo rules as active (skipping any already active with the same
    instruction for the same target) and mark setup complete. Raises LookupError naming a
    demo contact missing from the directory (reset to demo first); nothing is changed then."""
    contact_ids = {name: await _demo_contact_id(directory, name) for name in _contact_names(setup)}
    await owner.save_profile(setup.owner)
    for name in setup.vip_names:
        await writer.set_vip(contact_ids[name], True)
    for demo_rule in setup.rules:
        target = (
            contact_ids[demo_rule.target_name]
            if demo_rule.scope is RuleScope.CONTACT
            else demo_rule.target_name
        )
        rule = Rule(
            RuleId(uuid.uuid4().hex),
            demo_rule.scope,
            target,
            demo_rule.action,
            demo_rule.instruction,
            RuleStatus.ACTIVE,
            DEMO_RULE_SOURCE,
            None,
        )  # validates the target and stores a word target as the words it matches
        existing = await rules.for_target(rule.scope, rule.target)
        if any(r.instruction == demo_rule.instruction for r in existing):
            continue
        await rules.save(rule)
    await owner.mark_setup_complete()


def _contact_names(setup: DemoSetup) -> tuple[str, ...]:
    targets = (r.target_name for r in setup.rules if r.scope is RuleScope.CONTACT)
    return tuple(dict.fromkeys((*setup.vip_names, *targets)))


async def _demo_contact_id(directory: ContactDirectory, name: str) -> ContactId:
    matches = [c for c in await directory.find_by_name(name, limit=50) if c.display_name == name]
    if not matches:
        raise LookupError(f"demo contact {name!r} isn't saved; reset to demo first")
    return matches[0].contact_id
