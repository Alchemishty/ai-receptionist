"""The owner's call log reader: the same scenarios against the route double and Postgres.

Each contract takes a reader already holding `scenario()`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from receptionist.brain.ports.call_log import (
    CallLogReader,
    OwnerCallFilter,
    OwnerCallRow,
    OwnerCallView,
)
from receptionist.brain.ports.storage import (
    ReviewAnswer,
    ReviewItem,
    Speaker,
    StoredNotice,
    TurnRecord,
)
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.types import NoticeKind
from tests.api.call_log_double import SeedCall

T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
MESSAGE = {"who": "Rahul", "what": "call back about the invoice", "callback_e164": "+919800000002"}


def _turn(turn_seq: int, speaker: Speaker, text: str) -> TurnRecord:
    return TurnRecord(turn_seq, (turn_seq + 1) // 2, speaker, text, "en", False, {})


def _notice(notice_id: str, call_id: str, at: datetime) -> StoredNotice:
    return StoredNotice(
        notice_id,
        CallId(call_id),
        "+919800000002",
        NoticeKind.MESSAGE,
        "Rahul left a message",
        (),
        None,
        (),
        at,
        None,
        None,
        None,
    )


def _review(review_id: str, call_id: str, status: ReviewStatus) -> ReviewItem:
    answer = ReviewAnswer("no_change", None, None) if status is not ReviewStatus.OPEN else None
    return ReviewItem(
        review_id, CallId(call_id), "Block this number?", ("block", "no_change"), {}, status, answer
    )


def scenario() -> tuple[SeedCall, ...]:
    return (
        SeedCall(
            "call-message",
            T0,
            number_e164="+919800000002",
            raw_number="98000 00002",
            ended_at=T0 + timedelta(minutes=2),
            contact_name="Rahul Sharma",
            category="work",
            summary_line="Rahul about the invoice",
            summary="Rahul called about the unpaid invoice and asked for a callback.",
            importance_score=0.6,
            saved_message=MESSAGE,
            cost_usd=0.0123,
            turns=(
                _turn(2, Speaker.CALLER, "It's Rahul, about the invoice"),
                _turn(1, Speaker.AGENT, "Hello, Asha's assistant here"),
            ),
            notices=(
                _notice("n-2", "call-message", T0 + timedelta(minutes=2)),
                _notice("n-1", "call-message", T0 + timedelta(minutes=1)),
            ),
            reviews=(
                _review("r-applied", "call-message", ReviewStatus.APPLIED),
                _review("r-open", "call-message", ReviewStatus.OPEN),
            ),
        ),
        SeedCall(
            "call-blocked",
            T0 + timedelta(minutes=1),
            number_e164="+919800000003",
            raw_number="+919800000003",
            was_answered=False,
            resolution=Resolution.BLOCKED,
            ended_at=T0 + timedelta(minutes=1),
            # Stored facts the owner's view must never show for a blocked attempt (A6).
            category="sales",
            summary_line="Loan offer",
            summary="A loan offer.",
            turns=(_turn(1, Speaker.CALLER, "loan offer"),),
        ),
        SeedCall(
            "call-aborted",
            T0 + timedelta(minutes=2),
            resolution=Resolution.UNRESOLVED,
            ended_by=EndedBy.ERROR,
            ended_at=T0 + timedelta(minutes=3),
        ),
        SeedCall("call-tie-a", T0 + timedelta(minutes=3), ended_at=T0 + timedelta(minutes=4)),
        SeedCall("call-tie-b", T0 + timedelta(minutes=3), ended_at=T0 + timedelta(minutes=4)),
    )


async def _ids(reader: CallLogReader, filters: OwnerCallFilter) -> list[str]:
    return [row.call_id for row in (await reader.owner_calls(filters)).rows]


async def contract_answered_view_hides_unanswered_and_blocked(reader: CallLogReader) -> None:
    """Fails if the default view lists a blocked attempt among the owner's answered calls."""
    assert await _ids(reader, OwnerCallFilter()) == [
        "call-tie-b",
        "call-tie-a",
        "call-aborted",
        "call-message",
    ]


async def contract_blocked_view_returns_minimal_records_only(reader: CallLogReader) -> None:
    """Fails if a blocked attempt's summary, category or anything beyond time, number and
    `blocked` reaches the owner (spec A6), in the blocked view or the all view."""
    expected = OwnerCallRow.blocked(
        CallId("call-blocked"),
        T0 + timedelta(minutes=1),
        NumberE164("+919800000003"),
        "+919800000003",
    )
    blocked = await reader.owner_calls(OwnerCallFilter(view=OwnerCallView.BLOCKED))
    assert blocked.rows == (expected,)
    every = await reader.owner_calls(OwnerCallFilter(view=OwnerCallView.ALL))
    assert [row for row in every.rows if row.call_id == "call-blocked"] == [expected]
    assert len(every.rows) == len(scenario())


async def contract_needs_review_keeps_calls_with_an_open_review(reader: CallLogReader) -> None:
    """Fails if "needs review" drops a call with an open review or keeps one without."""
    assert await _ids(reader, OwnerCallFilter(needs_review=True)) == ["call-message"]
    unresolved = OwnerCallFilter(resolution=Resolution.UNRESOLVED)
    assert await _ids(reader, unresolved) == ["call-aborted"]


async def contract_saved_message_and_review_badges(reader: CallLogReader) -> None:
    """Fails if the list loses the message badge, miscounts open reviews (an applied review
    isn't open), or doesn't mark the aborted call (L32)."""
    rows = {row.call_id: row for row in (await reader.owner_calls(OwnerCallFilter())).rows}
    message = rows[CallId("call-message")]
    assert (message.has_saved_message, message.open_review_count) == (True, 1)
    assert message.contact_name == "Rahul Sharma"
    assert message.summary_line == "Rahul about the invoice"
    assert (
        rows[CallId("call-tie-a")].has_saved_message,
        rows[CallId("call-tie-a")].open_review_count,
    ) == (False, 0)
    assert rows[CallId("call-aborted")].is_aborted
    assert not message.is_aborted


async def contract_keyset_paging_is_stable_on_equal_started_at(reader: CallLogReader) -> None:
    """Fails if paging skips or repeats a call that shares its `started_at` with another."""
    first = await reader.owner_calls(OwnerCallFilter(limit=1))
    assert [row.call_id for row in first.rows] == ["call-tie-b"]
    assert first.next_before == (T0 + timedelta(minutes=3), CallId("call-tie-b"))
    second = await reader.owner_calls(OwnerCallFilter(limit=2, before=first.next_before))
    assert [row.call_id for row in second.rows] == ["call-tie-a", "call-aborted"]
    last = await reader.owner_calls(OwnerCallFilter(limit=5, before=second.next_before))
    assert [row.call_id for row in last.rows] == ["call-message"]
    assert last.next_before is None


async def contract_detail_carries_transcript_notices_and_reviews(reader: CallLogReader) -> None:
    """Fails if the detail loses the summary, message, cost, turn order, notice order, or
    lists an answered review before the open one."""
    detail = await reader.owner_call(CallId("call-message"))
    assert detail == scenario()[0].detail()
    assert [turn.turn_seq for turn in detail.turns] == [1, 2]
    assert [notice.notice_id for notice in detail.notices] == ["n-1", "n-2"]
    assert [review.review_id for review in detail.reviews] == ["r-open", "r-applied"]
    assert detail.cost_usd == pytest.approx(0.0123)


async def contract_detail_of_a_blocked_call_has_no_turns(reader: CallLogReader) -> None:
    """Fails if opening a blocked attempt shows its transcript or summary (A6)."""
    detail = await reader.owner_call(CallId("call-blocked"))
    assert detail.turns == ()
    assert (detail.summary, detail.saved_message, detail.notices, detail.reviews) == (
        None,
        None,
        (),
        (),
    )
    assert detail.row.summary_line is None


async def contract_unknown_call_raises_key_error(reader: CallLogReader) -> None:
    """Fails if a missing call isn't reported as KeyError naming it (the route's 404)."""
    with pytest.raises(KeyError, match="call-missing"):
        await reader.owner_call(CallId("call-missing"))


CONTRACTS = (
    contract_answered_view_hides_unanswered_and_blocked,
    contract_blocked_view_returns_minimal_records_only,
    contract_needs_review_keeps_calls_with_an_open_review,
    contract_saved_message_and_review_badges,
    contract_keyset_paging_is_stable_on_equal_started_at,
    contract_detail_carries_transcript_notices_and_reviews,
    contract_detail_of_a_blocked_call_has_no_turns,
    contract_unknown_call_raises_key_error,
)
