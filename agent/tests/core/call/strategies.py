"""A simulated call for the property tests on `transition` (runtime plan Task 5).

`World` plays every executor around the reducer: the speech supervisor, the screener, the
owner channel and the timers. Each operation is resolved against the current state when it
runs ("end the line playing", "answer the current ring", "fire a running timer"), not fixed
in advance, so a run stays comparable when a failure inserts an extra utterance.

The screener is modelled as cumulative: a turn's result carries the newest purpose, name and
company the caller has said up to that turn, as the real screener reads the whole
conversation. A spy on the phase's `decide` records each policy input and decision, so the
invariants can compare what was decided with what was done.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Literal
from unittest import mock

from hypothesis import strategies as st

from receptionist.core.call import events as ev
from receptionist.core.call import phase as phase_module
from receptionist.core.call.commands import (
    CancelOwnerRing,
    Command,
    DirectiveSpeech,
    FixedSpeech,
    RingOwner,
    RunScreener,
    Speak,
    StartTimer,
)
from receptionist.core.call.state import CallState, Phase, new_call_state
from receptionist.core.call.transition import transition
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.identity.canonical import CanonicalClaim, NameConfirmation
from receptionist.core.ids import CallId
from receptionist.core.models import (
    CallerFile,
    IdentityRecord,
    IdentityStatus,
    PurposeCategory,
    RestrictedRequest,
    RuleAction,
    RuleScope,
    Verification,
)
from receptionist.core.policy_input import PolicyDecision, PolicyInput
from tests.core.call.driver import AT
from tests.core.factories import CONFIG, OWNER, RAHUL_SHARMA, caller_file, claims, rule

CALL_ID = CallId("c1")
DISCLOSURES = tuple(fixed_lines(language, OWNER).disclosure_sentence for language in ("en", "hi"))
# what a supervisor plays first while a Responder's first token is late
_FILLER = fixed_lines("en", OWNER).filler_for(1)
BLOCKED_COMPANY = "Quick Loans"
BLOCKED_COMPANY_RULE = rule(RuleScope.WORD, RuleAction.DECLINE, BLOCKED_COMPANY, "r-word")

CALLERS: dict[str, CallerFile] = {
    name: replace(file, word_rules=(BLOCKED_COMPANY_RULE,))
    for name, file in {
        "unknown": caller_file(),
        "contact": caller_file(RAHUL_SHARMA),
        "blocked": caller_file(is_blocked=True),
    }.items()
}


# --- Operations -------------------------------------------------------------------------


class EndHow(StrEnum):
    """How the supervisor reports the end of the line playing."""

    FINISHED = "finished"
    INTERRUPTED_NOTHING = "interrupted_nothing"
    INTERRUPTED_PARTIAL = "interrupted_partial"
    INTERRUPTED_AFTER_QUESTION = "interrupted_after_question"
    RESPONDER_FAILED_NOTHING = "responder_failed_nothing"
    RESPONDER_FAILED_PARTIAL = "responder_failed_partial"
    RESPONDER_FAILED_AFTER_FILLER = "responder_failed_after_filler"  # first token, filler heard
    TTS_FAILED_NOTHING = "tts_failed_nothing"
    TTS_FAILED_PARTIAL = "tts_failed_partial"


@dataclass(frozen=True)
class TurnContent:
    """What one caller turn says. `None` fields say nothing new about that item."""

    purpose: PurposeCategory | None = None
    name: str | None = None
    company: str | None = None
    high_risk: bool = False
    filler: bool = False
    language: str = "en"
    closing: bool = False  # "Yes, that's right. Thanks, bye.": the screener marks it closing


@dataclass(frozen=True)
class EndCurrent:
    how: EndHow


@dataclass(frozen=True)
class EndStale:
    pick: int


@dataclass(frozen=True)
class LineStarted:
    pass


@dataclass(frozen=True)
class OwnerReplies:
    answers: bool  # answer, else decline
    stale: bool  # an earlier ring, else the current one
    pick: int = 0


@dataclass(frozen=True)
class RingReport:
    kind: Literal["rung", "failed", "cancelled"]
    stale: bool
    pick: int = 0


@dataclass(frozen=True)
class FireTimer:
    pick: int
    stale: bool
    timers: frozenset[ev.TimerName] | None = None  # None: any timer


@dataclass(frozen=True)
class ScreeningReport:
    pick: int
    fails: bool


@dataclass(frozen=True)
class CallerTurn:
    content: TurnContent


@dataclass(frozen=True)
class SpeechStarted:
    pass


@dataclass(frozen=True)
class SpeechEnded:
    pass


@dataclass(frozen=True)
class HangUp:
    pass


@dataclass(frozen=True)
class Abort:
    pass


type Operation = (
    EndCurrent
    | EndStale
    | LineStarted
    | OwnerReplies
    | RingReport
    | FireTimer
    | ScreeningReport
    | CallerTurn
    | SpeechStarted
    | SpeechEnded
    | HangUp
    | Abort
)


# --- Strategies -------------------------------------------------------------------------

turn_contents = st.builds(
    TurnContent,
    purpose=st.sampled_from(
        [
            None,
            None,
            PurposeCategory.PERSONAL,
            PurposeCategory.PERSONAL,
            PurposeCategory.PERSONAL,
            PurposeCategory.EMERGENCY,
            PurposeCategory.SALES,
            PurposeCategory.DELIVERY,
            PurposeCategory.BUSINESS_SERVICE,
            PurposeCategory.EMERGENCY,
        ]
    ),
    name=st.sampled_from([None, None, None, None, "Rahul", "Rohit", "Neha"]),  # Rohit: a mishearing
    company=st.sampled_from([None, None, None, None, None, BLOCKED_COMPANY]),
    high_risk=st.sampled_from([False, False, False, False, False, True]),
    filler=st.sampled_from([False, False, False, True]),
    language=st.sampled_from(["en", "en", "en", "hi"]),
    closing=st.sampled_from([False, False, False, True]),
)
picks = st.integers(min_value=0, max_value=7)
# Blocked numbers end at once, so they get one example in eight; contacts reach a hold most.
caller_kinds = st.sampled_from(["unknown"] * 3 + ["contact"] * 4 + ["blocked"])

PHASE_TIMERS = frozenset(
    {ev.TimerName.HANDOFF_TIMEOUT, ev.TimerName.RING_RETRY, ev.TimerName.HOLD_REMINDER}
)


def script_operations() -> st.SearchStrategy[Operation]:
    """Operations whose effect doesn't depend on how lines end, for the metamorphic test:
    no silence or utterance-deadline timers (whether they run depends on how a line ended).
    Line ends are `EndCurrent(FINISHED)`, which the runner maps to the mode under test."""
    finish = st.just(EndCurrent(EndHow.FINISHED))
    # Turns that say nothing new keep the same question coming back, which is where a
    # repeated Responder failure on one goal shows.
    turn = st.builds(CallerTurn, turn_contents) | st.just(CallerTurn(TurnContent()))
    screening = st.builds(ScreeningReport, picks, st.sampled_from([False, False, False, True]))
    return st.one_of(
        finish,
        finish,
        finish,
        turn,
        turn,
        st.just(SpeechStarted()),
        st.just(SpeechEnded()),
        screening,
        screening,
        st.builds(OwnerReplies, st.booleans(), st.just(False)),
        st.builds(RingReport, st.sampled_from(["rung", "failed"]), st.just(False)),
        st.builds(FireTimer, picks, st.just(False), st.just(PHASE_TIMERS)),
        # Rare, or most scripts would end before a hold.
        st.sampled_from([HangUp()] + [EndCurrent(EndHow.FINISHED)] * 7),
    )


# --- The simulated screener -------------------------------------------------------------


def screened(contents: list[TurnContent], turn_index: int, caller: CallerFile) -> ScreenedTurn:
    """The screener's result for `turn_index`: the newest purpose, name and company said in
    any turn up to it (fillers say nothing). A high-risk turn asks for an OTP; the phase
    computes risk from the whole history, so it stays high for later turns. A filler turn
    ("haan") answers yes to a confirmation; the screener reads it only when one is
    pending."""
    said = [c for c in contents[: turn_index + 1] if not c.filler]
    purpose = next((c.purpose for c in reversed(said) if c.purpose is not None), None)
    name = next((c.name for c in reversed(said) if c.name is not None), None)
    company = next((c.company for c in reversed(said) if c.company is not None), None)
    high_risk = contents[turn_index].high_risk
    found = claims(
        name=name,
        org_name=company,
        requests=frozenset({RestrictedRequest.OTP_OR_CODE}) if high_risk else frozenset(),
        purpose=purpose or PurposeCategory.UNKNOWN,
        purpose_confidence=0.9 if purpose is not None else 0.2,
        mentions_emergency=purpose is PurposeCategory.EMERGENCY,
        name_confirmation=(
            NameConfirmation.YES if contents[turn_index].filler else NameConfirmation.NONE
        ),
        is_closing_acknowledgement=contents[turn_index].closing and not contents[turn_index].filler,
    )
    return ScreenedTurn(found, _identity(name, caller))


def _identity(name: str | None, caller: CallerFile) -> IdentityRecord:
    if caller.contact is not None:
        return IdentityRecord(IdentityStatus.SINGLE_STRONG, Verification.NUMBER_MATCH, (), 0)
    if name is None:
        return IdentityRecord(IdentityStatus.NONE, Verification.ANONYMOUS, (), 0)
    if name == "Rahul":  # three saved Rahuls: which one?
        return IdentityRecord(IdentityStatus.AMBIGUOUS, Verification.CLAIMED_UNVERIFIED, (), 0)
    return IdentityRecord(IdentityStatus.NONE, Verification.CLAIMED_UNVERIFIED, (), 0)


@dataclass(frozen=True)
class ScreenedTurn:
    """A simulated screening. Its risk is the phase's to compute: a high-risk turn asks for
    an OTP, a restricted request (identity design §3.5)."""

    claims: CanonicalClaim
    identity: IdentityRecord


# --- The world --------------------------------------------------------------------------


type Decision = tuple[PolicyInput, PolicyDecision]


@contextmanager
def recorded_decisions() -> Iterator[list[Decision]]:
    """Record every policy decision the phase makes, with its input."""
    recorded: list[Decision] = []
    real = phase_module.decide

    def spy(policy_input: PolicyInput, config: PolicyConfig) -> PolicyDecision:
        decision = real(policy_input, config)
        recorded.append((policy_input, decision))
        return decision

    with mock.patch.object(phase_module, "decide", spy):
        yield recorded


@dataclass(frozen=True)
class Step:
    """One transition: the event, the states either side, its commands and decisions.
    `stale` marks an event the world resolved to a result that is no longer current."""

    event: ev.Event
    before: CallState
    after: CallState
    commands: tuple[Command, ...]
    decisions: tuple[Decision, ...]
    stale: bool
    caller_talking_before: bool


@dataclass
class World:
    """The reducer plus everything around it. `apply` resolves an operation to an event (or
    nothing, if it doesn't apply now), runs `transition` and records the step."""

    caller: CallerFile
    config: PolicyConfig = CONFIG
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    responder_failures_only: bool = False  # metamorphic mode: Directive lines fail
    state: CallState = field(default_factory=lambda: new_call_state(CALL_ID))
    steps: list[Step] = field(default_factory=list)
    spoken: dict[str, Speak] = field(default_factory=dict)  # every Speak, by utterance id
    rings: list[str] = field(default_factory=list)
    cancelled_rings: list[str] = field(default_factory=list)
    timer_starts: list[StartTimer] = field(default_factory=list)
    screenings_pending: list[int] = field(default_factory=list)
    turns: list[TurnContent] = field(default_factory=list)
    caller_talking: bool = False

    def start(self) -> Step:
        return self._send(ev.CallerFileReady(self.caller))

    @property
    def phase(self) -> Phase:
        return self.state.phase.phase

    def apply(self, operation: Operation) -> list[Step]:
        """Run one operation. Returns the steps it produced (none if it doesn't apply)."""
        resolved = self._resolve(operation)
        steps = [self._send(event, stale) for event, stale in resolved]
        if self.responder_failures_only:
            steps += self._play_out_retry()
        return steps

    def _play_out_retry(self) -> list[Step]:
        """Metamorphic mode: a template retry is what the caller hears in place of the failed
        line, so it plays out within the same operation. Otherwise the retry would use up an
        operation the finishing run spends on the next line, and the two runs would compare
        different moments of the call."""
        current = self.state.floor.current
        if current is None or current.retried_from is None or self.phase is Phase.ENDED:
            return []
        finished = ev.Finished(self._full_text(current.utterance_id))
        return [self._send(ev.UtteranceEnded(current.utterance_id, finished))]

    def has_restarted_timer(self) -> bool:
        """Whether a running timer has an earlier generation that could still fire."""
        registry = self.state.timers
        return any(
            s.timer in registry and registry[s.timer] != s.generation for s in self.timer_starts
        )

    def drain(self) -> None:
        """Let every line still playing or waiting end, as the mode under test ends them."""
        if self.caller_talking:
            self.apply(SpeechEnded())
        for _ in range(12):
            if self.state.floor.current is None or self.phase is Phase.ENDED:
                return
            self.apply(EndCurrent(EndHow.FINISHED))

    # --- Resolution -----------------------------------------------------------------------

    def _resolve(self, operation: Operation) -> list[tuple[ev.Event, bool]]:
        state = self.state
        match operation:
            case EndCurrent(how=how):
                current = state.floor.current
                if current is None:
                    return []
                reason = self._reason(self.spoken.get(current.utterance_id), how)
                return [(ev.UtteranceEnded(current.utterance_id, reason), False)]
            case EndStale(pick=pick):
                current_id = state.floor.current.utterance_id if state.floor.current else None
                stale = [u for u in self.spoken if u != current_id]
                if not stale:
                    return []
                old = stale[pick % len(stale)]
                return [(ev.UtteranceEnded(old, ev.Finished(self._full_text(old))), True)]
            case LineStarted():
                current = state.floor.current
                if current is None:
                    return []
                return [(ev.UtteranceStarted(current.utterance_id, 300), False)]
            case OwnerReplies(answers=answers, stale=stale, pick=pick):
                ring_id = self._ring_id(stale, pick)
                if ring_id is None:
                    return []
                reply = ev.OwnerAnswered(ring_id) if answers else ev.OwnerDeclined(ring_id)
                return [(reply, stale)]
            case RingReport(kind=kind, stale=stale, pick=pick):
                return self._ring_report(kind, stale, pick)
            case FireTimer(pick=pick, stale=stale, timers=timers):
                return self._timer_fire(pick, stale, timers)
            case ScreeningReport(pick=pick, fails=fails):
                return self._screening_report(pick, fails)
            case CallerTurn(content=content):
                index = len(self.turns)
                self.turns.append(content)
                text = (
                    "hmm"
                    if content.filler
                    else "Yes, that's right. Thanks, bye."
                    if content.closing
                    else "I'm calling about something"
                )
                return [(ev.CallerTurnFinal(index, text, content.language), False)]
            case SpeechStarted():
                return [(ev.CallerSpeechStarted(), False)]
            case SpeechEnded():
                return [(ev.CallerSpeechEnded(), False)]
            case HangUp():
                return [(ev.CallerHungUp(), False)]
            case Abort():
                return [(ev.CallAborted("planted by the property test"), False)]

    def _reason(self, speak: Speak | None, how: EndHow) -> ev.UtteranceEndReason:
        full = self._text_of(speak)
        partial = " ".join(full.split()[: max(1, len(full.split()) // 2)])
        is_responder_line = speak is not None and isinstance(speak.content, DirectiveSpeech)
        if self.responder_failures_only and how is EndHow.FINISHED:
            how = EndHow.RESPONDER_FAILED_NOTHING if is_responder_line else EndHow.FINISHED
        responder = ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN)
        tts = ev.TtsFailure(ev.TtsFailureKind.ERROR)
        match how:
            case EndHow.FINISHED:
                return ev.Finished(full)
            case EndHow.INTERRUPTED_NOTHING:
                return ev.Interrupted("")
            case EndHow.INTERRUPTED_PARTIAL:
                return ev.Interrupted(partial)
            case EndHow.INTERRUPTED_AFTER_QUESTION:
                return ev.Interrupted(full, final_sentence_played=True)
            case EndHow.RESPONDER_FAILED_NOTHING if is_responder_line:
                return ev.Failed(responder, "")
            case EndHow.RESPONDER_FAILED_PARTIAL if is_responder_line:
                stream = ev.ResponderFailure(ev.ResponderStage.STREAM)
                return ev.Failed(stream, partial)
            case EndHow.RESPONDER_FAILED_AFTER_FILLER if is_responder_line:
                return ev.Failed(responder, _FILLER)
            case (
                EndHow.RESPONDER_FAILED_NOTHING
                | EndHow.RESPONDER_FAILED_PARTIAL
                | EndHow.RESPONDER_FAILED_AFTER_FILLER
            ):
                return ev.Finished(full)  # a fixed line has no Responder to fail
            case EndHow.TTS_FAILED_NOTHING:
                return ev.Failed(tts, "")
            case EndHow.TTS_FAILED_PARTIAL:
                return ev.Failed(tts, partial)

    def _full_text(self, utterance_id: str) -> str:
        return self._text_of(self.spoken.get(utterance_id))

    @staticmethod
    def _text_of(speak: Speak | None) -> str:
        if speak is None:
            return ""
        content = speak.content
        body = content.text if isinstance(content, FixedSpeech) else "Sure. Who's calling?"
        return f"{speak.prefix} {body}" if speak.prefix else body

    def _ring_id(self, stale: bool, pick: int) -> str | None:
        ring = self.state.phase.ring
        if not stale:
            return ring.ring_id if ring is not None else None
        old = [r for r in self.rings if ring is None or r != ring.ring_id]
        return old[pick % len(old)] if old else None

    def _ring_report(
        self, kind: Literal["rung", "failed", "cancelled"], stale: bool, pick: int
    ) -> list[tuple[ev.Event, bool]]:
        if kind == "cancelled":
            if not self.cancelled_rings:
                return []
            ring_id = self.cancelled_rings[pick % len(self.cancelled_rings)]
            return [(ev.OwnerRingCancelled(ring_id), True)]
        ring_id = self._ring_id(stale, pick)
        if ring_id is None:
            return []
        ring = self.state.phase.ring
        attempt = ring.attempt if ring is not None and not stale else 1
        if kind == "rung":
            return [(ev.OwnerRung(ring_id, attempt), stale)]
        cause = ev.ChannelFailure(ev.ChannelFailureKind.TIMEOUT)
        return [(ev.OwnerRingFailed(ring_id, attempt, 3, cause), stale)]

    def _timer_fire(
        self, pick: int, stale: bool, timers: frozenset[ev.TimerName] | None
    ) -> list[tuple[ev.Event, bool]]:
        registry = self.state.timers
        if not stale:
            running = sorted(t for t in registry if timers is None or t in timers)
            if not running:
                return []
            timer = running[pick % len(running)]
            return [(ev.TimerFired(timer, registry[timer]), False)]
        old = [
            s
            for s in self.timer_starts
            if registry.get(s.timer) != s.generation and (timers is None or s.timer in timers)
        ]
        # Prefer an earlier generation of a timer that is running again: the restart race.
        restarted = [s for s in old if s.timer in registry]
        old = restarted or old
        if not old:
            return []
        start = old[pick % len(old)]
        return [(ev.TimerFired(start.timer, start.generation), True)]

    def _screening_report(self, pick: int, fails: bool) -> list[tuple[ev.Event, bool]]:
        if not self.screenings_pending:
            return []
        turn_index = self.screenings_pending.pop(pick % len(self.screenings_pending))
        if fails:
            cause = ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT)
            return [(ev.ScreeningFailed(turn_index, cause), False)]
        result = screened(self.turns, turn_index, self.caller)
        completed = ev.ScreeningCompleted(turn_index, result.claims, result.identity)
        return [(completed, False)]

    # --- Running a transition ------------------------------------------------------------

    def _send(self, event: ev.Event, stale: bool = False) -> Step:
        before = self.state
        talking_before = self.caller_talking
        with recorded_decisions() as decisions:
            after, commands = transition(
                before, replace(event, occurred_at=AT), self.config, self.timeouts
            )
        self.state = after
        if isinstance(event, ev.CallerSpeechStarted):
            self.caller_talking = True
        elif isinstance(event, ev.CallerSpeechEnded):
            self.caller_talking = False
        for command in commands:
            self._track(command)
        step = Step(event, before, after, commands, tuple(decisions), stale, talking_before)
        self.steps.append(step)
        return step

    def _track(self, command: Command) -> None:
        match command:
            case Speak():
                self.spoken[command.utterance_id] = command
            case RingOwner() if command.ring_id not in self.rings:
                self.rings.append(command.ring_id)
            case CancelOwnerRing():
                self.cancelled_rings.append(command.ring_id)
            case StartTimer():
                self.timer_starts.append(command)
            case RunScreener():
                self.screenings_pending.append(command.turn_index)
            case _:
                pass


def run_script(
    caller: CallerFile, operations: list[Operation], responder_failures_only: bool
) -> World:
    """Run a fixed operation script, then let the lines still waiting play out."""
    world = World(caller, responder_failures_only=responder_failures_only)
    world.start()
    for operation in operations:
        if world.phase is Phase.ENDED:
            break
        world.apply(operation)
    world.drain()
    return world


def commands_of[C](world: World, kind: type[C]) -> list[C]:
    return [c for step in world.steps for c in step.commands if isinstance(c, kind)]
