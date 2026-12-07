"""The trace reader's read-only port: every stored call, listed and opened in full.

Read DTOs only. JSON columns cross as stored (`JsonValue`): the reader never decodes event
payloads with the event codec, so old-format events still display (L40).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from receptionist.brain.ports.live import RingStatus
from receptionist.brain.ports.storage import (
    DecisionRecord,
    EntryPoint,
    EvalScore,
    LlmCallRecord,
    StoredNotice,
    TraceLabel,
    TurnRecord,
)
from receptionist.core.ids import CallId, ContactId, NumberE164
from receptionist.core.models import EndedBy, Resolution

type JsonValue = str | int | float | bool | Sequence[JsonValue] | Mapping[str, JsonValue] | None

MAX_LIST_LIMIT = 200


class LabelFilter(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNLABELLED = "unlabelled"
    HAS_FAIL = "has_fail"  # the call verdict or any step's latest label is fail


def _require_aware(value: datetime | None, field_name: str) -> None:
    if value is not None and value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware (UTC), got naive {value}")


@dataclass(frozen=True)
class CallListFilter:
    resolution: Resolution | None = None
    category: str | None = None
    label: LabelFilter | None = None  # by the call's latest label
    entry_point: EntryPoint | None = None
    config_version: str | None = None
    started_from: datetime | None = None  # inclusive, UTC
    started_to: datetime | None = None  # exclusive, UTC
    before: tuple[datetime, CallId] | None = None  # keyset: (started_at, call_id) of last row
    limit: int = 50

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= MAX_LIST_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}, got {self.limit}")
        _require_aware(self.started_from, "started_from")
        _require_aware(self.started_to, "started_to")
        _require_aware(self.before[0] if self.before else None, "before")


@dataclass(frozen=True)
class CallListRow:
    call_id: CallId
    started_at: datetime
    ended_at: datetime | None  # None: unfinished (crashed or still live)
    number_e164: NumberE164 | None
    raw_number: str
    contact_id: ContactId | None
    contact_name: str | None
    resolution: Resolution | None
    ended_by: EndedBy | None
    was_answered: bool
    category: str | None
    summary_line: str | None
    importance_score: float | None
    cost_usd: float | None
    config_version: str
    turn_count: int
    latest_label: TraceLabel | None  # the latest call verdict (step labels excluded)
    entry_point: EntryPoint
    labelled_steps: int = 0  # distinct steps with a label (redesign spec §9)
    has_failed_step: bool = False  # some step's latest label is fail


@dataclass(frozen=True)
class CallListPage:
    rows: tuple[CallListRow, ...]
    next_before: tuple[datetime, CallId] | None  # None when no more rows


@dataclass(frozen=True)
class SpanRow:
    span_id: str
    parent_span_id: str | None
    name: str
    attributes: Mapping[str, JsonValue]
    started_at: datetime
    ended_at: datetime | None
    error: str | None


@dataclass(frozen=True)
class NoticeRow:
    notice_id: str
    kind: str
    text: str
    flags: tuple[str, ...]
    created_at: datetime
    seen_at: datetime | None
    superseded_at: datetime | None


@dataclass(frozen=True)
class RawEvent:
    event_id: str
    kind: str
    payload: Mapping[str, JsonValue]  # as stored; never decoded with the event codec
    occurred_at: datetime | None
    seq: int


@dataclass(frozen=True)
class CallTrace:
    call: CallListRow
    summary: str | None
    entities: Mapping[str, JsonValue] | None
    saved_message: Mapping[str, JsonValue] | None
    importance_reasons: JsonValue | None
    relationship: str | None
    need: str | None
    turns: tuple[TurnRecord, ...]  # ordered by seq
    decisions: tuple[DecisionRecord, ...]  # ordered by seq
    events: tuple[RawEvent, ...]  # ordered by seq, payload as stored
    llm_calls: tuple[LlmCallRecord, ...]  # ordered by seq
    spans: tuple[SpanRow, ...]  # ordered by started_at, then span_id
    notices: tuple[NoticeRow, ...]  # ordered by created_at
    labels: tuple[TraceLabel, ...]  # history, oldest first
    eval_scores: tuple[EvalScore, ...] = ()  # from eval_scores table


@dataclass(frozen=True)
class ActiveRing:
    ring_id: str
    call_id: CallId
    attempt: int
    card: Mapping[str, JsonValue]
    status: RingStatus
    created_at: datetime
    answered_at: datetime | None
    call_resolution: Resolution | None
    call_ended_by: EndedBy | None
    call_ended_at: datetime | None


@dataclass(frozen=True)
class PickerContact:
    contact_id: str
    display_name: str
    numbers_e164: tuple[str, ...]  # sorted; empty for a contact without a phone


@dataclass(frozen=True)
class CallTranscript:
    call_id: CallId
    turns: tuple[TurnRecord, ...]  # in write order (`turn_seq`)
    resolution: Resolution | None  # None while the call is live
    ended_by: EndedBy | None
    ended_at: datetime | None
    # The latest decision for each turn, by turn index (redesign spec §7, Behind the scenes).
    decisions: tuple[DecisionRecord, ...] = ()


REVIEW_SAID_MAX_CHARS = 240  # a review card quotes the caller, never a whole transcript


@dataclass(frozen=True)
class ReviewCaller:
    """Who a review question is about, from its call (redesign spec §8.1)."""

    call_id: CallId
    number_e164: NumberE164 | None
    said: str | None  # the caller's longest line, cut to REVIEW_SAID_MAX_CHARS
    resolution: Resolution | None
    call_count: int | None  # from number memory; None for an unknown or withheld number
    called_at: datetime


class CallReadModel(Protocol):
    async def active_rings(self, since: datetime) -> tuple[ActiveRing, ...]:
        """Rings created after since (aware UTC), newest first, with the call's current outcome."""
        ...

    async def recent_notices(self, seen_since: datetime, limit: int) -> tuple[StoredNotice, ...]:
        """Unsuperseded notices that are unseen, or were seen after `seen_since` (aware UTC):
        newest first (`created_at DESC, notice_id DESC`), at most `limit` (1..MAX_LIST_LIMIT)."""
        ...

    async def review_callers(self, call_ids: Sequence[CallId]) -> dict[CallId, ReviewCaller]:
        """The caller block for each existing call among `call_ids`; missing calls are left
        out."""
        ...

    async def worker_last_seen(self, agent_name: str) -> datetime | None:
        """The newest heartbeat of any worker for `agent_name`, or None if none was seen."""
        ...

    async def contacts_for_picker(self) -> tuple[PickerContact, ...]:
        """Every contact with its numbers, by display name (case-insensitive), then id."""
        ...

    async def call_transcript(self, call_id: CallId) -> CallTranscript:
        """The call's stored turns and outcome. Raises KeyError naming an unknown call id."""
        ...

    async def list_calls(self, filters: CallListFilter) -> CallListPage:
        """Calls newest first (`started_at DESC, call_id DESC`), one page after `before`."""
        ...

    async def call_trace(self, call_id: CallId) -> CallTrace:
        """Raises KeyError naming the call id when it doesn't exist."""
        ...


def check_recent_notices_args(seen_since: datetime, limit: int) -> None:
    """Shared input checks for `CallReadModel.recent_notices` implementations."""
    if seen_since.utcoffset() is None:
        raise ValueError("seen_since: expected timezone-aware UTC timestamp")
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValueError(f"limit: expected 1..{MAX_LIST_LIMIT}, got {limit}")
