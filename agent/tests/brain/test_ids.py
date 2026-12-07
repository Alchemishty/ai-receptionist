import uuid
from datetime import UTC, datetime, timedelta

import pytest

from receptionist.brain.ids import new_call_id

T0 = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)


def test_uuid7_version_and_order() -> None:
    """Fails if call ids aren't RFC 9562 UUIDv7 (version 7, variant 10), or if 1,000 ids made
    in sequence don't sort in the order they were made, so `calls` no longer sorts by start."""
    made = [new_call_id(T0 + timedelta(microseconds=i)) for i in range(1000)]
    for call_id in made:
        parsed = uuid.UUID(hex=call_id)
        assert parsed.version == 7
        assert parsed.variant == uuid.RFC_4122
    assert sorted(made) == made
    assert len(set(made)) == 1000


def test_uuid7_carries_unix_milliseconds() -> None:
    """Fails if the id's leading 48 bits aren't the start time in Unix milliseconds, which
    is what makes ids from different workers sort by time."""
    parsed = uuid.UUID(hex=new_call_id(T0))
    assert parsed.int >> 80 == int(T0.timestamp() * 1000)


def test_same_instant_gives_distinct_ids() -> None:
    """Fails if two calls starting in the same microsecond get the same id (the random bits
    are missing), so one call's rows land on the other."""
    assert len({new_call_id(T0) for _ in range(100)}) == 100


def test_naive_time_rejected() -> None:
    """Fails if a time without a zone is accepted and read as local time, putting the id's
    timestamp hours off."""
    with pytest.raises(ValueError, match="timezone"):
        new_call_id(datetime(2026, 11, 15, 10, 0))
