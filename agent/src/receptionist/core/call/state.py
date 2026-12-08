"""Call state (runtime design §6.1): id counters, the floor, the phase and the composed
`CallState` that `transition` reduces."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Literal

from receptionist.core.call.asks import AskStatus as AskStatus  # re-exported
from receptionist.core.call.commands import DirectiveSpeech, HandoffCard, SpeechContent
from receptionist.core.call.events import ScreeningCompleted, TimerName
from receptionist.core.call.turn_plan import ConversationState
from receptionist.core.directive import Directive, Goal
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.identity.consistency import (
    NOTHING_SAID,
    ConfirmField,
    Consistency,
    NameConfirmations,
)
from receptionist.core.ids import CallId
from receptionist.core.language import ENGLISH
from receptionist.core.models import (
    CallerFile,
    EndedBy,
    IdentityRecord,
    IdentityStatus,
    Resolution,
    RiskAssessment,
    Verification,
)
from receptionist.core.policy import initial_directive
from receptionist.core.triage.grant import CallbackGreeting
from receptionist.core.triage.types import HoldEnd as HoldEnd  # re-exported
from receptionist.core.triage.types import Importance, Route, SavedMessage


@dataclass(frozen=True)
class IdCounters:
    """The last number handed out per id family. Ids are derived, never random, so a call
    replays to the same ids."""

    utterance: int = 0
    ring: int = 0
    effect: int = 0
    timer_generation: int = 0
    decision: int = 0


def next_utterance_id(call_id: CallId, ids: IdCounters) -> tuple[IdCounters, str]:
    n = ids.utterance + 1
    return replace(ids, utterance=n), f"{call_id}:u{n}"


def next_ring_id(call_id: CallId, ids: IdCounters) -> tuple[IdCounters, str]:
    n = ids.ring + 1
    return replace(ids, ring=n), f"{call_id}:r{n}"


def next_effect_id(call_id: CallId, ids: IdCounters) -> tuple[IdCounters, str]:
    n = ids.effect + 1
    return replace(ids, effect=n), f"{call_id}:e{n}"


class Speaker(StrEnum):
    IDLE = "idle"
    AGENT = "agent"
    CALLER = "caller"


class UtteranceKind(StrEnum):
    GREETING = "greeting"
    DIRECTIVE = "directive"
    SILENCE_PROMPT = "silence_prompt"
    HOLD_REMINDER = "hold_reminder"
    APOLOGY = "apology"


@dataclass(frozen=True)
class SpeechRequest:
    """A line the phase (or the floor itself) wants spoken; the floor decides when and how.
    `is_final_line` marks a call's last line; a `DirectiveSpeech` also carries it itself."""

    content: SpeechContent
    kind: UtteranceKind
    goal: Goal | None
    cause_event_id: str
    is_final_line: bool = False

    @property
    def ends_call(self) -> bool:
        """Whether this is the call's last line, flagged here or on its `DirectiveSpeech`."""
        content = self.content
        return self.is_final_line or (
            isinstance(content, DirectiveSpeech) and content.is_final_line
        )


@dataclass(frozen=True)
class UtteranceIntent:
    """The agent utterance on the floor. `retried_from` links a template retry to the line it
    replaces; `deadline_expired` marks a line stopped by its deadline timer."""

    utterance_id: str
    kind: UtteranceKind
    goal: Goal | None
    is_final_line: bool
    retried_from: str | None
    deadline_expired: bool = False
    fixed_text: str | None = None  # the text of a fixed line, to replay a greeting
    disclosure_sentence: str | None = None  # the disclosure in the language it was spoken


@dataclass(frozen=True)
class ReservedLine:
    """A line whose id is already allocated (and reported) but which waits to be played:
    a queued line, or a template retry waiting for the caller to stop talking."""

    intent: UtteranceIntent
    request: SpeechRequest


@dataclass(frozen=True)
class FloorState:
    speaker: Speaker = Speaker.IDLE
    current: UtteranceIntent | None = None
    queued: ReservedLine | None = None
    disclosure_heard: bool = False
    responder_failures: int = 0
    tts_failures_in_a_row: int = 0
    retried_goals: frozenset[Goal] = frozenset()
    silence_armed: bool = False
    pending_retry: ReservedLine | None = None
    greeting_retried: bool = False


# --- Phase ------------------------------------------------------------------------------


class Phase(StrEnum):
    RINGING = "ringing"
    REJECTED = "rejected"
    SCREENING = "screening"
    HOLDING = "holding"
    AFTER_HOLD = "after_hold"
    CONNECTING = "connecting"
    ENDING = "ending"
    ABORTING = "aborting"
    ENDED = "ended"


type RingStatus = Literal["pending", "rung", "failed", "cancelled"]


@dataclass(frozen=True)
class RingState:
    """The one active ring. Its `ring_id` stays the same across retry attempts, so an answer
    to an earlier attempt is still accepted (D2)."""

    ring_id: str
    attempt: int
    status: RingStatus
    card: HandoffCard


@dataclass(frozen=True)
class ClosingLine:
    """The call's closing line, followed through template retries (M10)."""

    utterance_id: str
    interruptible_message: bool = False  # decided Message closing; new caller input defers it


@dataclass(frozen=True)
class Confirming:
    """What a `CONFIRM_NAME` ask asked about: the pair it settles and the name it said."""

    pair: tuple[str, str]  # `NeedsConfirmation.pair`: (earlier key, heard key)
    heard_spoken: str
    field: ConfirmField


@dataclass(frozen=True)
class Ask:
    """One ask-ledger entry (design §6.7). `delivered` stays true once the question sentence
    was heard, whatever the answer; `after_turn` is the newest caller turn when it was asked,
    so only a later turn's screening can answer it."""

    goal: Goal
    utterance_id: str
    status: AskStatus
    after_turn: int
    delivered: bool = False
    confirming: Confirming | None = None  # set for a `CONFIRM_NAME` ask only


_NO_IDENTITY = IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
_NO_RISK = RiskAssessment(0.0, ())


@dataclass(frozen=True)
class PhaseState:
    """The business side of the call: deterministic, driven by decisions, owner and effect
    results, phase timers and the hang-up."""

    phase: Phase = Phase.RINGING
    caller_file: CallerFile | None = None
    language: str = ENGLISH  # the caller's, sticky across unsignalled turns (D5)
    conversation: ConversationState = field(default_factory=ConversationState)
    claims_history: tuple[CanonicalClaim, ...] = ()  # every applied screening, in order
    claims: CanonicalClaim | None = None  # from the newest acting screening
    identity: IdentityRecord = _NO_IDENTITY
    risk: RiskAssessment = _NO_RISK
    consistency: Consistency = NOTHING_SAID  # from the newest acting screening (design §3.5)
    confirmations: NameConfirmations = field(default_factory=NameConfirmations)
    directive: Directive = field(default_factory=initial_directive)
    outcome: Route | None = None
    outcome_claim: CanonicalClaim | None = None
    decisions_made: int = 0
    screener_failures: int = 0
    handoff_declined: bool = False
    delivery_escalation_attempted: bool = False
    latest_turn_index: int = -1
    running_screenings: frozenset[int] = frozenset()
    paused_screening: ScreeningCompleted | None = None
    soft_closing: bool = False
    interrupted_utterance_id: str | None = None
    interrupted_reply: SpeechRequest | None = None
    interruption_wordless: bool = False
    unscreened_turns: tuple[tuple[int, str], ...] = ()  # final caller text pending extraction
    caller_texts: tuple[str, ...] = ()  # every non-filler final caller turn, for word rules
    asks: tuple[Ask, ...] = ()
    ring: RingState | None = None
    hold_end: HoldEnd | None = None
    hold_turn: int | None = None  # the newest caller turn since the ring decision
    deferred_turn: int | None = None  # a turn in after_hold, screened after the decision
    voice_gone: bool = False
    resolution: Resolution | None = None
    closing: ClosingLine | None = None
    closing_ended_by: EndedBy = EndedBy.AGENT
    message: SavedMessage | None = None  # saved by a decision; written at once (spec §7.5)
    # Selected outcome, current attention, callback grant and the ring's result.
    importance: Importance | None = None
    importance_floor: float = 0.0  # a callback's retained score
    callback: CallbackGreeting = CallbackGreeting.NONE
    used_grant_of: CallId | None = None  # the earlier call whose grant this call used
    reached_ring: bool = False  # a decision rang the owner (once set, stays set)
    card_text: str | None = None  # the ring's handoff-card label, for a missed-call notice
    last_risk: RiskAssessment | None = None  # the risk the last decision was made on
    wrap_up: Resolution | None = None  # decided, awaiting the caller's acknowledgement
    wrap_up_utterance_id: str | None = None  # the line the acknowledgement must follow
    wrap_up_line_made: bool = False  # that line's last sentence was heard
    # A non-filler turn said after the wrap-up line was heard: its screening may close the
    # call if the screener marks it a closing acknowledgement (Decision 2, D3(B))
    wrap_up_reply_turn: int | None = None
    owner_declined_at: datetime | None = None
    awaiting_opening_reply: bool = False  # a bare hello can get a fixed question without screening
    # The greeting text the caller hasn't heard yet: set when the greeting is cut off before
    # its last sentence played, cleared once a caller turn has content or the rest is said.
    greeting_unheard: str | None = None
    greeting_resumes: int = 0  # times the unheard greeting was said again (bounded)


@dataclass(frozen=True)
class CallState:
    call_id: CallId
    phase: PhaseState
    floor: FloorState
    timers: Mapping[TimerName, int]  # active timers → current generation (shared registry)
    ids: IdCounters
    had_internal_error: bool = False


def new_call_state(call_id: CallId) -> CallState:
    return CallState(call_id, PhaseState(), FloorState(), {}, IdCounters())
