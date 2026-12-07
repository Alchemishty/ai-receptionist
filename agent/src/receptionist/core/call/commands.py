"""Output commands of the call state machine, dispatched synchronously (runtime design §6.4).

Each command goes to one executor: speech, screening, the owner-channel effect lane, timers,
or the call's write queue (`Persist`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from receptionist.core.call.events import TimerName
from receptionist.core.directive import Directive
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import (
    EndedBy,
    IdentityRecord,
    OwnerMode,
    Resolution,
    RiskAssessment,
)
from receptionist.core.policy_input import Action
from receptionist.core.triage.grant import GrantWrite, KeepGrant
from receptionist.core.triage.notices import NoticeOutcome, OwnerNotice
from receptionist.core.triage.types import (
    DeclineHold,
    Importance,
    Need,
    Relationship,
    Route,
    SavedMessage,
)

NO_NOTICES = NoticeOutcome((), None)
KEEP_GRANT: GrantWrite = KeepGrant()

# --- Speech -----------------------------------------------------------------------------


@dataclass(frozen=True)
class DirectiveSpeech:
    """A Responder line for this directive; `is_final_line` tells it the call ends after."""

    directive: Directive
    is_final_line: bool


@dataclass(frozen=True)
class FixedSpeech:
    text: str


type SpeechContent = DirectiveSpeech | FixedSpeech


@dataclass(frozen=True)
class Speak:
    """`prefix` is the fixed disclosure sentence, spoken first while it hasn't been heard."""

    utterance_id: str
    content: SpeechContent
    prefix: str | None
    cause_event_id: str


@dataclass(frozen=True)
class StopSpeaking:
    utterance_id: str


# --- Screening --------------------------------------------------------------------------


@dataclass(frozen=True)
class RunScreener:
    turn_index: int
    pending_confirmation: str | None = None  # the name a heard confirmation asked about


@dataclass(frozen=True)
class CancelScreening:
    turn_index: int


# --- Owner channel ----------------------------------------------------------------------


@dataclass(frozen=True)
class HandoffCard:
    caller_label: str
    number_e164: str | None
    verification: str
    purpose_line: str
    risk_flags: tuple[str, ...]


@dataclass(frozen=True)
class RingOwner:
    ring_id: str
    attempt: int
    card: HandoffCard


@dataclass(frozen=True)
class CancelOwnerRing:
    ring_id: str


@dataclass(frozen=True)
class NotifyOwner:
    effect_id: str
    notice: OwnerNotice


# --- Timers -----------------------------------------------------------------------------


@dataclass(frozen=True)
class StartTimer:
    timer: TimerName
    seconds: float
    generation: int


@dataclass(frozen=True)
class CancelTimer:
    timer: TimerName


# --- Writes -----------------------------------------------------------------------------


@dataclass(frozen=True)
class DecisionRecorded:
    """A decision with the identity, risk and claims it was made on (owner, 2026-11-15), so
    the stored row explains it and a replay reproduces it. `claims` is None before any
    screening."""

    decision_seq: int
    turn_index: int
    directive: Directive
    rules_fired: tuple[str, ...]
    conflicting_rules: tuple[str, ...]
    identity: IdentityRecord
    risk: RiskAssessment
    claims: CanonicalClaim | None
    relationship: Relationship | None = None  # identity evidence, need and attention
    need: Need | None = None
    importance: Importance | None = None
    mode: OwnerMode | None = None  # the effective mode the route used
    actions: tuple[Action, ...] = ()
    resolution_score: float = 0.0
    outcome: Route | None = None


@dataclass(frozen=True)
class CallEnded:
    """The call's end, with the outcomes decided from the final state (spec §7.5), written
    in one transaction by `CallStore.finish_call`."""

    resolution: Resolution
    ended_by: EndedBy
    ended_at: datetime
    was_answered: bool = True  # false for a blocked number: never answered (spec A6)
    importance: Importance | None = None
    notices: NoticeOutcome = NO_NOTICES
    grant_write: GrantWrite = KEEP_GRANT
    decline_hold: DeclineHold | None = None
    owner_declined_at: datetime | None = None
    number_e164: str | None = None


@dataclass(frozen=True)
class EnqueuePostCall:
    pass


@dataclass(frozen=True)
class MessageSaved:
    """The message, written durably when the decision saves it (spec §7.5)."""

    saved: SavedMessage


type PersistItem = DecisionRecorded | MessageSaved | CallEnded | EnqueuePostCall


@dataclass(frozen=True)
class Persist:
    item: PersistItem


type Command = (
    Speak
    | StopSpeaking
    | RunScreener
    | CancelScreening
    | RingOwner
    | CancelOwnerRing
    | NotifyOwner
    | StartTimer
    | CancelTimer
    | Persist
)
