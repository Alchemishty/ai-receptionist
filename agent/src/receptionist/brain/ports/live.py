"""ID-only change notifications for browser refetches, never authoritative row state."""

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from receptionist.core.call_admission import PermitId


@dataclass(frozen=True)
class ChangeEvent:
    table: str
    op: Literal["INSERT", "UPDATE", "DELETE"]
    id: str
    call_id: str | None


@dataclass(frozen=True)
class Resync:
    reason: str


class ChangeFeed(Protocol):
    def subscribe(self) -> AsyncGenerator[ChangeEvent | Resync, None]:
        """Independent bounded subscription; overflow/reconnect requires a full refetch."""
        ...


class RingAnswer(StrEnum):
    ACCEPT = "accept"
    DECLINE = "decline"


class RingStatus(StrEnum):
    RINGING = "ringing"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    CANCELLED = "cancelled"


class RingNotRinging(Exception):
    def __init__(self, ring_id: str, status: RingStatus) -> None:
        super().__init__(f"ring {ring_id} is {status.value}")
        self.status = status


class RingAnswerStore(Protocol):
    async def answer(self, ring_id: str, answer: RingAnswer) -> RingStatus:
        """First answer wins. KeyError names a missing ring; RingNotRinging names a closed one."""
        ...


@dataclass(frozen=True)
class RoomTicket:
    """What the browser needs to join one call's room: never a LiveKit secret."""

    room_name: str
    participant_token: str  # short-lived, for this room only
    livekit_url: str
    expires_at: datetime


class CallRoomsUnavailable(Exception):
    """Browser voice calls aren't configured; the message names the missing input."""


class CallRooms(Protocol):
    async def start(self, caller_number: str, permit_id: PermitId | None) -> RoomTicket:
        """A new room whose token dispatches the receptionist agent with the caller number
        and, when call capacity is guarded, the reserved slot's permit (server-set dispatch
        metadata, never the browser's). Raises CallRoomsUnavailable when voice calls aren't
        configured."""
        ...
