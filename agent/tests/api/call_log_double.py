"""StaticCallLog: an in-memory CallLogReader for the API route tests, plus `SeedCall`, the
stored facts of one call that both this double and the Postgres contract test start from.

It applies the Postgres adapter's views, filters, ordering and keyset cursor in Python, so
route tests see the same pages the real reader returns (checked by `call_log_contract`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from receptionist.brain.ports.call_log import (
    OwnerCallDetail,
    OwnerCallFilter,
    OwnerCallPage,
    OwnerCallRow,
    OwnerCallView,
)
from receptionist.brain.ports.read_model import JsonValue
from receptionist.brain.ports.storage import ReviewItem, StoredNotice, TurnRecord
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import EndedBy, Resolution


@dataclass(frozen=True)
class SeedCall:
    """One stored call as the tables hold it (before the owner view hides anything)."""

    call_id: str
    started_at: datetime
    number_e164: str | None = "+919800000001"
    raw_number: str = "+919800000001"
    was_answered: bool = True
    resolution: Resolution | None = Resolution.MESSAGE_SAVED
    ended_by: EndedBy | None = EndedBy.AGENT
    ended_at: datetime | None = None
    contact_name: str | None = None
    category: str | None = None
    summary_line: str | None = None
    summary: str | None = None
    importance_score: float | None = None
    saved_message: Mapping[str, JsonValue] | None = None
    cost_usd: float | None = None
    turns: tuple[TurnRecord, ...] = ()
    notices: tuple[StoredNotice, ...] = ()
    reviews: tuple[ReviewItem, ...] = ()  # in creation order

    def detail(self) -> OwnerCallDetail:
        """What the owner's call log shows for this call."""
        call_id = CallId(self.call_id)
        number = NumberE164(self.number_e164) if self.number_e164 else None
        if not self.was_answered:
            row = OwnerCallRow.blocked(call_id, self.started_at, number, self.raw_number)
            return OwnerCallDetail(row, None, None, (), (), None, ())
        row = OwnerCallRow(
            call_id=call_id,
            started_at=self.started_at,
            ended_at=self.ended_at,
            number_e164=number,
            raw_number=self.raw_number,
            contact_name=self.contact_name,
            resolution=self.resolution,
            ended_by=self.ended_by,
            category=self.category,
            summary_line=self.summary_line,
            importance_score=self.importance_score,
            has_saved_message=self.saved_message is not None,
            open_review_count=sum(r.status is ReviewStatus.OPEN for r in self.reviews),
            is_aborted=self.ended_by is EndedBy.ERROR,
            was_answered=True,
        )
        reviews = sorted(self.reviews, key=lambda r: r.status is not ReviewStatus.OPEN)
        return OwnerCallDetail(
            row=row,
            summary=self.summary,
            saved_message=self.saved_message,
            turns=tuple(sorted(self.turns, key=lambda t: t.turn_seq)),
            notices=tuple(sorted(self.notices, key=lambda n: (n.created_at, n.notice_id))),
            cost_usd=self.cost_usd,
            reviews=tuple(reviews),
        )


class StaticCallLog:
    def __init__(self, calls: Sequence[SeedCall] = ()) -> None:
        self._details = {CallId(call.call_id): call.detail() for call in calls}

    async def owner_calls(self, filters: OwnerCallFilter) -> OwnerCallPage:
        matching = sorted(
            (d.row for d in self._details.values() if _matches(d.row, filters)),
            key=lambda row: (row.started_at, row.call_id),
            reverse=True,
        )
        page = tuple(matching[: filters.limit])
        has_more = len(matching) > filters.limit
        next_before = (page[-1].started_at, page[-1].call_id) if has_more else None
        return OwnerCallPage(page, next_before)

    async def owner_call(self, call_id: CallId) -> OwnerCallDetail:
        try:
            return self._details[call_id]
        except KeyError:
            raise KeyError(f"no call with id {call_id}") from None


def _matches(row: OwnerCallRow, filters: OwnerCallFilter) -> bool:
    match filters.view:
        case OwnerCallView.ANSWERED:
            in_view = row.was_answered
        case OwnerCallView.BLOCKED:
            in_view = not row.was_answered
        case OwnerCallView.ALL:
            in_view = True
    return (
        in_view
        and (filters.resolution is None or row.resolution == filters.resolution)
        and (not filters.needs_review or row.open_review_count > 0)
        and (filters.before is None or (row.started_at, row.call_id) < filters.before)
    )
