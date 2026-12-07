"""Property tests on `transition` (runtime plan Task 5, design §10).

`CallMachine` drives one call through random, realistic sequences of operations (see
`strategies.py`) and checks the call's guarantees after every step. The checks don't trust
the reducer's own bookkeeping: an `_Oracle` derives what should hold (what the caller heard,
what was committed, which asks were made) from the events the world sent.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

import pytest
from hypothesis import Phase as HypothesisPhase
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from receptionist.core.call import events as ev
from receptionist.core.call import phase as phase_module
from receptionist.core.call.commands import (
    CallEnded,
    CancelOwnerRing,
    DirectiveSpeech,
    EnqueuePostCall,
    NotifyOwner,
    Persist,
    RingOwner,
    RunScreener,
    Speak,
    StartTimer,
)
from receptionist.core.call.phase import PhaseOutput
from receptionist.core.call.state import Ask, AskStatus, CallState, Phase, UtteranceIntent
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.directive import Commitment, Directive, Goal
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.policy_input import EndCallAction, RingOwnerAction, SaveMessageAction
from receptionist.core.triage.grant import SetGrant
from receptionist.core.triage.stage1 import is_emergency, is_high_risk
from receptionist.core.triage.types import NoticeKind
from tests.core.call.driver import AT
from tests.core.call.strategies import (
    CALLERS,
    DISCLOSURES,
    PHASE_TIMERS,
    Abort,
    CallerTurn,
    EndCurrent,
    EndHow,
    EndStale,
    FireTimer,
    HangUp,
    LineStarted,
    Operation,
    OwnerReplies,
    RingReport,
    ScreeningReport,
    SpeechEnded,
    SpeechStarted,
    Step,
    TurnContent,
    World,
    caller_kinds,
    commands_of,
    picks,
    run_script,
    script_operations,
    turn_contents,
)
from tests.core.factories import CONFIG, OWNER

SETTINGS = settings(max_examples=200, stateful_step_count=100, deadline=None, database=None)

_PURPOSE_ASKS = frozenset({Goal.LEARN_PURPOSE})
_IDENTITY_ASKS = frozenset({Goal.LEARN_IDENTITY, Goal.DISAMBIGUATE_IDENTITY})
_CONFIRM_ASKS = frozenset({Goal.CONFIRM_NAME})
_ASK_GOALS = _PURPOSE_ASKS | _IDENTITY_ASKS | _CONFIRM_ASKS
_CONFIRM_PREFIXES = ("Sorry, was that ", "माफ़ कीजिए, क्या वो ")
_CLOSING_PHASES = (Phase.ENDING, Phase.CONNECTING)
_SILENCE_TIMERS = (ev.TimerName.SILENCE_PROMPT, ev.TimerName.SILENCE_END)
# The handoff timeout, and the call-duration limit (Plan 3d), legitimately end a hold.
_HOLD_ENDING_TIMERS = frozenset(
    {
        ev.TimerName.HANDOFF_TIMEOUT,
        ev.TimerName.CALL_LIMIT_GOODBYE,
        ev.TimerName.CALL_LIMIT_HARD,
    }
)
# A short limit, so its fires land in the random event streams of `LimitedCallMachine`.
LIMITED_TIMEOUTS = replace(TimeoutConfig(), max_call_seconds=60.0, call_limit_goodbye_seconds=10.0)
_HANG_UP_PHASES = (Phase.HOLDING, Phase.AFTER_HOLD, Phase.ENDING, Phase.CONNECTING)


# --- The oracle -------------------------------------------------------------------------


@dataclass(frozen=True)
class _AskRecord:
    """One question put to the caller: its line and any template retry of it."""

    goal: Goal
    utterance_ids: frozenset[str]
    settled: bool = False
    made: bool = False  # its question sentence was delivered in full


@dataclass(frozen=True)
class _Facts:
    """What the world knows independently of the reducer's bookkeeping."""

    disclosure_heard: bool = False
    commitment: tuple[Resolution, EndedBy] | None = None
    decided: Resolution | None = None  # a saved message or a heard delivery (triage Task 8)
    aborted: bool = False
    purpose_given: bool = False  # an applied screening holds a confident purpose
    name_given: bool = False
    asks: tuple[_AskRecord, ...] = ()
    call_ended: bool = False
    ring_unanswered: bool = False  # a ring was sent and the owner hasn't answered or declined it
    rang: bool = False  # a decision rang the owner at some point
    last_risk_high: bool = False  # the newest decision was made on high risk (no ring after)
    limit_reached: bool = False  # a current call-limit timer took over the call (Plan 3d)

    def made(self, goals: frozenset[Goal]) -> int:
        return sum(a.made for a in self.asks if a.goal in goals and a.settled)

    def unheard(self, goals: frozenset[Goal]) -> int:
        return sum(not a.made for a in self.asks if a.goal in goals and a.settled)


@dataclass(frozen=True)
class _Record:
    """A step, with the facts before it, after its event was taken in, and after it."""

    step: Step
    before: _Facts
    taken_in: _Facts
    after: _Facts
    new_asks: tuple[_AskRecord, ...]


def _normalised(text: str) -> str:
    return " ".join(text.split()).casefold()


def _heard_disclosure(spoken_text: str) -> bool:
    return any(_normalised(d) in _normalised(spoken_text) for d in DISCLOSURES)


def _ended_line(step: Step) -> tuple[UtteranceIntent, ev.UtteranceEndReason] | None:
    """The line this step's event ended, if the event ended the line playing."""
    event, current = step.event, step.before.floor.current
    if (
        isinstance(event, ev.UtteranceEnded)
        and current is not None
        and event.utterance_id == current.utterance_id
    ):
        return current, event.reason
    return None


def _retry_of(state: CallState, utterance_id: str) -> str | None:
    floor = state.floor
    for intent in (floor.current, floor.pending_retry.intent if floor.pending_retry else None):
        if intent is not None and intent.retried_from == utterance_id:
            return intent.utterance_id
    return None


def _delivered(reason: ev.UtteranceEndReason) -> bool:
    return isinstance(reason, ev.Finished) or reason.final_sentence_played


def _screening_acts(step: Step) -> bool:
    """Spec: in `screening` the newest turn's result acts; in `after_hold` the hold turn's.
    Any other result is recorded only."""
    event, phase = step.event, step.before.phase
    if not isinstance(event, ev.ScreeningCompleted | ev.ScreeningFailed):
        return False
    if phase.phase is Phase.SCREENING:
        return event.turn_index >= phase.latest_turn_index
    return phase.phase is Phase.AFTER_HOLD and event.turn_index == phase.hold_turn


def _take_in(facts: _Facts, step: Step, config: PolicyConfig) -> _Facts:
    """The event's own effect on the facts: what was heard, asks settled, answers given."""
    ended = _ended_line(step)
    if ended is not None:
        intent, reason = ended
        heard = facts.disclosure_heard or _heard_disclosure(reason.spoken_text)
        retry = _retry_of(step.after, intent.utterance_id)
        asks = tuple(
            _settle(a, retry, reason) if intent.utterance_id in a.utterance_ids else a
            for a in facts.asks
        )
        facts = replace(facts, disclosure_heard=heard, asks=asks)
    event = step.event
    if isinstance(event, ev.ScreeningCompleted) and _screening_acts(step):
        facts = replace(
            facts,
            purpose_given=event.claim.intent.has_concrete_reason,
            name_given=facts.name_given
            or sum(
                len(name.tokens)
                for name in (event.claim.name, event.claim.surname)
                if name is not None
            )
            >= 2,
        )
    return facts


def _settle(ask: _AskRecord, retry: str | None, reason: ev.UtteranceEndReason) -> _AskRecord:
    if ask.settled:
        return ask
    if retry is not None:  # the template retry keeps the question open
        return replace(ask, utterance_ids=ask.utterance_ids | {retry})
    return replace(ask, settled=True, made=_delivered(reason))


_ASK_TEMPLATES = {
    fixed_lines(language, OWNER).for_goal(goal): goal
    for language in ("en", "hi")
    for goal in _ASK_GOALS
}


def _asked_goal(speak: Speak) -> Goal | None:
    """The question a `Speak` puts, read from the command itself: a Responder line's
    directive goal, or the ask template its fixed text is."""
    content = speak.content
    if isinstance(content, DirectiveSpeech):
        goal = content.directive.goal
        return goal if goal in _ASK_GOALS else None
    if content.text.startswith(_CONFIRM_PREFIXES):
        return Goal.CONFIRM_NAME
    return _ASK_TEMPLATES.get(content.text)


def _with_new_asks(facts: _Facts, step: Step) -> tuple[_Facts, tuple[_AskRecord, ...]]:
    """Asks the step started speaking, by the goal of each `Speak`. A template retry joins
    its original's record; the link is the retry's `retried_from`, which is how the ask
    ledger itself follows a retry (design §6.7)."""
    new: list[_AskRecord] = []
    asks = facts.asks
    for speak in (c for c in step.commands if isinstance(c, Speak)):
        goal = _asked_goal(speak)
        if goal is None:
            continue
        intent = step.after.floor.current
        is_current = intent is not None and intent.utterance_id == speak.utterance_id
        origin = intent.retried_from if intent is not None and is_current else None
        if origin is not None and any(origin in a.utterance_ids for a in asks):
            asks = tuple(
                replace(a, utterance_ids=a.utterance_ids | {speak.utterance_id})
                if origin in a.utterance_ids
                else a
                for a in asks
            )
            continue
        record = _AskRecord(goal, frozenset({speak.utterance_id}))
        new.append(record)
        asks = (*asks, record)
    return replace(facts, asks=asks), tuple(new)


def _commit(facts: _Facts, step: Step) -> _Facts:
    """Commitments the step made: a saved message or a delivery whose instructions were
    heard (the resolution, ended by whatever ends the call), an ending decision, the owner's
    answer, the silence goodbye (keeping a decided resolution), a blocked number; an abort
    overrides them all."""
    event, before = step.event, step.before
    for _, decision in step.decisions:
        for action in decision.actions:
            if isinstance(action, SaveMessageAction):
                facts = replace(facts, decided=Resolution.MESSAGE_SAVED)
            if isinstance(action, EndCallAction):
                facts = replace(facts, commitment=(action.resolution, EndedBy.AGENT))
    for policy_input, _ in step.decisions:
        facts = replace(
            facts, last_risk_high=is_high_risk(policy_input.risk, policy_input.claims, CONFIG)
        )
    for ring_command in _of(step, RingOwner):
        if ring_command.attempt == 1:
            facts = replace(facts, ring_unanswered=True, rang=True)
    if isinstance(event, ev.OwnerAnswered | ev.OwnerDeclined) and (
        before.phase.phase is Phase.HOLDING
        and before.phase.ring is not None
        and before.phase.ring.ring_id == event.ring_id
    ):
        facts = replace(facts, ring_unanswered=False)
    delivered = Resolution.DELIVERY_RESOLVED
    if step.after.phase.resolution is delivered and before.phase.resolution is not delivered:
        facts = replace(facts, decided=delivered)
    ring = before.phase.ring
    match event:
        case ev.CallerFileReady() if event.caller_file.is_blocked:
            facts = replace(facts, commitment=(Resolution.BLOCKED, EndedBy.AGENT))
        case ev.OwnerAnswered() if (
            before.phase.phase is Phase.HOLDING
            and ring is not None
            and ring.ring_id == event.ring_id
        ):
            facts = replace(facts, commitment=(Resolution.CONNECTED, EndedBy.AGENT))
        case ev.TimerFired(timer=ev.TimerName.SILENCE_END) if (
            before.phase.phase is Phase.SCREENING
            and before.timers.get(event.timer) == event.generation
        ):
            silent = (facts.decided or Resolution.UNRESOLVED, EndedBy.CALLER_SILENT)
            facts = replace(facts, commitment=silent)
        case ev.TimerFired(
            timer=ev.TimerName.CALL_LIMIT_GOODBYE | ev.TimerName.CALL_LIMIT_HARD
        ) if (
            before.timers.get(event.timer) == event.generation
            and before.phase.phase in (Phase.SCREENING, Phase.HOLDING, Phase.AFTER_HOLD)
            and facts.commitment is None
        ):
            # The plan's duration semantics: the agent ends the call, keeping a decided
            # result, else unresolved (Plan 3d "Duration and ending semantics").
            limit = (facts.decided or Resolution.UNRESOLVED, EndedBy.AGENT)
            facts = replace(facts, commitment=limit, limit_reached=True)
        case ev.CallAborted() if before.phase.phase not in (Phase.ENDED, Phase.ABORTING):
            facts = replace(facts, aborted=True)
        case _:
            pass
    if _call_ends(step) is not None:
        facts = replace(facts, call_ended=True)
    return facts


def _call_ends(step: Step) -> list[CallEnded] | None:
    ends = [p.item for p in _of(step, Persist) if isinstance(p.item, CallEnded)]
    return ends or None


def _pending(asks: tuple[Ask, ...]) -> tuple[int, int]:
    """Purpose and identity asks still playing or queued, from the phase's ledger."""

    def count(goals: frozenset[Goal]) -> int:
        return sum(1 for a in asks if a.goal in goals and a.status is AskStatus.PENDING)

    return count(_PURPOSE_ASKS), count(_IDENTITY_ASKS)


def _of[C](step: Step, kind: type[C]) -> list[C]:
    return [c for c in step.commands if isinstance(c, kind)]


# --- The state machine ------------------------------------------------------------------


class CallMachine(RuleBasedStateMachine):
    """One call, driven by the executors' results in any realistic order."""

    def __init__(self) -> None:
        super().__init__()
        self.world: World | None = None
        self.facts = _Facts()
        self.records: list[_Record] = []
        self.new_records: list[_Record] = []

    # --- Rules ----------------------------------------------------------------------------

    @initialize(caller=caller_kinds)
    def pick_up(self, caller: str) -> None:
        self.world = World(CALLERS[caller])
        self._take([self.world.start()])

    # Every rule but `late_result` applies only to a live call; after the end, late results
    # check that they're no-ops. Hang-ups and aborts are rare (one roll in eight),
    # or most calls would end before reaching a hold.

    @rule(how=st.sampled_from(EndHow))
    @precondition(lambda self: self._has_line())
    def end_current_line(self, how: EndHow) -> None:
        self._run(EndCurrent(how))

    @rule(how=st.sampled_from([EndHow.INTERRUPTED_NOTHING, EndHow.INTERRUPTED_PARTIAL]))
    @precondition(lambda self: self._has_line())
    def interrupt_current_line(self, how: EndHow) -> None:
        """A barge-in before the line's question was heard."""
        self._run(SpeechStarted())
        self._run(EndCurrent(how), keep=True)

    @rule()
    @precondition(lambda self: self._has_line())
    def finish_current_line(self) -> None:
        self._run(EndCurrent(EndHow.FINISHED))

    @rule(pick=picks)
    @precondition(lambda self: self._is_live())
    def end_stale_line(self, pick: int) -> None:
        self._run(EndStale(pick))

    @rule()
    @precondition(lambda self: self._has_line())
    def line_started(self) -> None:
        self._run(LineStarted())

    @rule(answers=st.booleans(), stale=st.booleans(), pick=picks)
    @precondition(lambda self: self._is_live())
    def owner_replies(self, answers: bool, stale: bool, pick: int) -> None:
        self._run(OwnerReplies(answers, stale, pick))

    @rule(kind=st.sampled_from(["rung", "failed", "cancelled"]), stale=st.booleans(), pick=picks)
    @precondition(lambda self: self._is_live())
    def ring_report(
        self, kind: Literal["rung", "failed", "cancelled"], stale: bool, pick: int
    ) -> None:
        self._run(RingReport(kind, stale, pick))

    @rule(pick=picks, stale=st.booleans())
    @precondition(lambda self: self._is_live())
    def fire_timer(self, pick: int, stale: bool) -> None:
        self._run(FireTimer(pick, stale))

    @rule(pick=picks)
    @precondition(lambda self: self.world is not None and self.world.has_restarted_timer())
    def fire_restarted_timers_old_generation(self, pick: int) -> None:
        """The restart race: a timer was restarted, and its earlier generation fires."""
        self._run(FireTimer(pick, stale=True))

    @rule(pick=picks)
    @precondition(lambda self: self._is_live())
    def fire_phase_timer(self, pick: int) -> None:
        self._run(FireTimer(pick, stale=False, timers=PHASE_TIMERS))

    @rule(
        late=st.one_of(
            st.builds(EndStale, picks),
            st.builds(OwnerReplies, st.booleans(), st.just(True), picks),
            st.builds(FireTimer, picks, st.just(True)),
        )
    )
    @precondition(lambda self: self.world is not None and self.world.phase is Phase.ENDED)
    def late_result(self, late: Operation) -> None:
        """A result that arrives after the call ended (the only rule left then)."""
        self._run(late)

    @rule(pick=picks, fails=st.sampled_from([False, False, False, True]))
    @precondition(lambda self: self.world is not None and bool(self.world.screenings_pending))
    def screening_result(self, pick: int, fails: bool) -> None:
        self._run(ScreeningReport(pick, fails))

    @rule(pick=picks)
    @precondition(lambda self: self.world is not None and bool(self.world.screenings_pending))
    def screening_completed(self, pick: int) -> None:
        self._run(ScreeningReport(pick, fails=False))

    @rule(pick=picks)
    @precondition(lambda self: self.world is not None and bool(self.world.screenings_pending))
    def screening_completed_again(self, pick: int) -> None:
        """A second copy of the rule above: Hypothesis has no rule weights, and screening
        results drive every decision, so they're picked more often."""
        self._run(ScreeningReport(pick, fails=False))

    @rule(answers=st.booleans())
    @precondition(lambda self: self.world is not None and self.world.state.phase.ring is not None)
    def owner_replies_to_current_ring(self, answers: bool) -> None:
        self._run(OwnerReplies(answers, stale=False))

    @rule(content=turn_contents)
    @precondition(lambda self: self._is_live())
    def caller_turn(self, content: TurnContent) -> None:
        self._run(CallerTurn(content))

    @rule(content=turn_contents)
    @precondition(lambda self: self._is_live())
    def caller_says(self, content: TurnContent) -> None:
        """A whole spoken turn: speech starts, ends, then the transcript."""
        self.new_records = []
        operations: tuple[Operation, ...] = (SpeechStarted(), SpeechEnded(), CallerTurn(content))
        for operation in operations:
            self._run(operation, keep=True)

    @rule()
    @precondition(lambda self: self._is_live())
    def speech_started(self) -> None:
        self._run(SpeechStarted())

    @rule()
    @precondition(lambda self: self._is_live())
    def speech_ended(self) -> None:
        self._run(SpeechEnded())

    @rule(roll=st.integers(min_value=0, max_value=7))
    @precondition(lambda self: self._is_live())
    def hang_up(self, roll: int) -> None:
        """Rare while screening; common on hold and while closing, where it matters most."""
        if roll == 0 or (roll < 4 and self._phase() in _HANG_UP_PHASES):
            self._run(HangUp())

    @rule(roll=st.integers(min_value=0, max_value=7))
    @precondition(lambda self: self._is_live())
    def abort(self, roll: int) -> None:
        """The actor's abort after an impossible event; rare, like a hang-up."""
        if roll == 0:
            self._run(Abort())

    def _phase(self) -> Phase | None:
        return None if self.world is None else self.world.phase

    def _is_live(self) -> bool:
        return self.world is not None and self.world.phase is not Phase.ENDED

    def _has_line(self) -> bool:
        return self.world is not None and self.world.state.floor.current is not None

    def _run(self, operation: Operation, keep: bool = False) -> None:
        if self.world is None:
            return
        if not keep:
            self.new_records = []
        self._take(self.world.apply(operation), keep=True)

    def _take(self, steps: list[Step], keep: bool = False) -> None:
        if not keep:
            self.new_records = []
        for step in steps:
            before = self.facts
            taken_in = _take_in(before, step, CONFIG)
            with_asks, new_asks = _with_new_asks(taken_in, step)
            after = _commit(with_asks, step)
            record = _Record(step, before, taken_in, after, new_asks)
            self.facts = after
            self.records.append(record)
            self.new_records.append(record)

    # --- Invariants -----------------------------------------------------------------------

    @invariant()
    def decided_implies_did(self) -> None:
        """M1: a decision's actions take effect in the same transition. A ring decision
        sends `RingOwner` (attempt 1) and starts the handoff timeout; an ending decision
        moves to `ending` with its resolution."""
        for record in self.new_records:
            step = record.step
            for _, decision in step.decisions:
                rings = [r for r in _of(step, RingOwner) if r.attempt == 1]
                timers = {s.timer for s in _of(step, StartTimer)}
                if any(isinstance(a, RingOwnerAction) for a in decision.actions):
                    name = "decided_implies_did"
                    assert step.before.phase.ring is None, f"{name}: a ring is already active"
                    assert len(rings) == 1, f"{name}: ring decided, sent {rings}"
                    assert ev.TimerName.HANDOFF_TIMEOUT in timers, f"{name}: no handoff timeout"
                    assert step.after.phase.phase is Phase.HOLDING, f"{name}: not holding"
                else:
                    assert rings == [], f"decided_implies_did: ring sent without a decision {rings}"
                for action in decision.actions:
                    if isinstance(action, EndCallAction):
                        after = step.after.phase
                        assert after.phase in (Phase.ENDING, Phase.ENDED), (
                            f"decided_implies_did: ending decided, phase {after.phase}"
                        )
                        assert after.resolution is action.resolution, (
                            f"decided_implies_did: {action.resolution} decided, "
                            f"{after.resolution} kept"
                        )

    @invariant()
    def forwarded_stays_forwarded(self) -> None:
        """Spec §7.6: while holding, no screening and no ring cancel, and the hold doesn't
        end, except on the owner's answer or decline for the current ring, the handoff
        timeout, a hang-up or an abort."""
        for record in self.new_records:
            step = record.step
            before = step.before
            if before.phase.phase is not Phase.HOLDING:
                continue
            event, ring = step.event, before.phase.ring
            ends_hold = (
                isinstance(event, ev.CallerHungUp | ev.CallAborted)
                or (
                    isinstance(event, ev.OwnerAnswered | ev.OwnerDeclined)
                    and ring is not None
                    and event.ring_id == ring.ring_id
                )
                or (
                    isinstance(event, ev.TimerFired)
                    and event.timer in _HOLD_ENDING_TIMERS
                    and before.timers.get(event.timer) == event.generation
                )
            )
            if ends_hold:
                continue
            assert step.after.phase.phase is Phase.HOLDING, (
                f"forwarded_stays_forwarded: {type(event).__name__} ended the hold"
            )
            assert _of(step, RunScreener) == [], "forwarded_stays_forwarded: screened on hold"
            assert _of(step, CancelOwnerRing) == [], "forwarded_stays_forwarded: ring cancelled"

    @invariant()
    def at_most_one_active_ring(self) -> None:
        """D6: one ring at a time. A new ring id is sent only when none is active, every
        `RingOwner` is for the active ring, and a ring exists only while holding."""
        for record in self.new_records:
            step = record.step
            sent = _of(step, RingOwner)
            assert len(sent) <= 1, f"at_most_one_active_ring: {sent}"
            for ring_command in sent:
                active = step.after.phase.ring
                assert active is not None and active.ring_id == ring_command.ring_id, (
                    f"at_most_one_active_ring: {ring_command.ring_id} sent, active {active}"
                )
                if ring_command.attempt == 1:
                    assert step.before.phase.ring is None, "at_most_one_active_ring: second ring"
            phase = step.after.phase
            assert phase.ring is None or phase.phase is Phase.HOLDING, (
                f"at_most_one_active_ring: a ring outlives the hold in {phase.phase}"
            )

    @invariant()
    def ring_level_unconnected_has_notice(self) -> None:
        """M3 (spec §7.5): a call whose ring the owner neither answered nor declined ends
        with exactly one missed-call notice; never more than one call notice."""
        for record in self.new_records:
            for ended in _call_ends(record.step) or ():
                kinds = [(n.kind,) for n in ended.notices.notices]
                assert len(kinds) <= 1, f"ring_level_unconnected_has_notice: {kinds}"
                # `after`: an answer that ends the call in this very step (voice gone) is
                # an answer, not a missed call (tr-8 re-review).
                if record.after.ring_unanswered and ended.was_answered:
                    assert kinds == [
                        (
                            NoticeKind.MESSAGE
                            if record.step.after.phase.message
                            else NoticeKind.MISSED_CALL,
                        )
                    ], f"ring_level_unconnected_has_notice: {kinds}"

    @invariant()
    def promise_has_saved_message(self) -> None:
        """Disclosure-and-trust: the receptionist may promise to pass a message on exactly
        when a message is saved, in this decision or an earlier one."""
        for record in self.new_records:
            for policy_input, decision in record.step.decisions:
                promised = Commitment.PASS_MESSAGE_ON in decision.directive.allowed_commitments
                saved = policy_input.message is not None or any(
                    isinstance(a, SaveMessageAction) for a in decision.actions
                )
                assert promised == saved, f"promise_has_saved_message: {decision.directive}"

    @invariant()
    def importance_is_frozen_after_ring_gate(self) -> None:
        """New evidence may lower scores before the ring gate; an authorised hold is frozen."""
        for record in self.new_records:
            before = record.step.before.phase.importance
            after = record.step.after.phase.importance
            if before is not None and record.step.before.phase.phase is Phase.HOLDING:
                assert after is not None and after.score == before.score, (
                    f"importance_is_frozen_after_ring_gate: {before} → {after}"
                )

    @invariant()
    def notice_push_after_call_ended_before_post_call(self) -> None:
        """Spec §7.5: each call notice is pushed after the call's end is written and
        before the post-call job; every notice follows the same delivery path."""
        for record in self.new_records:
            ends = _call_ends(record.step)
            if ends is None:
                continue
            (ended,) = ends
            commands = record.step.commands
            end_at = next(
                i for i, c in enumerate(commands) if isinstance(c, Persist) and c.item == ended
            )
            pushes = [i for i, c in enumerate(commands) if isinstance(c, NotifyOwner)]
            post = [i for i, c in enumerate(commands) if c == Persist(EnqueuePostCall())]
            priority = list(ended.notices.notices)
            assert len(pushes) == len(priority), f"notice_push: {pushes} for {priority}"
            assert all(end_at < i for i in pushes), "notice_push: pushed before CallEnded"
            if post:
                assert all(i < post[0] for i in pushes), "notice_push: after post-call"

    @invariant()
    def emergency_never_neutral_closed(self) -> None:
        """Spec §7.5 row 7: an emergency is never closed on risk."""
        for record in self.new_records:
            for policy_input, decision in record.step.decisions:
                if is_emergency(policy_input.claims):
                    assert decision.directive.goal is not Goal.NEUTRAL_CLOSE, (
                        "emergency_never_neutral_closed"
                    )

    @invariant()
    def no_grant_without_successful_screening(self) -> None:
        """Spec §7.5 (owner): a forward grant only for a call the policy rang, whose last
        applied risk wasn't high."""
        for record in self.new_records:
            for ended in _call_ends(record.step) or ():
                if isinstance(ended.grant_write, SetGrant):
                    facts = record.after
                    assert facts.rang, f"no_grant_without_successful_screening: {facts}"

    @invariant()
    def resolution_is_last_commitment(self) -> None:
        """M10: the call ends with its last commitment (an ending decision, the owner's
        answer, the silence goodbye, a block) and its normal `ended_by`, even when the line
        was interrupted, failed or the caller hung up during it. An abort ends it
        UNRESOLVED / ERROR. Otherwise it ends with the decided resolution (a saved message,
        a heard delivery) or UNRESOLVED, by hang-up or error (triage Task 8, Decision 2)."""
        for record in self.new_records:
            ends = _call_ends(record.step)
            if ends is None:
                continue
            (ended,) = ends
            facts = record.after
            got = (ended.resolution, ended.ended_by)
            if facts.aborted:
                expected = (Resolution.UNRESOLVED, EndedBy.ERROR)
            elif facts.commitment is not None:
                expected = facts.commitment
            elif isinstance(record.step.event, ev.CallerHungUp):
                expected = (facts.decided or Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP)
            else:
                expected = (facts.decided or Resolution.UNRESOLVED, EndedBy.ERROR)
            assert got == expected, f"resolution_is_last_commitment: {got}, expected {expected}"

    @invariant()
    def disclosure_before_responder_text(self) -> None:
        """M8: until the caller has heard the AI disclosure in full, every Responder line
        carries the disclosure sentence as its prefix."""
        for record in self.new_records:
            for speak in _of(record.step, Speak):
                if not isinstance(speak.content, DirectiveSpeech):
                    continue
                if record.taken_in.disclosure_heard:
                    continue
                assert speak.prefix in DISCLOSURES, (
                    f"disclosure_before_responder_text: {speak.utterance_id} "
                    f"has prefix {speak.prefix!r}"
                )

    @invariant()
    def post_call_last_and_once(self) -> None:
        """Post-call work is enqueued once, as the last command of the ending transition,
        never for a blocked number; the ending starts no line or timer and leaves nothing
        running; after it, nothing happens."""
        post_calls = [
            r
            for r in self.records
            if _of(r.step, Persist)
            and any(isinstance(p.item, EnqueuePostCall) for p in _of(r.step, Persist))
        ]
        assert len(post_calls) <= 1, "post_call_last_and_once: enqueued twice"
        assert sum(len(_call_ends(r.step) or []) for r in self.records) <= 1, (
            "post_call_last_and_once: the call ended twice"
        )
        for record in self.new_records:
            step = record.step
            if record.before.call_ended:
                assert step.commands == (), (
                    f"post_call_last_and_once: {step.commands} after the end"
                )
                continue
            if _call_ends(step) is None:
                continue
            assert _of(step, Speak) == [] and _of(step, StartTimer) == [], (
                f"post_call_last_and_once: ending starts work {step.commands}"
            )
            assert step.after.timers == {} and step.after.floor.current is None, (
                "post_call_last_and_once: work left running after the end"
            )
            assert step.after.phase.phase is Phase.ENDED
            event = step.event
            blocked = isinstance(event, ev.CallerFileReady) and event.caller_file.is_blocked
            if not blocked:
                assert step.commands[-1] == Persist(EnqueuePostCall()), (
                    f"post_call_last_and_once: post-call isn't last in {step.commands}"
                )

    @invariant()
    def stale_results_are_noops(self) -> None:
        """A result whose id isn't current (line, ring, timer generation) changes nothing.
        An older or frozen screening is logged as an event, never added to decision history."""
        for record in self.new_records:
            step = record.step
            if step.stale:
                assert (step.after, step.commands) == (step.before, ()), (
                    f"stale_results_are_noops: {step.event} changed the call"
                )
                continue
            event = step.event
            if not isinstance(event, ev.ScreeningCompleted | ev.ScreeningFailed):
                continue
            if _screening_acts(step):
                continue
            before = step.before
            if before.phase.phase in (Phase.ENDED, Phase.ABORTING, Phase.REJECTED):
                expected = before
            else:
                history = before.phase.claims_history
                expected = replace(
                    before,
                    phase=replace(
                        before.phase,
                        claims_history=history,
                        running_screenings=before.phase.running_screenings - {event.turn_index},
                    ),
                )
            assert (step.after, step.commands) == (expected, ()), (
                f"stale_results_are_noops: screening of turn {event.turn_index} acted"
            )

    @invariant()
    def agent_never_ends_unresolved(self) -> None:
        """N6e: the agent ends a call only with a decided resolution; an unresolved call was
        ended by the caller, silence or an error (the legacy outcome bridge's check, kept
        after Task 10 removed the bridge). One exception by design (Plan 3d): the duration
        limit is the agent ending a call that reached no result."""
        for record in self.new_records:
            if record.after.limit_reached and not record.after.aborted:
                continue  # Plan 3d: a call-duration limit is the agent ending it unresolved
            for ended in _call_ends(record.step) or []:
                assert not (
                    ended.resolution is Resolution.UNRESOLVED and ended.ended_by is EndedBy.AGENT
                ), "agent_never_ends_unresolved"

    @invariant()
    def holding_never_ends_for_silence(self) -> None:
        """N3: a forwarded call on hold never starts silence timers and never ends for
        silence (checked on the commands and the call end)."""
        for record in self.new_records:
            step = record.step
            if step.before.phase.phase is not Phase.HOLDING:
                continue
            started = [s.timer for s in _of(step, StartTimer) if s.timer in _SILENCE_TIMERS]
            assert started == [], f"holding_never_ends_for_silence: {started} on hold"
            for ended in _call_ends(step) or []:
                assert ended.ended_by is not EndedBy.CALLER_SILENT, (
                    "holding_never_ends_for_silence: hold ended for silence"
                )

    @invariant()
    def silence_armed_only_in_screening(self) -> None:
        """Consistency check of the reducer's own state against design §6.1 (N3):
        `silence_armed` is true in `screening` and false in every other phase."""
        if self.world is None:
            return
        state = self.world.state
        armed = state.floor.silence_armed
        assert armed == (state.phase.phase is Phase.SCREENING), (
            f"silence_armed_only_in_screening: armed={armed} in {state.phase.phase}"
        )

    @invariant()
    def confirmations_at_most_two_per_call(self) -> None:
        """Identity design §3.7 (owner): at most `max_confirmations_per_call` confirmations
        are heard in one call."""
        made = self.facts.made(_CONFIRM_ASKS)
        assert made <= CONFIG.max_confirmations_per_call, (
            f"confirmations_at_most_two_per_call: {made} confirmations made"
        )

    @invariant()
    def pair_never_confirmed_twice(self) -> None:
        """Identity design §3.7 (owner): a pair of names is confirmed at most once; once heard,
        it's settled by the next screening and never asked again."""
        if self.world is None:
            return
        pairs = [
            a.confirming.pair
            for a in self.world.state.phase.asks
            if a.goal is Goal.CONFIRM_NAME and a.delivered and a.confirming is not None
        ]
        assert len(pairs) == len(set(pairs)), f"pair_never_confirmed_twice: {pairs}"

    @invariant()
    def confirmation_not_counted_as_identity_ask(self) -> None:
        """Identity design §3.7 (owner): a confirmation never counts toward
        `max_identity_clarifications`: every decision's identity count is the identity asks
        heard, whatever confirmations were made."""
        for record in self.new_records:
            for policy_input, _ in record.step.decisions:
                identity = (
                    record.taken_in.made(_IDENTITY_ASKS)
                    + _pending(record.step.before.phase.asks)[1]
                )
                assert policy_input.asks.identity_made == identity, (
                    "confirmation_not_counted_as_identity_ask: "
                    f"{policy_input.asks.identity_made} counted, {identity} identity asks"
                )

    @invariant()
    def answered_question_never_reasked(self) -> None:
        """M14: once an applied screening holds a confident purpose, the purpose isn't
        asked again; once a full name is given, the caller is not asked for it again."""
        for record in self.new_records:
            for ask in record.new_asks:
                if ask.goal is Goal.LEARN_PURPOSE:
                    assert not record.taken_in.purpose_given, (
                        f"answered_question_never_reasked: purpose asked again {ask}"
                    )
                if ask.goal is Goal.LEARN_IDENTITY:
                    assert not record.taken_in.name_given, (
                        f"answered_question_never_reasked: name asked again {ask}"
                    )

    @invariant()
    def limits_count_made_asks(self) -> None:
        """M14: the policy's limits count asks whose question was delivered; an unheard ask
        doesn't count, and after `max_unheard_reasks` unheard asks of a kind that kind isn't
        asked again (tr-7 ruling). The counts the policy sees match the asks the caller
        actually heard, and made asks never exceed the limits."""
        for record in self.new_records:
            facts = record.taken_in
            for policy_input, _ in record.step.decisions:
                seen = policy_input.asks
                # A question still playing or queued counts as made (tr-8 review); which ones
                # are pending is the ledger's own bookkeeping, the heard ones are the world's.
                pending = _pending(record.step.before.phase.asks)
                heard = (
                    facts.made(_PURPOSE_ASKS) + pending[0],
                    facts.made(_IDENTITY_ASKS) + pending[1],
                )
                missed = (facts.unheard(_PURPOSE_ASKS), facts.unheard(_IDENTITY_ASKS))
                assert (seen.purpose_made, seen.identity_made) == heard, (
                    f"limits_count_made_asks: policy saw {seen}, heard {heard}"
                )
                assert (seen.purpose_unheard, seen.identity_unheard) == missed, (
                    f"limits_count_made_asks: policy saw {seen}, unheard {missed}"
                )
        facts = self.facts
        assert facts.made(_PURPOSE_ASKS) <= CONFIG.max_purpose_asks, (
            f"limits_count_made_asks: {facts.made(_PURPOSE_ASKS)} purpose asks made"
        )
        assert facts.made(_IDENTITY_ASKS) <= CONFIG.max_identity_clarifications, (
            f"limits_count_made_asks: {facts.made(_IDENTITY_ASKS)} identity asks made"
        )

    @invariant()
    def acknowledgement_closes_only_after_a_heard_wrap_up_line(self) -> None:
        """Triage Decision 2 (amended by owner ruling D3(B), vfix2): an acknowledgement ends
        the call only in screening, with a decided wrap-up whose line was heard, and only on
        a filler turn or the screening of a turn the screener marked a closing
        acknowledgement that is the caller's newest turn and the recorded wrap-up reply turn
        (vfix2 review M2). A failed screening never closes."""
        for record in self.new_records:
            step = record.step
            for policy_input, _ in step.decisions:
                if not policy_input.caller_acknowledged:
                    continue
                before = step.before.phase
                assert before.phase is Phase.SCREENING and before.wrap_up is not None, (
                    f"acknowledgement_closes_only_after_a_heard_wrap_up_line: {before.phase}"
                )
                assert before.wrap_up_line_made, (
                    "acknowledgement_closes_only_after_a_heard_wrap_up_line: line not heard"
                )
                event = step.event
                by_filler = isinstance(event, ev.CallerTurnFinal) and phase_module.is_filler(
                    event.text
                )
                by_screener = (
                    isinstance(event, ev.ScreeningCompleted)
                    and event.claim.intent.is_closing_acknowledgement
                    and event.turn_index == before.latest_turn_index
                    and event.turn_index == before.wrap_up_reply_turn
                )
                assert by_filler or by_screener, (
                    "acknowledgement_closes_only_after_a_heard_wrap_up_line: closed on "
                    f"{type(event).__name__}"
                )

    @invariant()
    def blocked_number_never_speaks(self) -> None:
        """Spec A6: a blocked number is never answered. One minimal call-end record, no
        speech, no timers, no post-call."""
        if self.world is None or not self.world.caller.is_blocked or not self.records:
            return
        first = self.records[0].step
        never_answered = CallEnded(
            Resolution.BLOCKED, EndedBy.AGENT, AT, was_answered=False, number_e164="+919990000001"
        )
        assert first.commands == (Persist(never_answered),), (
            f"blocked_number_never_speaks: {first.commands}"
        )
        assert all(r.step.commands == () for r in self.records[1:]), (
            "blocked_number_never_speaks: a blocked call did something after its record"
        )

    @invariant()
    def closing_line_is_followed(self) -> None:
        """M10, rt-4: while the call is closing, its closing line is playing, queued or a
        retry waiting for the caller, so its end ends the call."""
        if self.world is None:
            return
        state = self.world.state
        if state.phase.phase not in (*_CLOSING_PHASES, Phase.ABORTING):
            return
        closing = state.phase.closing
        floor = state.floor
        waiting = {line.intent.utterance_id for line in (floor.queued, floor.pending_retry) if line}
        if floor.current is not None:
            waiting.add(floor.current.utterance_id)
        assert closing is not None and closing.utterance_id in waiting, (
            f"closing_line_is_followed: closing {closing} not in {waiting}"
        )

    @invariant()
    def after_hold_always_resolves(self) -> None:
        """Owner ruling: `after_hold` waits only on the hold turn's screening, which the
        runner bounds; that screening is always running."""
        if self.world is None:
            return
        phase = self.world.state.phase
        if phase.phase is Phase.AFTER_HOLD:
            assert phase.hold_turn in phase.running_screenings, (
                f"after_hold_always_resolves: hold turn {phase.hold_turn} isn't being screened"
            )

    @invariant()
    def never_talks_over_the_caller(self) -> None:
        """Owner ruling (2026-11-15): the floor never starts a line while the caller is
        talking. (The abort apology is the abort path's, not the floor's.)"""
        for record in self.new_records:
            step = record.step
            if step.caller_talking_before and not isinstance(step.event, ev.CallerSpeechEnded):
                if isinstance(step.event, ev.CallAborted):
                    continue
                assert _of(step, Speak) == [], (
                    f"never_talks_over_the_caller: {type(step.event).__name__} spoke"
                )


def test_call_invariants_hold() -> None:
    """Fails if any sequence of caller, speech, screening, owner, effect and timer results
    breaks a call guarantee: decided ⇒ did, a forwarded call stays forwarded, one active
    ring, outcome = last commitment, disclosure before Responder text, post-call last and
    once, stale results are no-ops, legacy outcomes map, no silence end on hold, the ask
    limits, a blocked number never speaks."""
    run_state_machine_as_test(CallMachine, settings=SETTINGS)


class LimitedCallMachine(CallMachine):
    """The same call with the duration limit on (Plan 3d Task 3): `fire_timer` and the late
    results now include the two lifetime timers, at any point, current or stale."""

    @initialize(caller=caller_kinds)
    def pick_up(self, caller: str) -> None:
        self.world = World(CALLERS[caller], timeouts=LIMITED_TIMEOUTS)
        self._take([self.world.start()])


def test_call_invariants_hold_with_the_duration_limit() -> None:
    """Fails if a time-limit goodbye or hard deadline, fired at any point of a random call,
    breaks a call guarantee: decided ⇒ did, one ring, disclosure first, post-call last and
    once, stale results no-ops, a blocked number never speaks."""
    run_state_machine_as_test(LimitedCallMachine, settings=SETTINGS)


# --- Metamorphic: injected Responder failures ---------------------------------------------


# Found by this property (2026-11-15): two purpose-ask replies to a saved contact both fail
# at the first token; once-per-goal templates left the second unspoken, so the call
# re-asked instead of ringing. Pinned so the regression is checked on every run.
_TWO_FAILED_PURPOSE_ASKS: list[Operation] = [
    *[EndCurrent(EndHow.FINISHED)] * 9,
    CallerTurn(TurnContent()),
    CallerTurn(TurnContent()),
    EndCurrent(EndHow.FINISHED),
    EndCurrent(EndHow.FINISHED),
    ScreeningReport(1, fails=False),
]


@given(
    caller=st.sampled_from(["unknown", "contact"]),
    script=st.lists(script_operations(), min_size=15, max_size=60),
)
@example(caller="contact", script=_TWO_FAILED_PURPOSE_ASKS)
@SETTINGS
def test_responder_failures_do_not_change_actions(caller: str, script: list[Operation]) -> None:
    """M2: fails if a Responder that fails before speaking changes what the call does. The
    same script runs with every line finishing, then with every Responder line failing at
    the first token; the rings sent and the call end must be the same.

    Excluded (owner, 2026-11-15): runs where a decision is made while a template retry is
    still waiting behind caller speech. The caller hasn't heard that line, so a different
    decision is legitimate (see test_decision_while_retry_waits_may_differ)."""
    finishing = run_script(CALLERS[caller], script, responder_failures_only=False)
    failing = run_script(CALLERS[caller], script, responder_failures_only=True)
    assume(not decided_while_retry_waits(failing))
    assert commands_of(failing, RingOwner) == commands_of(finishing, RingOwner)
    assert _ends(failing) == _ends(finishing)


def decided_while_retry_waits(world: World) -> bool:
    """Whether the policy ran while a failed line's template retry waited for the caller to
    stop talking (rt-3: the floor never starts a line over a talking caller)."""
    return any(step.decisions and step.before.floor.pending_retry for step in world.steps)


def _turn() -> CallerTurn:
    return CallerTurn(TurnContent(None, None, None, high_risk=False, filler=False, language="en"))


_FINISH = EndCurrent(EndHow.FINISHED)
# Explicit screening authorises each question; pending replies are acknowledgements.
# An identity Responder question can fail while the caller talks, so the next screening
# arrives before its retry plays. Purpose questions are fixed and bypass this failure.
_HEARD = EndCurrent(EndHow.INTERRUPTED_AFTER_QUESTION)
_ASK_FAILS_WHILE_CALLER_TALKS: list[Operation] = [
    _FINISH,
    _turn(),
    _HEARD,
    ScreeningReport(0, fails=False),
    _HEARD,
    _turn(),
    _HEARD,
    ScreeningReport(1, fails=False),
    SpeechStarted(),
    _FINISH,
    _turn(),
    ScreeningReport(2, fails=False),
]


@pytest.mark.parametrize(
    "caller, retries_wait, rings", [("unknown", True, 0), ("contact", False, 1)]
)
def test_decision_while_retry_waits_may_differ(caller: str, retries_wait: bool, rings: int) -> None:
    """Fails if identity Responder failures no longer exercise the M2 retry exclusion,
    or fixed purpose questions still wait for a Responder retry before deciding.
    """
    finishing = run_script(
        CALLERS[caller], _ASK_FAILS_WHILE_CALLER_TALKS, responder_failures_only=False
    )
    failing = run_script(
        CALLERS[caller], _ASK_FAILS_WHILE_CALLER_TALKS, responder_failures_only=True
    )
    assert decided_while_retry_waits(failing) is retries_wait
    assert not decided_while_retry_waits(finishing)
    assert len(commands_of(finishing, RingOwner)) == rings
    assert len(commands_of(failing, RingOwner)) == rings


def _ends(world: World) -> list[CallEnded]:
    return [p.item for p in commands_of(world, Persist) if isinstance(p.item, CallEnded)]


# --- The properties can fail -------------------------------------------------------------


def test_properties_catch_a_planted_bug(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the invariants can't catch a reducer that decides to ring the owner but
    doesn't send the ring: proof that `decided_implies_did` can fail."""
    real_start_hold = phase_module._start_hold

    def hold_without_ring(out: PhaseOutput, directive: Directive, context: object) -> PhaseOutput:
        # `context` is phase's private `_Context`; the test passes it through untouched.
        held = real_start_hold(out, directive, context)  # type: ignore[arg-type]
        kept = tuple(c for c in held.commands if not isinstance(c, RingOwner))
        return replace(held, commands=kept)

    monkeypatch.setattr(phase_module, "_start_hold", hold_without_ring)
    first_failure = settings(
        SETTINGS,
        phases=(HypothesisPhase.generate,),
        report_multiple_bugs=False,
        print_blob=False,
    )
    with pytest.raises(AssertionError, match="decided_implies_did"):
        run_state_machine_as_test(CallMachine, settings=first_failure)


def _first_failure() -> settings:
    return settings(
        SETTINGS,
        phases=(HypothesisPhase.generate,),
        report_multiple_bugs=False,
        print_blob=False,
    )


def test_properties_catch_a_dropped_missed_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if `ring_level_unconnected_has_notice` can't catch a call end that drops the
    missed-call notice of an unanswered ring (M3, tr-8 review I3)."""
    real = phase_module.call_notices

    def without_missed_call(facts: object) -> object:
        outcome = real(facts)  # type: ignore[arg-type]  # the planted wrapper passes it on
        kept = tuple(n for n in outcome.notices if n.kind is not NoticeKind.MISSED_CALL)
        return replace(outcome, notices=kept)

    monkeypatch.setattr(phase_module, "call_notices", without_missed_call)
    with pytest.raises(AssertionError, match=r"ring_level_unconnected_has_notice|notice_push"):
        run_state_machine_as_test(CallMachine, settings=_first_failure())


def test_properties_catch_a_lost_push(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if `notice_push_after_call_ended_before_post_call` can't catch a call end
    that writes a priority notice but never pushes it (tr-8 review I3)."""
    real_end = phase_module.end_call

    def end_without_push(*args: object, **kwargs: object) -> object:
        out = real_end(*args, **kwargs)  # type: ignore[arg-type]  # passes through
        kept = tuple(c for c in out.commands if not isinstance(c, NotifyOwner))
        return replace(out, commands=kept)

    monkeypatch.setattr(phase_module, "end_call", end_without_push)
    with pytest.raises(AssertionError, match="notice_push"):
        run_state_machine_as_test(CallMachine, settings=_first_failure())
