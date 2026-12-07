"""Storage ports and the records that cross them."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from receptionist.core.call import events as call_events
from receptionist.core.call.commands import CallEnded
from receptionist.core.ids import CallId, ContactId, NumberE164, OrgId, RuleId
from receptionist.core.learning_plan import EMERGENCY_NO_BLOCK as EMERGENCY_NO_BLOCK
from receptionist.core.learning_plan import EMERGENCY_YES as EMERGENCY_YES
from receptionist.core.learning_plan import ApplyResult, LearningPlan
from receptionist.core.learning_plan import ReviewAnswer as ReviewAnswer
from receptionist.core.learning_plan import ReviewItem as ReviewItem
from receptionist.core.lifecycles import Actor, JobStatus, RuleLifecycleAction
from receptionist.core.models import (
    Contact,
    EndedBy,
    NumberMemory,
    OwnerMode,
    OwnerProfile,
    Resolution,
    Rule,
    RuleScope,
)
from receptionist.core.orgs import Org
from receptionist.core.review_flow import CreateReview
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import (
    MessageBrief,
    ModeSource,
    NoticeChoice,
    NoticeKind,
    SavedMessage,
)

# --- storage errors (runtime design §7.4) -------------------------------------------------


class StorageError(Exception):
    """A store couldn't complete a write or read. Adapters raise only the two kinds below."""


class TransientStorageError(StorageError):
    """The store may succeed if asked again: connection lost, timeout, deadlock, serialisation."""


class PermanentStorageError(StorageError):
    """Asking again can't help: constraint, foreign-key or type violation, or an unknown call."""


# --- contacts and names -------------------------------------------------------------------


@dataclass(frozen=True)
class NameTokenEntry:
    token: str
    is_name: bool
    devanagari: str | None
    spoken_form: str
    phonetic_key: str
    source: str


@dataclass(frozen=True)
class ContactImportRow:
    display_name: str
    numbers_e164: tuple[NumberE164, ...]
    relationship: str | None
    tags: tuple[str, ...]
    is_vip: bool
    notes: str | None


@dataclass(frozen=True)
class ContactWriteResult:
    imported: int
    updated: int
    duplicate_numbers: tuple[NumberE164, ...]


class ContactDirectory(Protocol):
    async def find_by_number(self, number_e164: NumberE164) -> Contact | None: ...
    async def find_by_name(self, name: str, limit: int = 10) -> list[Contact]: ...
    async def keyterms(self, limit: int) -> list[str]: ...


@dataclass(frozen=True)
class ContactEdit:
    """An owner's edit of one contact (Rules & Memory, web design §5.7). Numbers are not
    edited here: a number moves only through import or a review answer."""

    display_name: str
    relationship: str | None
    tags: tuple[str, ...]
    is_vip: bool
    notes: str | None
    spoken_form_override: str | None  # None: say the name from its tokens


class ContactWriter(Protocol):
    async def upsert_contacts(self, rows: Sequence[ContactImportRow]) -> ContactWriteResult: ...
    async def attach_number(self, contact_id: ContactId, number_e164: NumberE164) -> None: ...
    async def set_vip(self, contact_id: ContactId, is_vip: bool) -> None:
        """Star or unstar one contact, changing nothing else. Raises KeyError naming an
        unknown contact."""
        ...

    async def update_contact(self, contact_id: ContactId, edit: ContactEdit) -> None:
        """Replace the contact's editable fields (and its name tokens when the name changes).
        Raises KeyError naming an unknown contact, ValueError for a blank display name."""
        ...


class NameTokenStore(Protocol):
    async def known(self, tokens: Sequence[str]) -> set[str]: ...
    async def save(self, entries: Sequence[NameTokenEntry]) -> None: ...
    async def devanagari_for(self, tokens: Sequence[str]) -> Mapping[str, str]:
        """Stored nonempty Devanagari forms by token; unknown/untransliterated tokens absent."""
        ...

    async def update_forms(self, token: str, devanagari: str | None, spoken_form: str) -> None:
        """The owner's fix of how a name token is written and said (spec §7.9): one row, so
        every contact sharing the token changes; recorded with source `owner`. Raises
        KeyError naming an unknown token, ValueError for a blank spoken form."""
        ...


class OwnerStore(Protocol):
    async def save_answers(self, answers: OwnerProfile) -> OwnerProfile:
        """Atomically save onboarding fields only, preserving current mode and precedence.
        Creates a Normal owner when absent; returns the profile actually stored."""
        ...

    async def get_profile(self) -> OwnerProfile: ...
    async def save_profile(self, profile: OwnerProfile) -> None: ...
    async def create_if_absent(self, profile: OwnerProfile) -> bool:
        """Save the profile only if none exists (the owner's answers are never overwritten).
        Returns whether it was created."""
        ...

    async def set_mode(
        self,
        mode: OwnerMode,
        source: ModeSource,
        expires_at: datetime | None,
        only_if_source: ModeSource | None,
    ) -> bool:
        """Set the owner's mode. With `only_if_source`, only while the current source is that
        one (a keep/revert after the owner already changed it is refused): returns whether it
        was set. Raises `ValueError` for an automatic mode without `expires_at`."""
        ...

    async def setup_completed_at(self) -> datetime | None:
        """When onboarding finished (redesign spec §6); None before, or with no profile."""
        ...

    async def mark_setup_complete(self) -> None:
        """Record that onboarding finished. Raises LookupError when no profile is saved."""
        ...


# --- rules and memory ---------------------------------------------------------------------


@dataclass(frozen=True)
class RuleSet:
    number_rules: tuple[Rule, ...]
    contact_rules: tuple[Rule, ...]
    word_rules: tuple[Rule, ...]  # every active word rule: any call may say the word


class RuleStore(Protocol):
    async def for_caller(
        self, number_e164: NumberE164 | None, contact_id: ContactId | None
    ) -> RuleSet:
        """Active rules on this number and contact, and every active word rule."""
        ...

    async def for_target(self, scope: RuleScope, target: str) -> tuple[Rule, ...]:
        """Active rules with exactly this scope and target (a word target as stored)."""
        ...

    async def save(self, rule: Rule) -> None: ...

    async def save_proposal(self, rule: Rule) -> Rule:
        """Atomically reuse an active or proposed standalone rule with the same scope,
        target and action, preferring active; otherwise insert the proposed rule.
        Disabled rules and replacement drafts are not reused. Reject non-proposed input.
        """
        ...

    async def change_status(
        self, rule_id: RuleId, action: RuleLifecycleAction, actor: Actor
    ) -> Rule: ...
    async def get(self, rule_id: RuleId) -> Rule:
        """The rule in any status. Raises KeyError naming the id if it doesn't exist."""
        ...

    async def save_replacement(self, replacement: Rule, replaces: RuleId) -> None:
        """An owner's edit (web design §5.7): in one transaction, disable any earlier proposed
        replacement of `replaces` (as the owner), then insert `replacement` with `replaces`
        set. The rule being replaced is left exactly as it is. Raises KeyError if `replaces`
        doesn't exist, ValueError if `replacement` isn't proposed. IllegalLifecycleTransition
        refuses an already replaced target or a pending/discarded replacement target."""
        ...

    async def confirm_replacement(self, replacement_id: RuleId) -> tuple[Rule, Rule]:
        """Swap in a proposed replacement in one transaction, returning (new, old): the
        replacement goes proposed → active (owner); the old rule, if active or proposed,
        goes → disabled, and stays disabled if it already was; the old rule's `replaced_by`
        is set and the new rule's `replaces` cleared. Raises KeyError when the rule doesn't
        exist or isn't a pending replacement, `IllegalLifecycleTransition` when it isn't
        proposed or its ancestor was replaced (a stale owner action)."""
        ...

    async def delete(self, rule_id: RuleId) -> Rule:
        """Hard-delete the rule (and its pending or discarded replacements), returning its
        snapshot. Raises KeyError naming the id if it doesn't exist."""
        ...


@dataclass(frozen=True)
class MemoryUpdate:
    number_e164: NumberE164
    identity_claim: str | None
    org_name: str | None
    resolution: Resolution  # becomes `last_resolution`


class OrgStore(Protocol):
    """Companies as entities with confirmed aliases (spec §7.8). Every method is idempotent;
    a method naming a company that doesn't exist raises `KeyError`."""

    async def get_or_create(self, name: str) -> Org:
        """The company with this name's key (`normalise_org_name`), created if new. Raises
        `ValueError` when the name has no key."""
        ...

    async def add_alias(self, org_id: OrgId, alias: str) -> None:
        """Confirm an alias. Raises `AliasRejectedError(TAKEN)` when its key is another
        company's name or alias (aliases are unique across companies)."""
        ...

    async def reject_alias(self, org_id: OrgId, alias: str) -> None:
        """Remember a variant the owner said isn't this company (stored by its key)."""
        ...

    async def disable_alias_questions(self, org_id: OrgId) -> None:
        """The owner's "never suggest": no more alias questions about this company."""
        ...

    async def link_number(self, org_id: OrgId, number_e164: NumberE164) -> None:
        """Record that post-call learned this number's company (`orgs.linked_numbers`). A
        learned fact shown to the owner, never a rule (N7)."""
        ...

    async def all(self) -> tuple[Org, ...]:
        """Every company with its confirmed aliases, by name key."""
        ...


@dataclass(frozen=True)
class BlockedNumber:
    number_e164: NumberE164
    blocked_at: datetime
    origin_call_id: CallId | None  # the call the owner blocked it from, if any


class BlockStore(Protocol):
    """The owner's manual block list: a blocked number is never answered, above every rule
    (owner, 2026-11-18). Every method is idempotent."""

    async def block(self, number_e164: NumberE164, origin_call_id: CallId | None) -> None:
        """Block the number; an already blocked number keeps its first record."""
        ...

    async def unblock(self, number_e164: NumberE164) -> bool:
        """Unblock the number. Returns whether it was blocked."""
        ...

    async def all(self) -> tuple[BlockedNumber, ...]:
        """Every blocked number, most recently blocked first."""
        ...


class NumberMemoryStore(Protocol):
    async def get(self, number_e164: NumberE164) -> NumberMemory | None:
        """The number's memory, with its pending item (from unseen, unsuperseded notices),
        forward grant and decline hold."""
        ...

    async def record_call(self, call_id: CallId, update: MemoryUpdate) -> None:
        """Post-call's update, applied once per call (a retry for the same call changes
        nothing). Never touches the grant or hold."""
        ...

    async def forget(self, number_e164: NumberE164) -> bool:
        """The owner's "Forget this number": delete its memory, including any forward grant
        and decline hold. Returns whether there was anything to forget."""
        ...


# --- owner notices --------------------------------------------------------------------------


@dataclass(frozen=True)
class StoredNotice:
    notice_id: str
    call_id: CallId | None
    number_e164: str | None
    kind: NoticeKind
    text: str
    flags: tuple[str, ...]
    brief: MessageBrief | None
    options: tuple[NoticeChoice, ...]
    created_at: datetime
    seen_at: datetime | None
    superseded_at: datetime | None
    response: NoticeChoice | None
    response_reply: str | None = None


class NoticeStore(Protocol):
    """Owner notices (spec §7.5). The call's notices are written by `CallStore.finish_call`."""

    async def list_unseen(self) -> tuple[StoredNotice, ...]:
        """Unseen, unsuperseded notices, newest first."""
        ...

    async def get(self, notice_id: str) -> StoredNotice:
        """Raises KeyError naming the notice if it doesn't exist."""
        ...

    async def mark_seen(self, notice_id: str) -> None: ...

    async def record_response(
        self, notice_id: str, choice: NoticeChoice, *, reply: str | None = None
    ) -> StoredNotice:
        """Record the owner's answer (and mark the notice seen)."""
        ...

    async def create_system(self, key: str, text: str) -> None:
        """A `system` notice, idempotent on `key`."""
        ...


# --- calls --------------------------------------------------------------------------------


type LoggedEvent = call_events.Event


class Speaker(StrEnum):
    CALLER = "caller"
    AGENT = "agent"


class EntryPoint(StrEnum):
    TEXT = "text"
    TEXT_WEB = "text_web"
    VOICE_CONSOLE = "voice_console"
    VOICE_ROOM = "voice_room"
    SCRIPTED = "scripted"


@dataclass(frozen=True)
class NewCall:
    call_id: CallId  # chosen by the runtime before the row exists (runtime design §8)
    number_e164: NumberE164 | None
    raw_number: str
    contact_id: ContactId | None
    config_version: str
    started_at: datetime
    entry_point: EntryPoint


@dataclass(frozen=True)
class StoredEvent:
    event_id: str
    kind: str
    payload: Mapping[str, object]
    occurred_at: datetime | None


@dataclass(frozen=True)
class TurnRecord:
    turn_seq: int  # per-call write order and idempotency key; caller and agent share turn_index
    turn_index: int
    speaker: Speaker
    text: str
    language: str
    was_interrupted: bool
    latency_ms: Mapping[str, int]


@dataclass(frozen=True)
class FinishResult:
    mode_notices: tuple[OwnerNotice, ...]  # inserted by this finish; push each once


@dataclass(frozen=True)
class DecisionRecord:
    decision_seq: int  # per-call write order and idempotency key
    turn_index: int
    goal: str
    say_hint: str
    rules_fired: tuple[str, ...]
    identity_status: str
    verification: str
    risk_score: float
    risk_flags: tuple[str, ...]  # red flags only (identity design §3.8)
    purpose: str | None
    purpose_confidence: float | None
    conflicting_rules: tuple[str, ...] = ()
    weak_signals: tuple[str, ...] = ()  # recorded for review details; never decide anything
    relationship: str | None = None  # triage (spec §9 decisions)
    need: str | None = None
    importance: float | None = None
    mode: str | None = None
    actions: tuple[str, ...] = ()  # action names, e.g. ("save_message", "end_call")


@dataclass(frozen=True)
class LlmCallRecord:
    """One LLM call as the trace reader shows it: what was asked, what came back, how it went."""

    llm_call_id: str  # set when the record is built, so a retried write can't duplicate it
    role: str
    model: str
    prompt_version: str
    config_version: str | None
    system_text: str
    messages: tuple[Mapping[str, str], ...]
    output: Mapping[str, object] | str | None
    result: str
    stop_reason: str | None
    latency_ms: int
    first_token_ms: int | None
    tokens_in: int
    tokens_out: int
    cache_read_tokens: int
    fallback_used: bool
    started_at: datetime


@dataclass(frozen=True)
class CallSummary:
    call_id: CallId
    number_e164: NumberE164 | None
    raw_number: str
    contact_id: ContactId | None
    config_version: str
    started_at: datetime
    ended_at: datetime | None
    resolution: Resolution | None
    ended_by: EndedBy | None
    was_answered: bool
    entry_point: EntryPoint


@dataclass(frozen=True)
class CallBundle:
    call: CallSummary
    turns: tuple[TurnRecord, ...]
    decisions: tuple[DecisionRecord, ...]
    events: tuple[StoredEvent, ...]
    llm_calls: tuple[LlmCallRecord, ...]
    saved_message: SavedMessage | None = None  # from `save_message` during the call


@dataclass(frozen=True)
class PostCallReport:
    summary_line: str
    summary: str
    category: str
    resolution: Resolution  # as the call's finish stored it; post-call never changes it
    entities: Mapping[str, str]
    cost_usd: float


@dataclass(frozen=True)
class StoredAnalysis:
    """Post-call's checkpoint: the model's validated analysis as JSON, and the prompt
    version it was produced with (reused only while that version is current)."""

    analysis: Mapping[str, object]
    prompt_version: str


class CallStore(Protocol):
    """The call-path writes (`create`, the four appends, `finish_call`) are idempotent by key
    (call id, event id, turn_seq, decision_seq, llm_call_id), so a retry after an unknown
    result is safe. They, and the reads, raise store failures only as `TransientStorageError`
    or `PermanentStorageError`; a read of an unknown call raises KeyError."""

    async def create(self, call: NewCall) -> None: ...
    async def append_event(self, call_id: CallId, event: LoggedEvent) -> None: ...
    async def append_turn(self, call_id: CallId, turn: TurnRecord) -> None: ...
    async def append_decision(self, call_id: CallId, decision: DecisionRecord) -> None: ...
    async def append_llm_call(self, call_id: CallId | None, record: LlmCallRecord) -> None: ...
    async def unattached_llm_calls(self, limit: int) -> list[LlmCallRecord]: ...
    async def finish_call(self, call_id: CallId, ended: CallEnded) -> FinishResult:
        """In one transaction (spec §7.5): the call row (resolution, ended_by, importance),
        the call notices (idempotent by key), superseding a used grant's
        earlier notices, the grant write, the decline hold, and, for an owner decline, the
        decline record and the automatic mode step under the owner row's lock. Returns the
        mode notices it inserted (none on a retry). Raises PermanentStorageError for an
        unknown call; nothing is written then."""
        ...

    async def load_for_post_call(self, call_id: CallId) -> CallBundle: ...
    async def save_message(self, call_id: CallId, saved: SavedMessage) -> None:
        """Upsert the call's message (one per call; a changed brief replaces it). Idempotent.
        Raises PermanentStorageError for an unknown call."""
        ...

    async def save_post_call(self, call_id: CallId, report: PostCallReport) -> None: ...
    async def load_analysis(self, call_id: CallId) -> StoredAnalysis | None:
        """The call's saved post-call analysis, if any. KeyError for an unknown call."""
        ...

    async def save_analysis(self, call_id: CallId, stored: StoredAnalysis) -> None:
        """Save (or replace) the call's post-call analysis. KeyError for an unknown call."""
        ...


# --- reviews and jobs ---------------------------------------------------------------------


@dataclass(frozen=True)
class NewReviewItem:
    call_id: CallId
    question: str
    options: tuple[str, ...]
    context: Mapping[str, str]
    dedupe_key: str | None = None
    """At most one review per key, ever (an alias question: one per company per day)."""


class ReviewStore(Protocol):
    async def create(self, item: NewReviewItem) -> str | None:
        """The new review's id, or None when a review with its `dedupe_key` already exists
        (nothing is written then)."""
        ...

    async def get(self, review_id: str) -> ReviewItem: ...
    async def for_call(self, call_id: CallId) -> list[ReviewItem]: ...
    async def conversion_calls(self) -> list[CallId]: ...
    async def answer(self, review_id: str, answer: ReviewAnswer) -> ReviewItem: ...
    async def mark_applied(self, review_id: str) -> None: ...
    async def list_open(self) -> list[ReviewItem]: ...
    async def false_emergency_rate(self) -> tuple[int, int]:
        """(answered "not an emergency", answered either way) over every "Was it really an
        emergency?" review (spec §7.7); "no change" counts toward neither."""
        ...


class LearningWriter(Protocol):
    """Applies a review answer's plan (`core/learning_plan.py`) in one transaction."""

    async def convert(
        self,
        call_id: CallId,
        expected: tuple[ReviewItem, ...],
        first: CreateReview | None,
    ) -> bool:
        """Atomically dismiss only unanswered old items and insert the next sequence step.
        Return False if the recorded reviews changed since they were read; write nothing.
        Answered records and their effects are never replayed or rewritten."""
        ...

    async def apply(self, plan: LearningPlan) -> ApplyResult:
        """Lock the review. If it's already applied, return its stored result with
        `already_applied=True` and write nothing. Otherwise check every precondition under
        lock (a failure raises `PreconditionFailed` naming what changed, and nothing is
        written), apply the effects in order, and store the result on the review. A unique
        violation (an alias taken) is a `PreconditionFailed`; a missing contact, rule or
        company raises KeyError. Statuses change only through the lifecycle functions."""
        ...


class JobKind(StrEnum):
    POST_CALL = "post_call"
    TRANSLITERATE = "transliterate"


@dataclass(frozen=True)
class Job:
    job_id: str
    kind: JobKind
    payload: Mapping[str, str]
    attempts: int
    status: JobStatus
    lease_token: str  # this claim's fencing token; complete/fail must present it


@dataclass(frozen=True)
class DeadJob:
    """An expired running job already at the attempt limit: marked dead by `claim_next`,
    returned so the worker can run its kind's on-dead handler (review S2)."""

    job: Job


class LeaseLost(Exception):
    """The job's lease expired and another claim took it (or it already finished): this
    worker's complete/fail was refused and changed nothing."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"job {job_id}: lease lost; another worker holds it or it finished")
        self.job_id = job_id


class JobQueue(Protocol):
    async def enqueue(self, kind: JobKind, payload: Mapping[str, str]) -> str: ...
    async def claim_next(self) -> Job | DeadJob | None:
        """The next ready job, leased for `job_lease_seconds` under a new token, attempts + 1:
        queued, retrying past its backoff, or running with an expired lease (a crashed
        worker; RECLAIM). An expired job already at the limit is marked dead: `DeadJob`."""
        ...

    async def complete(self, job_id: str, lease_token: str) -> None:
        """Raises `LeaseLost` unless this token still holds the job's lease."""
        ...

    async def fail(
        self, job_id: str, lease_token: str, error_type: str, retry_after_seconds: float
    ) -> JobStatus:
        """Store the error type only (never caller-derived text). Raises `LeaseLost` unless
        this token still holds the job's lease."""
        ...


# --- trace labels (eval guide: a human marks each call pass/fail with a note) -------------


class Verdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"


class StepKind(StrEnum):
    """Which part of a call a step label is about (redesign spec §9)."""

    TURN = "turn"  # a caller or agent line: `call_turns.turn_seq`
    SCREENING = "screening"  # a screening event: `call_events.event_id`
    DECISION = "decision"  # `decisions.decision_seq`
    LLM_CALL = "llm_call"  # `llm_calls.llm_call_id`
    POST_CALL = "post_call"  # the post-call output; ref "post_call"


@dataclass(frozen=True)
class LabelStep:
    kind: StepKind
    ref: str


@dataclass(frozen=True)
class TraceLabel:
    label_id: str
    call_id: CallId
    verdict: Verdict
    note: str
    labeller: str
    created_at: datetime
    step: LabelStep | None = None  # None: the call's verdict


class TraceLabelStore(Protocol):
    async def label(
        self,
        call_id: CallId,
        verdict: Verdict,
        note: str,
        labeller: str,
        step: LabelStep | None = None,
    ) -> str:
        """Append a label for the call, or for one step of it. Raises KeyError for an
        unknown call."""
        ...

    async def history(self, call_id: CallId) -> list[TraceLabel]: ...
    async def latest(self, call_ids: Sequence[CallId]) -> dict[CallId, TraceLabel]:
        """The latest call verdict per call (step labels are not verdicts)."""
        ...


# --- eval scores (Plan 4, eval framework) -------------------------------------------------


class CheckVerdict(StrEnum):
    """The outcome of one eval check."""

    PASS = "pass"
    FAIL = "fail"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class EvalScore:
    """A persisted eval score for one call."""

    score_id: str
    call_id: CallId
    check_name: str
    verdict: CheckVerdict
    detail: str
    scored_at: datetime


class EvalScoreStore(Protocol):
    """Saves and retrieves eval scores for calls."""

    async def save_scores(self, scores: Sequence[EvalScore]) -> None:
        """Save eval scores for one or more calls. Upserts on (call_id, check_name)."""
        ...

    async def for_call(self, call_id: CallId) -> tuple[EvalScore, ...]:
        """All scores for a call, ordered by check_name."""
        ...
