"""A model proposal. The call runtime owns action authorization and execution."""

import re
from dataclasses import dataclass
from enum import StrEnum

MESSAGE_OFFER = re.compile(
    r"\b(?:can take|leave|take|pass along|pass on) (?:a |your )?message\b|"
    r"(?:संदेश|मैसेज)\s*(?:ले|छोड़)|क्या मैं.{0,30}(?:संदेश|मैसेज)",
    re.I,
)


class TurnAction(StrEnum):
    CONTINUE = "continue"
    RING = "ring"
    SAVE_MESSAGE = "save_message"
    DECLINE = "decline"
    DROPOFF = "dropoff"
    DELIVERY_RESOLVED = "delivery_resolved"
    DELIVERY_INSTRUCTIONS_GIVEN = "delivery_instructions_given"


class CallerReason(StrEnum):
    UNCLEAR = "unclear"
    LEGITIMATE = "legitimate"
    CASUAL = "casual"
    SALES = "sales"
    EMERGENCY = "emergency"
    OWNER_DELIVERY_BLOCKER = "owner_delivery_blocker"


class CallerRequest(StrEnum):
    NONE = "none"
    SPEAK = "speak"
    MESSAGE = "message"


class DeliveryLocation(StrEnum):
    UNCHANGED = "unchanged"
    BLOCKED = "blocked"
    HANDOFF_UNAVAILABLE = "handoff_unavailable"
    AVAILABLE = "available"


@dataclass(frozen=True)
class ConversationState:
    reason: CallerReason = CallerReason.UNCLEAR
    reason_quote: str = ""
    request: CallerRequest = CallerRequest.NONE
    request_quote: str = ""
    location_blocked: bool = False
    location_quote: str = ""
    delivery_handoff_blocked: bool = False
    delivery_address_check_heard: bool = False
    delivery_known: bool = False
    needs_owner_now: bool = False
    urgency_quote: str = ""
    source_turn: int = -1
    message_consent: bool = False
    message_offer_heard: bool = False
    saved_message_text: str = ""


@dataclass(frozen=True)
class TurnPlan:
    speech: str
    action: TurnAction
    evidence: str
    conversation: ConversationState | None = None
    message_turn_ids: tuple[int, ...] = ()
