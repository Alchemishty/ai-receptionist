"""Inputs and outputs of the policy engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from receptionist.core.call.asks import NO_ASKS, AskCounts
from receptionist.core.directive import Directive
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.identity.consistency import NOTHING_SAID, Consistency
from receptionist.core.models import (
    CallerFile,
    IdentityRecord,
    OwnerMode,
    Resolution,
    RiskAssessment,
)
from receptionist.core.triage.mode import effective_mode
from receptionist.core.triage.types import (
    HoldEnd,
    Importance,
    MessageBrief,
    Need,
    Relationship,
    Route,
    SavedMessage,
)


@dataclass(frozen=True)
class PolicyInput:
    caller_file: CallerFile
    claims: CanonicalClaim | None  # the newest acting turn's, canonicalised
    identity: IdentityRecord
    risk: RiskAssessment
    at: datetime  # the deciding event's `occurred_at`: the mode is evaluated at this time
    claims_history: tuple[CanonicalClaim, ...] = ()
    asks: AskCounts = NO_ASKS
    importance: Importance | None = None  # the most recent scored attention
    importance_floor: float = 0.0  # a callback's retained score (spec §7.5)
    decline_hold_active: bool = False
    hold_ended: HoldEnd | None = None  # set for the decision after a hold that didn't connect
    wrap_up: Resolution | None = None  # the decided resolution awaiting the caller's ack
    caller_acknowledged: bool = False
    first_decision: bool = False
    message: SavedMessage | None = None  # the message saved earlier in this call
    screening_failed: bool = False  # repeated failures explicitly select safe Message
    unscreened_caller_texts: tuple[str, ...] = ()
    caller_texts: tuple[str, ...] = ()  # every final caller turn so far, for word rules
    outcome: Route | None = None  # the selected outcome, separate from speech goals
    outcome_claim: CanonicalClaim | None = None  # evidence from the last acted decision
    consistency: Consistency = NOTHING_SAID  # the claims history's story (identity design §3.6)

    @property
    def mode(self) -> OwnerMode:
        return effective_mode(self.caller_file.owner, self.at)


@dataclass(frozen=True)
class RingOwnerAction:
    """Ring the owner now: the decision forwards the call (spec §7.5)."""


@dataclass(frozen=True)
class SaveMessageAction:
    """Save the message now, durably, at this notice level (spec §7.5)."""

    brief: MessageBrief


@dataclass(frozen=True)
class EndCallAction:
    """End the call after the closing line, with this resolution."""

    resolution: Resolution


type Action = RingOwnerAction | SaveMessageAction | EndCallAction


@dataclass(frozen=True)
class PolicyDecision:
    """What to say (`directive`) and what to do (`actions`), which take effect when decided."""

    directive: Directive
    rules_fired: tuple[str, ...] = ()
    conflicting_rules: tuple[str, ...] = ()  # same-precedence rules that disagree
    actions: tuple[Action, ...] = ()
    importance: Importance | None = None
    route: Route | None = None
    relationship: Relationship | None = None
    need: Need | None = None
    resolution_score: float = 0.0
