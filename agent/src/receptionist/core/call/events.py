"""Input events of the call state machine (runtime design §6.3).

Every result event carries the id of the work it reports on (`utterance_id`, `ring_id`,
`effect_id`, timer `generation` or `turn_index`), so the core can treat a stale result as a
no-op. Failure causes are typed; there is no bare-string "where".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from receptionist.core.call.turn_plan import TurnPlan
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import CallerFile, IdentityRecord


def new_event_id() -> str:
    return uuid.uuid4().hex


class TimerName(StrEnum):
    SCREENING_WAIT = "screening_wait"  # delayed fixed acknowledgement while screening
    SILENCE_PROMPT = "silence_prompt"
    SILENCE_END = "silence_end"
    HANDOFF_TIMEOUT = "handoff_timeout"
    HOLD_REMINDER = "hold_reminder"
    RING_RETRY = "ring_retry"
    UTTERANCE_DEADLINE = "utterance_deadline"
    ABORT_DEADLINE = "abort_deadline"
    CALL_LIMIT_GOODBYE = "call_limit_goodbye"  # lifetime: begin the polite time-limit ending
    CALL_LIMIT_HARD = "call_limit_hard"  # lifetime: finish the call, whatever is playing


@dataclass(frozen=True)
class _EventBase:
    event_id: str = field(default_factory=new_event_id, kw_only=True, compare=False)
    occurred_at: datetime | None = field(default=None, kw_only=True, compare=False)


# --- Failure causes ---------------------------------------------------------------------


class ResponderStage(StrEnum):
    FIRST_TOKEN = "first_token"
    STREAM = "stream"
    MODEL_ERROR = "model_error"
    REFUSAL = "refusal"


class TtsFailureKind(StrEnum):
    ERROR = "error"
    SPEAK_DEADLINE = "speak_deadline"


class ScreenerStage(StrEnum):
    EXTRACT = "extract"
    MATCH = "match"
    ADJUDICATE = "adjudicate"
    TIMEOUT = "timeout"
    INVALID_OUTPUT = "invalid_output"


class ChannelFailureKind(StrEnum):
    TIMEOUT = "timeout"
    ERROR = "error"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ResponderFailure:
    stage: ResponderStage


@dataclass(frozen=True)
class TtsFailure:
    kind: TtsFailureKind


@dataclass(frozen=True)
class ScreenerFailure:
    stage: ScreenerStage


@dataclass(frozen=True)
class ChannelFailure:
    kind: ChannelFailureKind


type SpeechFailureCause = ResponderFailure | TtsFailure


# --- Utterance end reasons --------------------------------------------------------------


@dataclass(frozen=True)
class Finished:
    spoken_text: str


@dataclass(frozen=True)
class Interrupted:
    spoken_text: str
    final_sentence_played: bool = False


@dataclass(frozen=True)
class Failed:
    cause: SpeechFailureCause
    spoken_text: str
    final_sentence_played: bool = False


type UtteranceEndReason = Finished | Interrupted | Failed


# --- Lifecycle --------------------------------------------------------------------------


@dataclass(frozen=True)
class CallerFileReady(_EventBase):
    caller_file: CallerFile


# --- Caller -----------------------------------------------------------------------------


@dataclass(frozen=True)
class CallerSpeechStarted(_EventBase):
    pass


@dataclass(frozen=True)
class CallerSpeechEnded(_EventBase):
    """The caller stopped speaking. `without_words` is True when the voice layer knows the
    turn ended with no transcribed words (a noise burst); False when words follow as a
    `CallerTurnFinal` or the source can't tell."""

    without_words: bool = False


@dataclass(frozen=True)
class CallerTurnFinal(_EventBase):
    turn_index: int
    text: str
    language: str | None  # the text's signal (`language_signal`); None keeps the call's


@dataclass(frozen=True)
class CallerHungUp(_EventBase):
    pass


# --- Owner ------------------------------------------------------------------------------


@dataclass(frozen=True)
class OwnerAnswered(_EventBase):
    ring_id: str


@dataclass(frozen=True)
class OwnerDeclined(_EventBase):
    ring_id: str


# --- Speech results ---------------------------------------------------------------------


@dataclass(frozen=True)
class UtteranceStarted(_EventBase):
    utterance_id: str
    first_audio_ms: int


@dataclass(frozen=True)
class UtteranceEnded(_EventBase):
    utterance_id: str
    reason: UtteranceEndReason


# --- Screening results ------------------------------------------------------------------


@dataclass(frozen=True)
class ScreeningCompleted(_EventBase):
    """A turn's screening: the canonical claim and the scored identity. It carries no risk
    and no consistency; the phase computes both from its history (identity design §3.5)."""

    turn_index: int
    claim: CanonicalClaim
    identity: IdentityRecord
    plan: TurnPlan | None = None


@dataclass(frozen=True)
class ScreeningFailed(_EventBase):
    turn_index: int
    cause: ScreenerFailure
    requires_message_consent: bool = False


# --- Effect results ---------------------------------------------------------------------


@dataclass(frozen=True)
class OwnerRung(_EventBase):
    ring_id: str
    attempt: int


@dataclass(frozen=True)
class OwnerRingFailed(_EventBase):
    ring_id: str
    attempt: int
    attempts_made: int
    cause: ChannelFailure


@dataclass(frozen=True)
class OwnerRingCancelled(_EventBase):
    ring_id: str


@dataclass(frozen=True)
class OwnerNotified(_EventBase):
    effect_id: str


@dataclass(frozen=True)
class OwnerNotifyFailed(_EventBase):
    effect_id: str
    cause: ChannelFailure


# --- Timers -----------------------------------------------------------------------------


@dataclass(frozen=True)
class TimerFired(_EventBase):
    timer: TimerName
    generation: int


# --- Internal ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallAborted(_EventBase):
    """Created only by the call actor, after `transition` rejected or crashed on an event."""

    reason: str


type Event = (
    CallerFileReady
    | CallerSpeechStarted
    | CallerSpeechEnded
    | CallerTurnFinal
    | CallerHungUp
    | OwnerAnswered
    | OwnerDeclined
    | UtteranceStarted
    | UtteranceEnded
    | ScreeningCompleted
    | ScreeningFailed
    | OwnerRung
    | OwnerRingFailed
    | OwnerRingCancelled
    | OwnerNotified
    | OwnerNotifyFailed
    | TimerFired
    | CallAborted
)
