"""In-memory owner notices, forward grants, decline holds and owner declines: the tables the
call's finish writes and the number facts and notice list read (triage Task 9)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from receptionist.brain.ports.storage import StoredNotice
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import (
    DeclineHold,
    ForwardGrant,
    NoticeChoice,
    NoticeKind,
    PendingKind,
)


@dataclass
class TriageTables:
    """Shared by the fake call, memory, notice and owner stores, as one database is."""

    notices: dict[str, StoredNotice] = field(default_factory=dict)  # by notice id
    grants: dict[str, ForwardGrant] = field(default_factory=dict)  # by number
    holds: dict[str, DeclineHold] = field(default_factory=dict)  # by number
    declines: dict[CallId, datetime] = field(default_factory=dict)  # by call id
    known_numbers: set[str] = field(default_factory=set)  # numbers with a memory row

    def insert(self, notice: OwnerNotice, call_id: CallId | None, at: datetime) -> bool:
        """Insert unless the key exists (ON CONFLICT DO NOTHING); returns whether inserted."""
        if notice.notice_key in self.notices:
            return False
        self.notices[notice.notice_key] = StoredNotice(
            notice.notice_key,
            call_id,
            notice.number_e164,
            notice.kind,
            notice.text,
            notice.flags,
            notice.brief,
            notice.options,
            at,
            None,
            None,
            None,
        )
        return True

    def supersede(self, call_id: CallId, at: datetime) -> None:
        for key, notice in self.notices.items():
            if (
                notice.call_id == call_id
                and notice.seen_at is None
                and notice.superseded_at is None
            ):
                self.notices[key] = replace(notice, superseded_at=at)

    def pending(self, number_e164: str) -> PendingKind | None:
        """Decision 5: an unseen, unsuperseded message (else missed call) for the number."""
        kinds = {
            n.kind
            for n in self.notices.values()
            if n.number_e164 == number_e164 and n.seen_at is None and n.superseded_at is None
        }
        if NoticeKind.MESSAGE in kinds:
            return PendingKind.MESSAGE
        if NoticeKind.MISSED_CALL in kinds:
            return PendingKind.MISSED_CALL
        return None

    def suggested_since(self, since: datetime) -> bool:
        return any(
            n.kind is NoticeKind.MODE_SUGGESTION and n.created_at >= since
            for n in self.notices.values()
        )

    def declines_since(self, since: datetime, until: datetime) -> list[datetime]:
        return sorted(t for t in self.declines.values() if since <= t <= until)


def window_start(at: datetime, minutes: int) -> datetime:
    return at - timedelta(minutes=minutes)


class InMemoryNoticeStore:
    def __init__(self, tables: TriageTables, clock_now: datetime | None = None) -> None:
        self._tables = tables
        self._now = clock_now

    def _at(self) -> datetime:
        return self._now or datetime.now(UTC)

    async def list_unseen(self) -> tuple[StoredNotice, ...]:
        unseen = [
            n
            for n in self._tables.notices.values()
            if n.seen_at is None and n.superseded_at is None
        ]
        return tuple(sorted(unseen, key=lambda n: (n.created_at, n.notice_id), reverse=True))

    async def get(self, notice_id: str) -> StoredNotice:
        notice = self._tables.notices.get(notice_id)
        if notice is None:
            raise KeyError(f"no owner notice with id {notice_id}")
        return notice

    async def mark_seen(self, notice_id: str) -> None:
        notice = await self.get(notice_id)
        if notice.seen_at is None:
            self._tables.notices[notice_id] = replace(notice, seen_at=self._at())

    async def record_response(
        self, notice_id: str, choice: NoticeChoice, *, reply: str | None = None
    ) -> StoredNotice:
        notice = await self.get(notice_id)
        updated = replace(
            notice, response=choice, seen_at=notice.seen_at or self._at(), response_reply=reply
        )
        self._tables.notices[notice_id] = updated
        return updated

    async def create_system(self, key: str, text: str) -> None:
        notice = OwnerNotice(key, NoticeKind.SYSTEM, text, None, (), None, ())
        self._tables.insert(notice, None, self._at())
