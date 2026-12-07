"""In-memory storage fakes. Same contracts as the Postgres adapters (tests/contracts)."""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from receptionist.adapters.fakes.call_admission import InMemoryCallAdmission
from receptionist.adapters.fakes.notices import InMemoryNoticeStore, TriageTables, window_start
from receptionist.brain.ports.call_runtime import Clock
from receptionist.brain.ports.demo_reset import LIVE_CALL_WINDOW_MINUTES, CallLive
from receptionist.brain.ports.storage import (
    EMERGENCY_NO_BLOCK,
    EMERGENCY_YES,
    BlockedNumber,
    CallBundle,
    CallSummary,
    ContactEdit,
    ContactImportRow,
    ContactWriteResult,
    DeadJob,
    DecisionRecord,
    EvalScore,
    FinishResult,
    Job,
    JobKind,
    LabelStep,
    LeaseLost,
    LlmCallRecord,
    LoggedEvent,
    MemoryUpdate,
    NameTokenEntry,
    NewCall,
    NewReviewItem,
    PermanentStorageError,
    PostCallReport,
    ReviewAnswer,
    ReviewItem,
    RuleSet,
    StoredAnalysis,
    StoredEvent,
    TraceLabel,
    TransientStorageError,
    TurnRecord,
    Verdict,
)
from receptionist.core.call.commands import CallEnded
from receptionist.core.call_admission import SlotPhase
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.event_codec import encode_event
from receptionist.core.identity.keys import name_key
from receptionist.core.identity.name_index import ContactTokenRow, NameTokenRow, TokenId
from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.learning_plan import (
    ApplyResult,
    AttachNumber,
    BlockNumber,
    ChangeRuleStatus,
    CloseCallReviews,
    CreateRule,
    DisableRule,
    Effect,
    LearningPlan,
    MarkApplied,
    NumberOwnedBy,
    NumberUnowned,
    Precondition,
    PreconditionFailed,
    ReviewOpen,
    RuleActive,
    RuleUnchanged,
    SaveContact,
)
from receptionist.core.lifecycles import (
    Actor,
    IllegalLifecycleTransition,
    JobAction,
    JobStatus,
    ReviewAction,
    ReviewStatus,
    RuleLifecycleAction,
    job_transition,
    review_transition,
    rule_transition,
)
from receptionist.core.models import (
    Contact,
    NumberMemory,
    OwnerMode,
    OwnerProfile,
    Rule,
    RuleScope,
    RuleStatus,
)
from receptionist.core.names import tokenize_name
from receptionist.core.orgs import (
    AliasRejectedError,
    AliasRejection,
    Org,
    OrgId,
    normalise_org_name,
)
from receptionist.core.review_flow import CreateReview
from receptionist.core.triage.grant import ClearGrant, SetGrant
from receptionist.core.triage.mode import StepToBusy, SuggestDnd, mode_step
from receptionist.core.triage.notices import OwnerNotice, mode_notices
from receptionist.core.triage.types import Importance, ModeSource, SavedMessage

DEFAULT_STORE_POLICY_VERSION = "store-default"  # the composition root passes the real config

MAX_JOB_ATTEMPTS = 5
DEFAULT_JOB_LEASE_SECONDS = TimeoutConfig.job_lease_seconds  # the composition root passes it


class _WallClock:
    """The fakes' own clock, so test doubles don't depend on a production adapter."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic_seconds(self) -> float:
        return datetime.now(UTC).timestamp()


class InMemoryContactBook:
    """ContactDirectory + ContactWriter + NameTokenStore over shared in-memory state."""

    def __init__(self) -> None:
        self._contacts: list[Contact] = []
        self._numbers: dict[NumberE164, ContactId] = {}
        self._tokens: dict[str, NameTokenEntry] = {}
        self._ids = itertools.count(1)

    async def upsert_contacts(self, rows: Sequence[ContactImportRow]) -> ContactWriteResult:
        duplicates: list[NumberE164] = []
        imported = updated = 0
        claimed_this_batch: set[NumberE164] = set()
        for row in rows:
            existing_id = next(
                (
                    self._numbers[n]
                    for n in row.numbers_e164
                    if n in self._numbers and n not in claimed_this_batch
                ),
                None,
            )
            contact_id = existing_id or ContactId(f"contact-{next(self._ids)}")
            contact = Contact(
                contact_id,
                row.display_name,
                (),
                row.display_name,
                row.relationship,
                row.tags,
                row.is_vip,
                row.notes,
            )
            if existing_id is None:
                self._contacts.append(contact)
                imported += 1
            else:
                self._contacts = [
                    contact if c.contact_id == existing_id else c for c in self._contacts
                ]
                updated += 1
            for number in row.numbers_e164:
                owner = self._numbers.get(number)
                if owner is not None and owner != contact_id:
                    duplicates.append(number)
                    continue
                self._numbers[number] = contact_id
                claimed_this_batch.add(number)
        return ContactWriteResult(imported, updated, tuple(duplicates))

    async def set_vip(self, contact_id: ContactId, is_vip: bool) -> None:
        if not any(c.contact_id == contact_id for c in self._contacts):
            raise KeyError(f"no contact with id {contact_id}")
        self._contacts = [
            replace(c, is_vip=is_vip) if c.contact_id == contact_id else c for c in self._contacts
        ]

    async def update_contact(self, contact_id: ContactId, edit: ContactEdit) -> None:
        if not edit.display_name.strip():
            raise ValueError("display_name: a contact needs a name")
        current = next((c for c in self._contacts if c.contact_id == contact_id), None)
        if current is None:
            raise KeyError(f"no contact with id {contact_id}")
        display_name = edit.display_name.strip()
        override = (edit.spoken_form_override or "").strip() or None
        updated = replace(
            current,
            display_name=display_name,
            spoken_name=override or display_name,  # the fake doesn't derive names from tokens
            relationship=edit.relationship,
            tags=edit.tags,
            is_vip=edit.is_vip,
            notes=edit.notes,
        )
        self._contacts = [updated if c.contact_id == contact_id else c for c in self._contacts]

    async def update_forms(self, token: str, devanagari: str | None, spoken_form: str) -> None:
        if not spoken_form.strip():
            raise ValueError("spoken_form: a name token needs a spoken form")
        entry = self._tokens.get(token)
        if entry is None:
            raise KeyError(f"no name token {token!r}")
        self._tokens[token] = replace(
            entry,
            devanagari=(devanagari or "").strip() or None,
            spoken_form=spoken_form.strip(),
            source="owner",
        )

    async def attach_number(self, contact_id: ContactId, number_e164: NumberE164) -> None:
        if not any(c.contact_id == contact_id for c in self._contacts):
            raise KeyError(f"no contact with id {contact_id}")
        owner = self._numbers.get(number_e164)
        if owner is not None and owner != contact_id:
            raise ValueError(f"number {number_e164} already belongs to another contact")
        self._numbers[number_e164] = contact_id

    def contact_name_for(self, number_e164: NumberE164) -> str | None:
        """The display name of the contact holding this number, if any."""
        contact = next(
            (c for c in self._contacts if c.contact_id == self._numbers.get(number_e164)), None
        )
        return contact.display_name if contact else None

    async def find_by_number(self, number_e164: NumberE164) -> Contact | None:
        contact_id = self._numbers.get(number_e164)
        return next((c for c in self._contacts if c.contact_id == contact_id), None)

    def contacts_by_number(self) -> dict[NumberE164, Contact]:
        """Every saved number and its contact (the fake directory source reads this)."""
        by_id = {c.contact_id: c for c in self._contacts}
        return {number: by_id[contact_id] for number, contact_id in self._numbers.items()}

    def all_contacts(self) -> list[Contact]:
        """Every contact, numberless ones too (the fake directory source reads this)."""
        return list(self._contacts)

    def name_token_rows(self) -> list[NameTokenRow]:
        return [
            NameTokenRow(TokenId(e.token), e.devanagari, e.spoken_form)
            for e in self._tokens.values()
        ]

    def contact_token_rows(self) -> list[ContactTokenRow]:
        """The rows the Postgres import writes to `contact_name_tokens`."""
        return [
            ContactTokenRow(c.contact_id, position, TokenId(token))
            for c in self._contacts
            for position, token in enumerate(tokenize_name(c.display_name).name_tokens)
        ]

    def name_token_entries(self) -> list[NameTokenEntry]:
        """Saved token entries, for tests of what the transliteration job stores."""
        return list(self._tokens.values())

    def _claim_keys(self, name: str) -> set[str]:
        keys = set()
        for token in tokenize_name(name).name_tokens:
            keys.add(name_key(token))
            for entry in self._tokens.values():
                if entry.devanagari == token:
                    keys.add(name_key(entry.token))
        return keys

    async def find_by_name(self, name: str, limit: int = 10) -> list[Contact]:
        if not tokenize_name(name).name_tokens:
            wanted = " ".join(name.casefold().split())
            return [c for c in self._contacts if c.display_name.casefold() == wanted][:limit]
        claim_keys = self._claim_keys(name)
        scored = []
        for contact in self._contacts:
            texts = (contact.display_name, *contact.aliases)
            contact_keys = {name_key(t) for text in texts for t in tokenize_name(text).name_tokens}
            matched = len(claim_keys & contact_keys)
            if matched:
                scored.append((-matched, contact.display_name, contact))
        return [contact for _, _, contact in sorted(scored, key=lambda s: s[:2])][:limit]

    async def keyterms(self, limit: int) -> list[str]:
        ordered = sorted(self._contacts, key=lambda c: (not c.is_vip, c.display_name))
        return [c.display_name for c in ordered][:limit]

    async def known(self, tokens: Sequence[str]) -> set[str]:
        return {t for t in tokens if t in self._tokens}

    async def devanagari_for(self, tokens: Sequence[str]) -> Mapping[str, str]:
        return {
            t: entry.devanagari
            for t in tokens
            if (entry := self._tokens.get(t)) is not None and entry.devanagari
        }

    async def save(self, entries: Sequence[NameTokenEntry]) -> None:
        self._tokens.update({e.token: e for e in entries})


class InMemoryOwnerStore:
    def __init__(self) -> None:
        self._profile: OwnerProfile | None = None
        self._setup_completed_at: datetime | None = None

    async def setup_completed_at(self) -> datetime | None:
        return self._setup_completed_at if self._profile is not None else None

    async def mark_setup_complete(self) -> None:
        await self.get_profile()  # LookupError without a profile
        self._setup_completed_at = datetime.now(UTC)

    async def get_profile(self) -> OwnerProfile:
        if self._profile is None:
            raise LookupError(
                "no owner profile saved; complete onboarding or run receptionist-seed"
            )
        return self._profile

    async def save_answers(self, answers: OwnerProfile) -> OwnerProfile:
        current = self._profile or replace(
            answers,
            mode=OwnerMode.NORMAL,
            mode_source=ModeSource.OWNER,
            mode_expires_at=None,
        )
        self._profile = replace(
            current,
            display_name=answers.display_name,
            spoken_name=answers.spoken_name,
            pronoun_subject=answers.pronoun_subject,
            pronoun_object=answers.pronoun_object,
            delivery_instructions=answers.delivery_instructions,
            delivery_faq=answers.delivery_faq,
        )
        return self._profile

    async def save_profile(self, profile: OwnerProfile) -> None:
        self._profile = profile

    async def create_if_absent(self, profile: OwnerProfile) -> bool:
        if self._profile is not None:
            return False
        self._profile = profile
        return True

    async def set_mode(
        self,
        mode: OwnerMode,
        source: ModeSource,
        expires_at: datetime | None,
        only_if_source: ModeSource | None,
    ) -> bool:
        profile = await self.get_profile()
        if only_if_source is not None and profile.mode_source is not only_if_source:
            return False
        self._profile = replace(profile, mode=mode, mode_source=source, mode_expires_at=expires_at)
        return True

    def profile_or_none(self) -> OwnerProfile | None:
        """The saved profile, if any (the fake call store's mode step reads it)."""
        return self._profile


class InMemoryRuleStore:
    def __init__(self) -> None:
        self._rules: dict[RuleId, Rule] = {}
        self.replaces: dict[RuleId, RuleId] = {}  # `rules.replaces`: replacement → old rule
        self.replaced_by: dict[RuleId, RuleId] = {}  # set by confirm_replacement

    def _active(self, scope: RuleScope) -> list[Rule]:
        return [
            r for r in self._rules.values() if r.scope is scope and r.status is RuleStatus.ACTIVE
        ]

    async def for_caller(
        self, number_e164: NumberE164 | None, contact_id: ContactId | None
    ) -> RuleSet:
        return RuleSet(
            tuple(r for r in self._active(RuleScope.NUMBER) if r.target == number_e164),
            tuple(r for r in self._active(RuleScope.CONTACT) if r.target == contact_id),
            tuple(self._active(RuleScope.WORD)),
        )

    async def for_target(self, scope: RuleScope, target: str) -> tuple[Rule, ...]:
        return tuple(r for r in self._active(scope) if r.target == target)

    def all_rules(self) -> tuple[Rule, ...]:
        """Every rule, oldest first (the fake directory source reads this)."""
        return tuple(self._rules.values())

    async def save(self, rule: Rule) -> None:
        existing = self._rules.get(rule.rule_id)
        # Status only changes through change_status (the lifecycle), never through save.
        self._rules[rule.rule_id] = replace(rule, status=existing.status) if existing else rule

    async def save_proposal(self, rule: Rule) -> Rule:
        if rule.status is not RuleStatus.PROPOSED:
            raise ValueError(f"rule {rule.rule_id} must be proposed, got {rule.status}")
        for status in (RuleStatus.ACTIVE, RuleStatus.PROPOSED):
            for existing in self._rules.values():
                if (
                    existing.status is status
                    and (existing.scope, existing.target, existing.action)
                    == (rule.scope, rule.target, rule.action)
                    and existing.rule_id not in self.replaces
                    and existing.rule_id not in self.replaced_by
                ):
                    return existing
        await self.save(rule)
        return rule

    async def change_status(
        self, rule_id: RuleId, action: RuleLifecycleAction, actor: Actor
    ) -> Rule:
        rule = self._rules.get(rule_id)
        if rule is None:
            raise KeyError(f"no rule with id {rule_id}")
        replaces = self.replaces.get(rule_id)
        if replaces is not None and action in (
            RuleLifecycleAction.ACTIVATE,
            RuleLifecycleAction.REENABLE,
        ):
            raise IllegalLifecycleTransition(
                f"rule {rule_id} replaces rule {replaces}: confirm it as a replacement instead"
            )
        if action in (RuleLifecycleAction.ACTIVATE, RuleLifecycleAction.REENABLE):
            self._refuse_superseded_rule(rule_id)
        updated = replace(rule, status=rule_transition(rule.status, action, actor))
        self._rules[rule_id] = updated
        return updated

    async def get(self, rule_id: RuleId) -> Rule:
        rule = self._rules.get(rule_id)
        if rule is None:
            raise KeyError(f"no rule with id {rule_id}")
        return rule

    def _refuse_superseded_rule(self, rule_id: RuleId) -> None:
        successor = self.replaced_by.get(rule_id)
        if successor is not None:
            raise IllegalLifecycleTransition(
                f"rule {rule_id} was replaced by rule {successor}; edit the current rule instead"
            )

    def _refuse_invalid_edit_target(self, rule_id: RuleId) -> None:
        self._refuse_superseded_rule(rule_id)
        ancestor = self.replaces.get(rule_id)
        if ancestor is not None:
            raise IllegalLifecycleTransition(
                f"rule {rule_id} is a replacement for rule {ancestor}; "
                "edit the original rule instead"
            )

    async def save_replacement(self, replacement: Rule, replaces: RuleId) -> None:
        if replacement.status is not RuleStatus.PROPOSED:
            raise ValueError(
                f"replacement {replacement.rule_id} must be proposed, got {replacement.status}"
            )
        await self.get(replaces)
        self._refuse_invalid_edit_target(replaces)
        for draft_id, old_id in self.replaces.items():
            if old_id == replaces and self._rules[draft_id].status is RuleStatus.PROPOSED:
                await self.change_status(draft_id, RuleLifecycleAction.DISABLE, Actor.OWNER)
        await self.save(replacement)
        self.replaces[replacement.rule_id] = replaces

    async def confirm_replacement(self, replacement_id: RuleId) -> tuple[Rule, Rule]:
        draft = await self.get(replacement_id)
        new_status = rule_transition(draft.status, RuleLifecycleAction.ACTIVATE, Actor.OWNER)
        old_id = self.replaces.get(replacement_id)
        if old_id is None:
            raise KeyError(f"rule {replacement_id} isn't a pending replacement")
        self._refuse_invalid_edit_target(old_id)
        self._refuse_superseded_rule(replacement_id)
        old = self._rules[old_id]
        if old.status is not RuleStatus.DISABLED:
            old = replace(
                old,
                status=rule_transition(old.status, RuleLifecycleAction.DISABLE, Actor.OWNER),
            )
        new = replace(draft, status=new_status)
        self._rules[old_id], self._rules[replacement_id] = old, new
        self.replaced_by[old_id] = replacement_id
        del self.replaces[replacement_id]
        return new, old

    async def delete(self, rule_id: RuleId) -> Rule:
        rule = await self.get(rule_id)
        del self._rules[rule_id]
        for draft_id in [d for d, old in self.replaces.items() if old == rule_id]:
            del self.replaces[draft_id]  # ON DELETE CASCADE
            await self.delete(draft_id)
        self.replaces.pop(rule_id, None)
        for old_id in [o for o, new in self.replaced_by.items() if new == rule_id]:
            del self.replaced_by[old_id]  # ON DELETE SET NULL
        self.replaced_by.pop(rule_id, None)
        return rule


class InMemoryOrgStore:
    """Companies with confirmed aliases, rejected variants and linked numbers (spec §7.8)."""

    def __init__(self) -> None:
        self._orgs: dict[OrgId, Org] = {}
        self._keys: dict[str, OrgId] = {}  # name key → company
        self._alias_keys: dict[str, OrgId] = {}  # confirmed alias key → company
        self._linked: dict[OrgId, list[NumberE164]] = {}

    def _get(self, org_id: OrgId) -> Org:
        org = self._orgs.get(org_id)
        if org is None:
            raise KeyError(f"no company with id {org_id}")
        return org

    def holder_of(self, key: str) -> Org | None:
        """The company whose name or confirmed alias has this key, if any."""
        org_id = self._keys.get(key) or self._alias_keys.get(key)
        return self._orgs[org_id] if org_id is not None else None

    async def get_or_create(self, name: str) -> Org:
        key = normalise_org_name(name)
        if not key:
            raise ValueError(f"company name {name!r} has no key once normalised")
        org_id = self._keys.get(key) or self._alias_keys.get(key)  # an alias names its holder
        if org_id is None:
            org_id = OrgId(f"org-{len(self._orgs) + 1}")
            self._keys[key] = org_id
            self._orgs[org_id] = Org(org_id, name, (), (), True)
            self._linked[org_id] = []
        return self._orgs[org_id]

    async def add_alias(self, org_id: OrgId, alias: str) -> None:
        org = self._get(org_id)
        key = normalise_org_name(alias)
        if not key:
            raise AliasRejectedError(alias, AliasRejection.TOO_SHORT)
        holder = self._alias_keys.get(key) or self._keys.get(key)
        if holder is not None and holder != org_id:
            raise AliasRejectedError(alias, AliasRejection.TAKEN)
        if holder == org_id:
            return
        self._alias_keys[key] = org_id
        self._orgs[org_id] = replace(org, aliases=(*org.aliases, alias))

    async def reject_alias(self, org_id: OrgId, alias: str) -> None:
        org = self._get(org_id)
        key = normalise_org_name(alias)
        if key not in org.rejected_aliases:
            self._orgs[org_id] = replace(org, rejected_aliases=(*org.rejected_aliases, key))

    async def disable_alias_questions(self, org_id: OrgId) -> None:
        self._orgs[org_id] = replace(self._get(org_id), alias_questions_enabled=False)

    async def link_number(self, org_id: OrgId, number_e164: NumberE164) -> None:
        self._get(org_id)
        if number_e164 not in self._linked[org_id]:
            self._linked[org_id].append(number_e164)

    async def all(self) -> tuple[Org, ...]:
        return tuple(self._orgs[org_id] for _, org_id in sorted(self._keys.items()))

    def linked_numbers(self) -> dict[OrgId, tuple[NumberE164, ...]]:
        """Each company's linked numbers (the fake directory source reads this)."""
        return {org_id: tuple(numbers) for org_id, numbers in self._linked.items()}


class InMemoryNumberMemory:
    def __init__(self, tables: TriageTables | None = None) -> None:
        self._memory: dict[NumberE164, NumberMemory] = {}
        self._recorded_calls: set[CallId] = set()
        self._tables = tables or TriageTables()

    async def get(self, number_e164: NumberE164) -> NumberMemory | None:
        tables = self._tables
        current = self._memory.get(number_e164)
        pending = tables.pending(number_e164)
        if current is None and number_e164 not in tables.known_numbers and pending is None:
            return None  # a pending notice alone counts: post-call may not have run yet
        base = current or NumberMemory(number_e164, 0, (), None, None)
        return replace(
            base,
            pending=pending,
            forward_grant=tables.grants.get(number_e164),
            decline_hold=tables.holds.get(number_e164),
        )

    async def forget(self, number_e164: NumberE164) -> bool:
        tables = self._tables
        existed = number_e164 in self._memory or number_e164 in tables.known_numbers
        self._memory.pop(number_e164, None)
        tables.grants.pop(number_e164, None)
        tables.holds.pop(number_e164, None)
        tables.known_numbers.discard(number_e164)
        return existed

    async def record_call(self, call_id: CallId, update: MemoryUpdate) -> None:
        if call_id in self._recorded_calls:
            return  # at least once: this call is already counted
        self._recorded_calls.add(call_id)
        current = self._memory.get(update.number_e164)
        claims = current.identity_claims if current else ()
        self._memory[update.number_e164] = NumberMemory(
            update.number_e164,
            (current.call_count if current else 0) + 1,
            (*claims, update.identity_claim) if update.identity_claim else claims,
            update.org_name or (current.org_name if current else None),
            update.resolution,
        )


@dataclass
class _CallRecord:
    summary: CallSummary
    events: dict[str, StoredEvent] = field(default_factory=dict)
    turns: dict[int, TurnRecord] = field(default_factory=dict)  # by turn_seq
    decisions: dict[int, DecisionRecord] = field(default_factory=dict)  # by decision_seq
    llm_calls: dict[str, LlmCallRecord] = field(default_factory=dict)  # by llm_call_id
    report: PostCallReport | None = None
    saved_message: SavedMessage | None = None
    importance: Importance | None = None
    analysis: StoredAnalysis | None = None


class InMemoryCallStore:
    """Writes are idempotent by the same keys as Postgres. Set `is_failing` to simulate an
    outage: every method then raises `TransientStorageError`."""

    def __init__(
        self,
        is_failing: bool = False,
        tables: TriageTables | None = None,
        owner: InMemoryOwnerStore | None = None,
        policy: PolicyConfig | None = None,
    ) -> None:
        self._calls: dict[CallId, _CallRecord] = {}
        self._unattached_llm_calls: dict[str, LlmCallRecord] = {}
        self.is_failing = is_failing
        self._tables = tables or TriageTables()
        self._owner = owner or InMemoryOwnerStore()
        self._policy = policy or PolicyConfig(DEFAULT_STORE_POLICY_VERSION)

    def _check_available(self, operation: str) -> None:
        if self.is_failing:
            raise TransientStorageError(f"{operation} failed: in-memory call store in fail mode")

    def _record(self, call_id: CallId) -> _CallRecord:
        if call_id not in self._calls:
            raise KeyError(f"no call with id {call_id}")
        return self._calls[call_id]

    def _record_for_write(self, operation: str, call_id: CallId) -> _CallRecord:
        """Like the foreign key in Postgres: a write for an unknown call is permanent."""
        self._check_available(operation)
        if call_id not in self._calls:
            raise PermanentStorageError(f"{operation} failed: no call with id {call_id}")
        return self._calls[call_id]

    async def create(self, call: NewCall) -> None:
        self._check_available("create")
        self._calls.setdefault(
            call.call_id,
            _CallRecord(
                CallSummary(
                    call.call_id,
                    call.number_e164,
                    call.raw_number,
                    call.contact_id,
                    call.config_version,
                    call.started_at,
                    None,
                    None,
                    None,
                    True,
                    call.entry_point,
                )
            ),
        )

    async def append_event(self, call_id: CallId, event: LoggedEvent) -> None:
        self._record_for_write("append_event", call_id).events.setdefault(
            event.event_id, StoredEvent(event.event_id, *encode_event(event), event.occurred_at)
        )

    async def append_turn(self, call_id: CallId, turn: TurnRecord) -> None:
        self._record_for_write("append_turn", call_id).turns.setdefault(turn.turn_seq, turn)

    async def append_decision(self, call_id: CallId, decision: DecisionRecord) -> None:
        record = self._record_for_write("append_decision", call_id)
        record.decisions.setdefault(decision.decision_seq, decision)

    async def append_llm_call(self, call_id: CallId | None, record: LlmCallRecord) -> None:
        if call_id is None:
            self._check_available("append_llm_call")
            self._unattached_llm_calls.setdefault(record.llm_call_id, record)
        else:
            call = self._record_for_write("append_llm_call", call_id)
            call.llm_calls.setdefault(record.llm_call_id, record)

    async def unattached_llm_calls(self, limit: int) -> list[LlmCallRecord]:
        self._check_available("unattached_llm_calls")
        return list(self._unattached_llm_calls.values())[-limit:]

    async def finish_call(self, call_id: CallId, ended: CallEnded) -> FinishResult:
        record = self._record_for_write("finish_call", call_id)
        tables = self._tables
        write = ended.grant_write
        if isinstance(write, SetGrant) and write.grant.granted_by_call_id not in self._calls:
            # Like the foreign key: the whole finish fails, nothing is written.
            raise PermanentStorageError(
                f"finish_call failed: grant names unknown call {write.grant.granted_by_call_id}"
            )
        record.summary = replace(
            record.summary,
            ended_at=ended.ended_at,
            resolution=ended.resolution,
            ended_by=ended.ended_by,
            was_answered=ended.was_answered,
        )
        record.importance = ended.importance
        for notice in ended.notices.notices:
            tables.insert(notice, call_id, ended.ended_at)
        if ended.notices.supersedes_call_id is not None:
            tables.supersede(ended.notices.supersedes_call_id, ended.ended_at)
        number = ended.number_e164
        if number is not None:
            if isinstance(write, SetGrant):
                tables.grants[number] = write.grant
                tables.known_numbers.add(number)
            elif isinstance(write, ClearGrant):
                tables.grants.pop(number, None)
            if ended.decline_hold is not None:
                tables.holds[number] = ended.decline_hold
                tables.known_numbers.add(number)
        return FinishResult(await self._mode_step(call_id, ended))

    async def _mode_step(self, call_id: CallId, ended: CallEnded) -> tuple[OwnerNotice, ...]:
        declined_at = ended.owner_declined_at
        tables = self._tables
        if declined_at is None or call_id in tables.declines:
            return ()
        tables.declines[call_id] = declined_at
        owner = self._owner.profile_or_none()
        if owner is None:
            return ()
        policy = self._policy
        start = window_start(ended.ended_at, policy.decline_window_minutes)
        step = mode_step(
            owner, tables.declines_since(start, ended.ended_at), ended.ended_at, policy
        )
        if isinstance(step, StepToBusy):
            await self._owner.set_mode(OwnerMode.BUSY, ModeSource.AUTO, step.expires_at, None)
        elif isinstance(step, SuggestDnd) and tables.suggested_since(start):
            return ()
        inserted = []
        for notice in mode_notices(step, call_id):
            if tables.insert(notice, call_id, ended.ended_at):
                inserted.append(notice)
        return tuple(inserted)

    async def load_for_post_call(self, call_id: CallId) -> CallBundle:
        self._check_available("load_for_post_call")
        record = self._record(call_id)
        return CallBundle(
            record.summary,
            tuple(record.turns.values()),
            tuple(record.decisions.values()),
            tuple(record.events.values()),
            tuple(record.llm_calls.values()),
            record.saved_message,
        )

    async def save_message(self, call_id: CallId, saved: SavedMessage) -> None:
        self._record_for_write("save_message", call_id).saved_message = saved

    async def save_post_call(self, call_id: CallId, report: PostCallReport) -> None:
        self._record(call_id).report = report

    async def load_analysis(self, call_id: CallId) -> StoredAnalysis | None:
        return self._record(call_id).analysis

    async def save_analysis(self, call_id: CallId, stored: StoredAnalysis) -> None:
        self._record(call_id).analysis = stored

    def report_for(self, call_id: CallId) -> PostCallReport | None:
        return self._record(call_id).report


class InMemoryReviewStore:
    def __init__(self) -> None:
        self._items: dict[str, ReviewItem] = {}
        self._ids = itertools.count(1)
        self._dedupe_keys: set[str] = set()

    async def create(self, item: NewReviewItem) -> str | None:
        if item.dedupe_key is not None:
            if item.dedupe_key in self._dedupe_keys:
                return None
            self._dedupe_keys.add(item.dedupe_key)
        review_id = f"review-{next(self._ids)}"
        self._items[review_id] = ReviewItem(
            review_id,
            item.call_id,
            item.question,
            item.options,
            item.context,
            ReviewStatus.OPEN,
            None,
            item.dedupe_key,
        )
        return review_id

    async def get(self, review_id: str) -> ReviewItem:
        if review_id not in self._items:
            raise KeyError(f"no review item with id {review_id}")
        return self._items[review_id]

    async def for_call(self, call_id: CallId) -> list[ReviewItem]:
        return [item for item in self._items.values() if item.call_id == call_id]

    async def conversion_calls(self) -> list[CallId]:
        return list(
            dict.fromkeys(
                i.call_id
                for i in self._items.values()
                if i.status is ReviewStatus.OPEN or i.rule_ids
            )
        )

    async def answer(self, review_id: str, answer: ReviewAnswer) -> ReviewItem:
        item = await self.get(review_id)
        updated = replace(
            item, status=review_transition(item.status, ReviewAction.ANSWER), answer=answer
        )
        self._items[review_id] = updated
        return updated

    async def mark_applied(self, review_id: str) -> None:
        item = await self.get(review_id)
        self._items[review_id] = replace(
            item, status=review_transition(item.status, ReviewAction.APPLY)
        )

    async def list_open(self) -> list[ReviewItem]:
        return [i for i in self._items.values() if i.status is ReviewStatus.OPEN]

    async def false_emergency_rate(self) -> tuple[int, int]:
        choices = [i.answer.choice for i in self._items.values() if i.answer is not None]
        false_count = sum(choices.count(c) for c in (EMERGENCY_NO_BLOCK, "severity_none"))
        return false_count, false_count + sum(
            choices.count(c)
            for c in (EMERGENCY_YES, "severity_claimed", "severity_critical", "severity_extreme")
        )

    def all(self) -> list[ReviewItem]:
        return list(self._items.values())


class InMemoryBlockStore:
    """BlockStore over a dict; `now` stamps each block (tests pass a fixed clock)."""

    def __init__(self, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._blocked: dict[NumberE164, BlockedNumber] = {}
        self._now = now

    async def block(self, number_e164: NumberE164, origin_call_id: CallId | None) -> None:
        self._blocked.setdefault(
            number_e164, BlockedNumber(number_e164, self._now(), origin_call_id)
        )

    async def unblock(self, number_e164: NumberE164) -> bool:
        return self._blocked.pop(number_e164, None) is not None

    async def all(self) -> tuple[BlockedNumber, ...]:
        return tuple(sorted(self._blocked.values(), key=lambda b: b.blocked_at, reverse=True))

    def numbers(self) -> frozenset[NumberE164]:
        """Every blocked number (the fake directory source reads this)."""
        return frozenset(self._blocked)


@dataclass(frozen=True)
class _WriterState:
    """What a learning apply may change, saved so a failed apply can be undone."""

    reviews: dict[str, ReviewItem]
    review_dedupe_keys: set[str]
    rules: dict[RuleId, Rule]
    numbers: dict[NumberE164, ContactId]
    contacts: list[Contact]
    profile: OwnerProfile | None
    blocked: dict[NumberE164, BlockedNumber]
    replaced_by: dict[RuleId, RuleId]


class InMemoryLearningWriter:
    """LearningWriter over the fakes: checks every precondition, then applies the effects
    to the stores and restores their earlier state if any effect fails (one transaction)."""

    def __init__(
        self,
        reviews: InMemoryReviewStore,
        rules: InMemoryRuleStore,
        contacts: InMemoryContactBook,
        owner: InMemoryOwnerStore,
        blocks: InMemoryBlockStore,
    ) -> None:
        self._reviews = reviews
        self._rules = rules
        self._contacts = contacts
        self._owner = owner
        self._blocks = blocks
        self._results: dict[str, ApplyResult] = {}
        self.replaced_by = rules.replaced_by  # one table shared with edits (tests read it)
        self._created: list[Rule] = []
        self._replaced: list[RuleId] = []

    async def convert(
        self,
        call_id: CallId,
        expected: tuple[ReviewItem, ...],
        first: CreateReview | None,
    ) -> bool:
        if tuple(await self._reviews.for_call(call_id)) != expected:
            return False
        saved = self._state()
        try:
            for item in expected:
                if item.status is ReviewStatus.OPEN:
                    status = review_transition(item.status, ReviewAction.DISMISS)
                    self._reviews._items[item.review_id] = replace(
                        item,
                        status=status,
                        context={**item.context, "review_closed_reason": "converted"},
                    )
            if first is not None:
                await self._apply_effect(first)
        except BaseException:
            self._restore(saved)
            raise
        return True

    async def apply(self, plan: LearningPlan) -> ApplyResult:
        item = await self._reviews.get(plan.review_id)
        stored = self._results.get(plan.review_id)
        if item.status is ReviewStatus.APPLIED and stored is not None:
            return replace(stored, already_applied=True)
        for precondition in plan.preconditions:
            self._check(precondition)
        saved = self._state()
        self._created, self._replaced = [], []
        try:
            for effect in plan.effects:
                await self._apply_effect(effect)
        except BaseException:
            self._restore(saved)
            raise
        result = ApplyResult(tuple(self._created), tuple(self._replaced), already_applied=False)
        self._results[plan.review_id] = result
        return result

    def _check(self, precondition: Precondition) -> None:
        match precondition:
            case RuleUnchanged(expected_rule):
                if self._rules._rules.get(expected_rule.rule_id) != expected_rule:
                    raise PreconditionFailed(
                        precondition,
                        f"rule {expected_rule.rule_id} changed since the reviewed decision",
                    )
            case ReviewOpen(review_id):
                status = self._reviews._items[review_id].status
                if status is not ReviewStatus.OPEN:
                    raise PreconditionFailed(precondition, f"review {review_id} is {status}")
            case NumberUnowned(number):
                owner = self._contacts.contact_name_for(number)
                if owner is not None:
                    raise PreconditionFailed(
                        precondition, f"number {number} now belongs to {owner}"
                    )
            case NumberOwnedBy(number, contact_id):
                if self._contacts._numbers.get(number) != contact_id:
                    raise PreconditionFailed(
                        precondition, f"number {number} no longer belongs to contact {contact_id}"
                    )
            case RuleActive(rule_id):
                rule = self._rules._rules.get(rule_id)
                if rule is None or rule.status is not RuleStatus.ACTIVE:
                    raise PreconditionFailed(precondition, f"rule {rule_id} is no longer active")

    async def _apply_effect(self, effect: Effect) -> None:
        match effect:
            case ChangeRuleStatus(rule_id, action):
                await self._rules.change_status(rule_id, action, Actor.OWNER)
            case CloseCallReviews(call_id, except_review_id):
                for item in await self._reviews.for_call(call_id):
                    if item.status is ReviewStatus.OPEN and item.review_id != except_review_id:
                        status = review_transition(item.status, ReviewAction.DISMISS)
                        self._reviews._items[item.review_id] = replace(
                            item,
                            status=status,
                            context={**item.context, "review_closed_reason": "blocked"},
                        )
            case CreateReview(call_id, question, options, context, dedupe_key):
                await self._reviews.create(
                    NewReviewItem(call_id, question, options, context, dedupe_key)
                )
            case CreateRule(rule):
                await self._rules.save(rule)
                self._created.append(rule)
            case DisableRule(rule_id, replaced_by):
                await self._rules.change_status(rule_id, RuleLifecycleAction.DISABLE, Actor.OWNER)
                self.replaced_by[rule_id] = replaced_by
                self._replaced.append(rule_id)
            case SaveContact(name, number):
                await self._contacts.upsert_contacts(
                    [ContactImportRow(name, (number,), None, (), False, None)]
                )
            case AttachNumber(contact_id, number):
                owner = self._contacts.contact_name_for(number)
                try:
                    await self._contacts.attach_number(contact_id, number)
                except ValueError as error:
                    raise PreconditionFailed(
                        NumberUnowned(number), f"number {number} now belongs to {owner}"
                    ) from error
            case BlockNumber(number, origin_call_id):
                await self._blocks.block(number, origin_call_id)
            case MarkApplied(review_id, answer):
                item = self._reviews._items[review_id]
                answered = review_transition(item.status, ReviewAction.ANSWER)
                applied = review_transition(answered, ReviewAction.APPLY)
                self._reviews._items[review_id] = replace(
                    item,
                    status=applied,
                    answer=answer,
                    rule_ids=tuple(r.rule_id for r in self._created),
                )

    def _state(self) -> _WriterState:
        return _WriterState(
            dict(self._reviews._items),
            set(self._reviews._dedupe_keys),
            dict(self._rules._rules),
            dict(self._contacts._numbers),
            list(self._contacts._contacts),
            self._owner._profile,
            dict(self._blocks._blocked),
            dict(self.replaced_by),
        )

    def _restore(self, saved: _WriterState) -> None:
        self._reviews._items = saved.reviews
        self._reviews._dedupe_keys = saved.review_dedupe_keys
        self._rules._rules = saved.rules
        self._contacts._numbers = saved.numbers
        self._contacts._contacts = saved.contacts
        self._owner._profile = saved.profile
        self._blocks._blocked = saved.blocked
        self.replaced_by.clear()
        self.replaced_by.update(saved.replaced_by)


class InMemoryTraceLabels:
    def __init__(self, calls: InMemoryCallStore) -> None:
        self._calls = calls
        self._labels: list[TraceLabel] = []
        self._ids = itertools.count(1)

    async def label(
        self,
        call_id: CallId,
        verdict: Verdict,
        note: str,
        labeller: str,
        step: LabelStep | None = None,
    ) -> str:
        await self._calls.load_for_post_call(call_id)  # raises KeyError for an unknown call
        label_id = f"label-{next(self._ids)}"
        self._labels.append(
            TraceLabel(label_id, call_id, verdict, note, labeller, _WallClock().now(), step)
        )
        return label_id

    async def history(self, call_id: CallId) -> list[TraceLabel]:
        return [label for label in self._labels if label.call_id == call_id]

    async def latest(self, call_ids: Sequence[CallId]) -> dict[CallId, TraceLabel]:
        wanted = set(call_ids)
        return {
            label.call_id: label
            for label in self._labels
            if label.call_id in wanted and label.step is None
        }


@dataclass
class _JobRecord:
    job: Job
    available_at: datetime
    last_error: str | None = None
    lease_until: datetime | None = None


class InMemoryJobQueue:
    def __init__(
        self, clock: Clock | None = None, lease_seconds: float = DEFAULT_JOB_LEASE_SECONDS
    ) -> None:
        self._clock = clock or _WallClock()
        self._lease = timedelta(seconds=lease_seconds)
        self._jobs: dict[str, _JobRecord] = {}
        self._ids = itertools.count(1)

    async def enqueue(self, kind: JobKind, payload: Mapping[str, str]) -> str:
        job_id = f"job-{next(self._ids)}"
        self._jobs[job_id] = _JobRecord(
            Job(job_id, kind, dict(payload), 0, JobStatus.QUEUED, ""), self._clock.now()
        )
        return job_id

    async def claim_next(self) -> Job | DeadJob | None:
        now = self._clock.now()
        for record in self._jobs.values():
            job = record.job
            waiting = job.status in (JobStatus.QUEUED, JobStatus.RETRYING)
            expired = (
                job.status is JobStatus.RUNNING
                and record.lease_until is not None
                and record.lease_until < now
            )
            if waiting and record.available_at <= now:
                status = job_transition(job.status, JobAction.CLAIM, job.attempts)
            elif expired:
                status = job_transition(
                    job.status, JobAction.RECLAIM, job.attempts, MAX_JOB_ATTEMPTS
                )
                if status is JobStatus.DEAD:
                    record.job = replace(job, status=status)
                    record.lease_until = None
                    return DeadJob(record.job)
            else:
                continue
            record.job = replace(
                job, status=status, attempts=job.attempts + 1, lease_token=uuid.uuid4().hex
            )
            record.lease_until = now + self._lease
            return record.job
        return None

    def _leased(self, job_id: str, lease_token: str) -> _JobRecord:
        record = self._jobs.get(job_id)
        if record is None:
            raise KeyError(f"no job with id {job_id}")
        if record.job.status is not JobStatus.RUNNING or record.job.lease_token != lease_token:
            raise LeaseLost(job_id)
        return record

    async def complete(self, job_id: str, lease_token: str) -> None:
        record = self._leased(job_id, lease_token)
        status = job_transition(record.job.status, JobAction.COMPLETE, record.job.attempts)
        record.job = replace(record.job, status=status)
        record.lease_until = None

    async def fail(
        self, job_id: str, lease_token: str, error_type: str, retry_after_seconds: float
    ) -> JobStatus:
        record = self._leased(job_id, lease_token)
        status = job_transition(
            record.job.status, JobAction.FAIL, record.job.attempts, MAX_JOB_ATTEMPTS
        )
        record.job = replace(record.job, status=status)
        record.last_error = error_type
        record.lease_until = None
        record.available_at = self._clock.now() + timedelta(seconds=retry_after_seconds)
        return status

    def status_of(self, job_id: str) -> JobStatus:
        """The job's status (tests read it)."""
        return self._jobs[job_id].job.status

    def last_error_of(self, job_id: str) -> str | None:
        """The job's stored error (tests read it)."""
        return self._jobs[job_id].last_error


class InMemoryEvalScores:
    """EvalScoreStore in-memory fake, keyed by (call_id, check_name)."""

    def __init__(self) -> None:
        self._scores: dict[tuple[str, str], EvalScore] = {}

    async def save_scores(self, scores: Sequence[EvalScore]) -> None:
        for score in scores:
            self._scores[(score.call_id, score.check_name)] = score

    async def for_call(self, call_id: CallId) -> tuple[EvalScore, ...]:
        return tuple(score for (cid, _), score in sorted(self._scores.items()) if cid == call_id)


@dataclass(frozen=True)
class InMemoryStores:
    contacts: InMemoryContactBook
    owner: InMemoryOwnerStore
    rules: InMemoryRuleStore
    memory: InMemoryNumberMemory
    calls: InMemoryCallStore
    reviews: InMemoryReviewStore
    jobs: InMemoryJobQueue
    labels: InMemoryTraceLabels
    orgs: InMemoryOrgStore
    notices: InMemoryNoticeStore
    learning: InMemoryLearningWriter
    eval_scores: InMemoryEvalScores
    blocks: InMemoryBlockStore


def in_memory_stores(
    clock: Clock | None = None,
    policy: PolicyConfig | None = None,
    job_lease_seconds: float = DEFAULT_JOB_LEASE_SECONDS,
) -> InMemoryStores:
    tables = TriageTables()
    owner = InMemoryOwnerStore()
    calls = InMemoryCallStore(tables=tables, owner=owner, policy=policy)
    contacts, rules, reviews, orgs, blocks = (
        InMemoryContactBook(),
        InMemoryRuleStore(),
        InMemoryReviewStore(),
        InMemoryOrgStore(),
        InMemoryBlockStore(),
    )
    return InMemoryStores(
        contacts,
        owner,
        rules,
        InMemoryNumberMemory(tables),
        calls,
        reviews,
        InMemoryJobQueue(clock, job_lease_seconds),
        InMemoryTraceLabels(calls),
        orgs,
        InMemoryNoticeStore(tables),
        InMemoryLearningWriter(reviews, rules, contacts, owner, blocks),
        InMemoryEvalScores(),
        blocks,
    )


class InMemoryDemoReset:
    """DemoReset over the existing in-memory tables, preserving their object identities."""

    def __init__(
        self,
        stores: InMemoryStores,
        clock: Clock | None = None,
        admission: InMemoryCallAdmission | None = None,
    ) -> None:
        self._stores = stores
        self._clock = clock or _WallClock()
        self._admission = admission

    async def reset(self, contacts: Sequence[ContactImportRow]) -> ContactWriteResult:
        stores = self._stores
        if self._admission is not None:
            for slot in await self._admission.slots():  # in memory: no suspension point
                if slot.phase is not SlotPhase.FREE:
                    raise CallLive(
                        f"call slot {slot.slot_number} is held by a {slot.phase}"
                        f" {slot.transport} call or voice ticket; end it before resetting"
                    )
        cutoff = self._clock.now() - timedelta(minutes=LIVE_CALL_WINDOW_MINUTES)
        for record in stores.calls._calls.values():
            call = record.summary
            if call.ended_at is None and call.started_at > cutoff:
                raise CallLive(f"call {call.call_id} is in progress (started {call.started_at})")
        # Stage contact writes before clearing anything. No await after the staged import:
        # other tasks cannot observe a partly reset set of tables.
        staged = InMemoryContactBook()
        result = await staged.upsert_contacts(contacts)
        stores.contacts._contacts = staged._contacts
        stores.contacts._numbers = staged._numbers
        stores.contacts._ids = staged._ids
        stores.owner._profile = None
        stores.owner._setup_completed_at = None
        stores.rules._rules.clear()
        stores.rules.replaces.clear()
        stores.rules.replaced_by.clear()
        stores.calls._calls.clear()
        stores.calls._unattached_llm_calls.clear()
        stores.memory._memory.clear()
        stores.memory._recorded_calls.clear()
        tables = stores.calls._tables
        tables.notices.clear()
        tables.grants.clear()
        tables.holds.clear()
        tables.declines.clear()
        tables.known_numbers.clear()
        stores.reviews._items.clear()
        stores.reviews._dedupe_keys.clear()
        stores.learning._results.clear()
        stores.labels._labels.clear()
        stores.eval_scores._scores.clear()
        stores.orgs._orgs.clear()
        stores.orgs._keys.clear()
        stores.orgs._alias_keys.clear()
        stores.orgs._linked.clear()
        stores.blocks._blocked.clear()
        stores.jobs._jobs = {
            job_id: record
            for job_id, record in stores.jobs._jobs.items()
            if record.job.kind is not JobKind.POST_CALL
        }
        return result
