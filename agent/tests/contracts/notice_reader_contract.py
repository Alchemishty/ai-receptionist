"""The real notice reader and its API double agree on the seen window, order and limit."""

from datetime import UTC, datetime, timedelta

import pytest

from receptionist.brain.ports.read_model import CallReadModel
from receptionist.brain.ports.storage import StoredNotice
from receptionist.core.triage.types import NoticeChoice, NoticeKind

SEEN_SINCE = datetime(2026, 11, 16, tzinfo=UTC)


def _notice(
    notice_id: str,
    created_minutes: int,
    *,
    seen_at: datetime | None = None,
    superseded_at: datetime | None = None,
) -> StoredNotice:
    return StoredNotice(
        notice_id,
        None,
        None,
        NoticeKind.MODE_CHANGED,
        f"text {notice_id}",
        ("declined_twice",),
        None,
        (NoticeChoice.KEEP, NoticeChoice.REVERT),
        SEEN_SINCE + timedelta(minutes=created_minutes),
        seen_at,
        superseded_at,
        NoticeChoice.KEEP if seen_at else None,
        "mode set to busy" if seen_at else None,
    )


def notices() -> tuple[StoredNotice, ...]:
    return (
        _notice("unseen-old", -600),  # unseen notices stay listed at any age
        _notice("seen-recent", 1, seen_at=SEEN_SINCE + timedelta(seconds=1)),
        _notice("seen-at-cutoff", 2, seen_at=SEEN_SINCE),
        _notice("superseded", 3, superseded_at=SEEN_SINCE),
        _notice("tie-a", 4),
        _notice("tie-b", 4),
    )


async def contract_recent_notices(reader: CallReadModel) -> None:
    """Fails if the console list keeps notices seen before the window, shows superseded ones,
    loses unseen ones, orders ties unstably, ignores the limit or accepts naive times."""
    expected = {notice.notice_id: notice for notice in notices()}
    assert await reader.recent_notices(SEEN_SINCE, 200) == tuple(
        expected[key] for key in ("tie-b", "tie-a", "seen-recent", "unseen-old")
    )
    assert await reader.recent_notices(SEEN_SINCE, 1) == (expected["tie-b"],)
    with pytest.raises(ValueError, match="seen_since"):
        await reader.recent_notices(datetime(2026, 11, 16), 10)
    with pytest.raises(ValueError, match="limit"):
        await reader.recent_notices(SEEN_SINCE, 0)
