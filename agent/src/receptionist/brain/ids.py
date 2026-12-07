"""Client-side call ids: UUIDv7 (RFC 9562), so ids sort by start time across workers.

`uuid.uuid7` arrives only in Python 3.14 (runtime design §3). The time comes in as an
argument, so `brain` reads the clock only through the `Clock` port.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta

from receptionist.core.ids import CallId

_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SUB_MILLISECOND_STEPS = (
    4096  # rand_a holds 12 bits of sub-millisecond time (RFC 9562 §6.2, method 3)
)


def new_call_id(now: datetime) -> CallId:
    """A UUIDv7 for a call starting at `now`: 48 bits of Unix ms, 12 bits of sub-ms, 62 random."""
    if now.tzinfo is None:
        raise ValueError(f"new_call_id needs a timezone-aware time, got naive {now.isoformat()}")
    unix_us = (now - _UNIX_EPOCH) // timedelta(microseconds=1)  # exact, no float rounding
    unix_ms, within_ms_us = divmod(unix_us, 1000)
    sub_ms = within_ms_us * _SUB_MILLISECOND_STEPS // 1000
    value = (unix_ms & (2**48 - 1)) << 80
    value |= 0x7 << 76  # version
    value |= sub_ms << 64
    value |= 0b10 << 62  # variant
    value |= secrets.randbits(62)
    return CallId(uuid.UUID(int=value).hex)
