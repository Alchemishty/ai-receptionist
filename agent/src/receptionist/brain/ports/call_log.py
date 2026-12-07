"""The owner's call log read port (web design §5.6): the owner's view of calls, separate from
the trace reader's `CallReadModel`.

Blocked attempts appear only as the minimal record spec A6 allows: time, number and
`blocked`. Every other field of a blocked row is empty, and its detail carries no transcript,
notices or reviews.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from receptionist.brain.ports.read_model import MAX_LIST_LIMIT, JsonValue
from receptionist.brain.ports.storage import ReviewItem, StoredNotice, TurnRecord
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import EndedBy, Resolution


class OwnerCallView(StrEnum):
    ANSWERED = "answered"  # answered calls (the default)
    BLOCKED = "blocked"  # blocked numbers' attempts, as minimal records (spec A6)
    ALL = "all"


@dataclass(frozen=True)
class OwnerCallFilter:
    view: OwnerCallView = OwnerCallView.ANSWERED
    resolution: Resolution | None = None
    needs_review: bool = False  # only calls with at least one open review
    before: tuple[datetime, CallId] | None = None  # keyset: (started_at, call_id) of last row
    limit: int = 50

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= MAX_LIST_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}, got {self.limit}")
        if self.before is not None and self.before[0].utcoffset() is None:
            raise ValueError(f"before must be timezone-aware (UTC), got naive {self.before[0]}")


@dataclass(frozen=True)
class OwnerCallRow:
    call_id: CallId
    started_at: datetime
    ended_at: datetime | None  # None: unfinished (crashed or still live)
    number_e164: NumberE164 | None
    raw_number: str
    contact_name: str | None
    resolution: Resolution | None
    ended_by: EndedBy | None
    category: str | None
    summary_line: str | None
    importance_score: float | None
    has_saved_message: bool
    open_review_count: int
    is_aborted: bool  # `ended_by = error`: stored unresolved/error (L32)
    was_answered: bool  # False: a blocked attempt, shown as a minimal record (A6)

    @classmethod
    def blocked(
        cls,
        call_id: CallId,
        started_at: datetime,
        number_e164: NumberE164 | None,
        raw_number: str,
    ) -> OwnerCallRow:
        """The minimal record spec A6 allows for a blocked attempt: time, number, blocked."""
        return cls(
            call_id=call_id,
            started_at=started_at,
            ended_at=None,
            number_e164=number_e164,
            raw_number=raw_number,
            contact_name=None,
            resolution=Resolution.BLOCKED,
            ended_by=None,
            category=None,
            summary_line=None,
            importance_score=None,
            has_saved_message=False,
            open_review_count=0,
            is_aborted=False,
            was_answered=False,
        )


@dataclass(frozen=True)
class OwnerCallPage:
    rows: tuple[OwnerCallRow, ...]  # `started_at DESC, call_id DESC`
    next_before: tuple[datetime, CallId] | None  # None when no more rows


@dataclass(frozen=True)
class OwnerCallDetail:
    row: OwnerCallRow
    summary: str | None
    saved_message: Mapping[str, JsonValue] | None  # as stored by `save_message`
    turns: tuple[TurnRecord, ...]  # the transcript as heard, by `turn_seq`
    notices: tuple[StoredNotice, ...]  # by `created_at`, then `notice_id`
    cost_usd: float | None  # saved by post-call; None until it runs (L44)
    reviews: tuple[ReviewItem, ...]  # every review for the call, open first


class CallLogReader(Protocol):
    async def owner_calls(self, filters: OwnerCallFilter) -> OwnerCallPage:
        """One page of the owner's calls after `before`, newest first."""
        ...

    async def owner_call(self, call_id: CallId) -> OwnerCallDetail:
        """Raises KeyError naming the call id when it doesn't exist. A blocked call's detail
        is its minimal row with no summary, message, turns, notices, cost or reviews."""
        ...
