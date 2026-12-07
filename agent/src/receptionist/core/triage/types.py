"""Triage vocabulary and value types (spec §7.5). Imports only `core/ids.py`, so `models.py`,
the triage modules and the call phase can all import it without a cycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from receptionist.core.ids import CallId


class Relationship(StrEnum):
    """Identity evidence categories used to select the additive attention baseline."""

    VIP = "vip"
    SAVED_CONTACT = "saved_contact"
    ALLOWED_COMPANY = "allowed_company"  # historical records only; company rules are gone
    DELIVERY = "delivery"
    CLAIMED_ADMITTED = "claimed_admitted"
    CLAIMED_NOT_ADMITTED = "claimed_not_admitted"
    UNKNOWN = "unknown"


class Need(StrEnum):
    """The caller need described by the scoring evidence."""

    EMERGENCY = "emergency"
    ACT_NOW = "act_now"
    TIME_SENSITIVE = "time_sensitive"
    ROUTINE = "routine"
    PITCH = "pitch"


class Urgency(StrEnum):
    NONE = "none"
    TODAY = "today"
    NOW = "now"
    EMERGENCY = "emergency"


class CompanyCategory(StrEnum):
    BANK = "bank"
    INSURANCE = "insurance"
    DELIVERY = "delivery"
    HEALTHCARE = "healthcare"
    GOVERNMENT = "government"
    OTHER = "other"


class EmergencySeverity(StrEnum):
    NONE = "none"
    CLAIMED = "claimed"
    CRITICAL = "critical"
    EXTREME = "extreme"


class Route(StrEnum):
    RING = "ring"
    MESSAGE = "message"
    DECLINE = "decline"
    HANDLE = "handle"


class NoticeKind(StrEnum):
    MISSED_CALL = "missed_call"
    MESSAGE = "message"
    ERROR = "error"
    FLAGGED = "flagged"
    MODE_CHANGED = "mode_changed"
    MODE_SUGGESTION = "mode_suggestion"
    SYSTEM = "system"


class NoticeChoice(StrEnum):
    KEEP = "keep"
    REVERT = "revert"
    SWITCH_TO_DND = "switch_to_dnd"
    DISMISS = "dismiss"


class ModeSource(StrEnum):
    OWNER = "owner"
    AUTO = "auto"


class HoldEnd(StrEnum):
    """How a hold for the owner ended."""

    CONNECTED = "connected"
    OWNER_DECLINED = "owner_declined"
    TIMED_OUT = "timed_out"
    CALLER_HUNG_UP = "caller_hung_up"
    ERROR = "error"


class PendingKind(StrEnum):
    """What a repeat caller left that the owner hasn't seen yet."""

    MESSAGE = "message"
    MISSED_CALL = "missed_call"


@dataclass(frozen=True)
class Importance:
    score: float
    relationship: Relationship
    need: Need
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class MessageBrief:
    """The one-note message: who called, what they said, the number to call back."""

    who: str
    what: str
    callback_e164: str | None


@dataclass(frozen=True)
class SavedMessage:
    brief: MessageBrief
    saved_at: datetime


@dataclass(frozen=True)
class ForwardGrant:
    """A dropped forward's callback window (spec §7.5)."""

    expires_at: datetime
    importance: Importance
    granted_by_call_id: CallId


@dataclass(frozen=True)
class DeclineHold:
    """An owner decline's per-caller routing cap (spec §7.5)."""

    expires_at: datetime
