"""A model proposal. The call runtime owns action authorization and execution."""

from dataclasses import dataclass
from enum import StrEnum


class TurnAction(StrEnum):
    CONTINUE = "continue"
    RING = "ring"
    SAVE_MESSAGE = "save_message"
    DECLINE = "decline"
    DROPOFF = "dropoff"
    DELIVERY_RESOLVED = "delivery_resolved"


@dataclass(frozen=True)
class TurnPlan:
    speech: str
    action: TurnAction
    evidence: str
