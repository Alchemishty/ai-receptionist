"""The real ring reader and its API double agree on cutoff, tie ordering and call facts."""

from datetime import UTC, datetime, timedelta

import pytest

from receptionist.brain.ports.live import RingStatus
from receptionist.brain.ports.read_model import ActiveRing, CallReadModel
from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, Resolution

SINCE = datetime(2026, 11, 16, tzinfo=UTC)
CARD = {
    "caller_label": "Rahul",
    "number_e164": None,
    "verification": "claimed_unverified",
    "purpose_line": "urgent",
    "risk_flags": ["story_changed"],
}


def rings() -> tuple[ActiveRing, ...]:
    return tuple(
        ActiveRing(
            ring_id,
            CallId("c1"),
            1,
            CARD,
            RingStatus.DECLINED,
            created_at,
            SINCE,
            Resolution.MESSAGE_SAVED,
            EndedBy.AGENT,
            SINCE + timedelta(minutes=2),
        )
        for ring_id, created_at in [
            ("new-a", SINCE + timedelta(seconds=1)),
            ("boundary", SINCE),
            ("old", SINCE - timedelta(seconds=1)),
            ("new-b", SINCE + timedelta(seconds=1)),
        ]
    )


async def contract_recent_rings(reader: CallReadModel) -> None:
    """Fails if recent rings include the cutoff, have unstable ties, or lose joined call outcome."""
    expected = {ring.ring_id: ring for ring in rings()}
    assert await reader.active_rings(SINCE) == (expected["new-b"], expected["new-a"])
    with pytest.raises(ValueError, match="since"):
        await reader.active_rings(datetime(2026, 11, 16))
