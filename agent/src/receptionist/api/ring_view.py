"""Pure owner-phone presentation; call outcomes outrank stale ring-card status."""

from enum import StrEnum

from receptionist.brain.ports.live import RingStatus
from receptionist.brain.ports.read_model import ActiveRing
from receptionist.core.models import EndedBy, Resolution


class RingDisplay(StrEnum):
    RINGING = "ringing"
    ANSWER_SENT = "answer_sent"
    CONNECTED = "connected"
    TOO_LATE = "too_late"
    CALLER_HUNG_UP = "caller_hung_up"
    TIMED_OUT = "timed_out"
    ENDED_ERROR = "ended_error"
    DECLINED = "declined"


RING_LABELS: dict[RingDisplay, str] = {
    RingDisplay.RINGING: "Ringing",
    RingDisplay.ANSWER_SENT: "Answer sent",
    RingDisplay.CONNECTED: "Connected",
    RingDisplay.TOO_LATE: "Too late: the call had moved on",
    RingDisplay.CALLER_HUNG_UP: "Caller hung up",
    RingDisplay.TIMED_OUT: "Timed out",
    RingDisplay.ENDED_ERROR: "Call ended (error)",
    RingDisplay.DECLINED: "Declined",
}


def ring_display(ring: ActiveRing) -> RingDisplay:
    if ring.call_ended_by is EndedBy.ERROR:
        return RingDisplay.ENDED_ERROR
    if ring.call_resolution is Resolution.CONNECTED:
        return RingDisplay.CONNECTED
    if ring.call_ended_at is None:
        if ring.status is RingStatus.RINGING:
            return RingDisplay.RINGING
        if ring.status in {RingStatus.ACCEPTED, RingStatus.DECLINED}:
            return RingDisplay.ANSWER_SENT
        return RingDisplay.TIMED_OUT  # cancelled before the call finishes
    if ring.status is RingStatus.ACCEPTED:
        return RingDisplay.TOO_LATE
    if ring.status is RingStatus.DECLINED:
        return RingDisplay.DECLINED
    if ring.call_ended_by is EndedBy.CALLER_HUNG_UP:
        return RingDisplay.CALLER_HUNG_UP
    return RingDisplay.TIMED_OUT  # unanswered call ended (including caller silence)
