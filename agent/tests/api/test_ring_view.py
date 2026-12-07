"""Ring presentation covers every persisted transport status and legal call ending."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from receptionist.api.ring_view import RING_LABELS, RingDisplay, ring_display
from receptionist.brain.ports.live import RingStatus
from receptionist.brain.ports.read_model import ActiveRing
from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, Resolution

NOW = datetime(2026, 11, 16, tzinfo=UTC)
RING = ActiveRing("r1", CallId("c1"), 1, {}, RingStatus.RINGING, NOW, None, None, None, None)


@pytest.mark.parametrize(
    "status,resolution,ended_by,ended,expected",
    [
        (RingStatus.RINGING, None, None, False, RingDisplay.RINGING),
        (RingStatus.ACCEPTED, None, None, False, RingDisplay.ANSWER_SENT),
        (RingStatus.DECLINED, None, None, False, RingDisplay.ANSWER_SENT),
        (RingStatus.CANCELLED, None, None, False, RingDisplay.TIMED_OUT),
        (RingStatus.ACCEPTED, Resolution.CONNECTED, EndedBy.AGENT, True, RingDisplay.CONNECTED),
        (RingStatus.ACCEPTED, Resolution.MESSAGE_SAVED, EndedBy.AGENT, True, RingDisplay.TOO_LATE),
        (
            RingStatus.CANCELLED,
            Resolution.MESSAGE_SAVED,
            EndedBy.CALLER_HUNG_UP,
            True,
            RingDisplay.CALLER_HUNG_UP,
        ),
        (
            RingStatus.RINGING,
            Resolution.UNRESOLVED,
            EndedBy.CALLER_HUNG_UP,
            True,
            RingDisplay.CALLER_HUNG_UP,
        ),
        (
            RingStatus.CANCELLED,
            Resolution.MESSAGE_SAVED,
            EndedBy.AGENT,
            True,
            RingDisplay.TIMED_OUT,
        ),
        (
            RingStatus.RINGING,
            Resolution.UNRESOLVED,
            EndedBy.CALLER_SILENT,
            True,
            RingDisplay.TIMED_OUT,
        ),
        (RingStatus.DECLINED, Resolution.MESSAGE_SAVED, EndedBy.AGENT, True, RingDisplay.DECLINED),
        (RingStatus.ACCEPTED, Resolution.CONNECTED, EndedBy.ERROR, True, RingDisplay.ENDED_ERROR),
    ],
)
def test_ring_display_outcome_table(status, resolution, ended_by, ended, expected):
    """Fails if owner cards misreport a handoff, hide a decline, or let stale status mask errors."""
    ring = replace(
        RING,
        status=status,
        call_resolution=resolution,
        call_ended_by=ended_by,
        call_ended_at=NOW if ended else None,
    )
    assert ring_display(ring) is expected
    assert isinstance(RING_LABELS[expected], str)


@pytest.mark.parametrize("status", list(RingStatus))
@pytest.mark.parametrize("ended_by", list(EndedBy))
@pytest.mark.parametrize("resolution", list(Resolution))
def test_every_ended_call_combination_has_a_display(status, ended_by, resolution):
    """Fails if a legal durable ring/call combination makes the entire owner ring list fail."""
    ring = replace(
        RING, status=status, call_ended_by=ended_by, call_resolution=resolution, call_ended_at=NOW
    )
    display = ring_display(ring)
    assert display in RING_LABELS
    if ended_by is EndedBy.ERROR:
        assert display is RingDisplay.ENDED_ERROR
