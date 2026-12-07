"""The phase: ring at decision, hold and after-hold, retries, screening, the ask ledger and
ending (runtime design §6.6, §6.7)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from receptionist.core import directives
from receptionist.core.call import events as ev
from receptionist.core.call.commands import (
    CallEnded,
    CancelOwnerRing,
    CancelScreening,
    CancelTimer,
    DecisionRecorded,
    DirectiveSpeech,
    EnqueuePostCall,
    FixedSpeech,
    NotifyOwner,
    Persist,
    RingOwner,
    RunScreener,
    Speak,
    StartTimer,
    StopSpeaking,
)
from receptionist.core.call.events import TimerName
from receptionist.core.call.state import AskStatus, HoldEnd, Phase
from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.models import (
    CallerFile,
    EndedBy,
    IdentityRecord,
    IdentityStatus,
    PurposeCategory,
    Resolution,
    RestrictedRequest,
    RuleAction,
    RuleScope,
    Verification,
)
from tests.core.call.driver import (
    AMBIGUOUS,
    AT,
    STRONG_NUMBER_MATCH,
    Call,
    of_type,
    only,
)
from tests.core.factories import OWNER, RAHUL_SHARMA, caller_file, claims, rule

LINES = fixed_lines("en", OWNER)
PERSONAL = claims(
    name="Rahul", surname="Sharma", purpose=PurposeCategory.PERSONAL, purpose_confidence=0.9
)
NO_PURPOSE = claims(
    name="Ravi", surname="Patel", purpose=PurposeCategory.UNKNOWN, purpose_confidence=0.2
)
_ASKS_OTP = frozenset({RestrictedRequest.OTP_OR_CODE})
RISKY_PERSONAL = claims(purpose=PurposeCategory.PERSONAL, requests=_ASKS_OTP)
RISKY_NO_PURPOSE = claims(
    purpose=PurposeCategory.UNKNOWN, purpose_confidence=0.2, requests=_ASKS_OTP
)


def _ended(commands: tuple[object, ...]) -> CallEnded:
    ends = [c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, CallEnded)]
    assert len(ends) == 1, commands
    return ends[0]


def _decisions(commands: tuple[object, ...]) -> list[DecisionRecorded]:
    return [
        c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, DecisionRecorded)
    ]


def _holding_call() -> tuple[Call, tuple[object, ...]]:
    """A saved contact with a clear purpose: the decision forwards the call."""
    call = Call()
    call.answer(caller_file(RAHUL_SHARMA))
    call.turn("Hi, it's Rahul, about dinner tonight")
    call.finish_current()
    commands = call.screen(0, PERSONAL, STRONG_NUMBER_MATCH)
    assert call.phase is Phase.HOLDING
    return call, commands


def _screening_call(file: CallerFile | None = None) -> Call:
    """An unknown caller (or `file`), greeted and listening."""
    call = Call()
    call.answer(file or caller_file())
    return call


# --- Ring and hold ----------------------------------------------------------------------


def test_interrupted_hold_line_still_rings() -> None:
    """Fails if the ring waits for the hold line to finish, or if a barge-in on the hold line
    withdraws the ring (M1: actions take effect when decided)."""
    call, commands = _holding_call()
    ring = only(commands, RingOwner)
    assert (ring.ring_id, ring.attempt) == ("c1:r1", 1)
    hold_line = only(commands, Speak)
    assert hold_line.content == FixedSpeech(LINES.for_goal(Goal.HOLD_FOR_OWNER))

    call.send(ev.CallerSpeechStarted())
    after = call.send(ev.UtteranceEnded(hold_line.utterance_id, ev.Interrupted("let me")))
    assert call.phase is Phase.HOLDING
    assert of_type(after, CancelOwnerRing) == []


def test_voice_gone_while_holding_keeps_ring() -> None:
    """Fails if losing the voice withdraws a forwarded call (spec §7.6), or if the handoff
    timeout then leaves the call open instead of ending it as an error."""
    call, _ = _holding_call()
    call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    gone = call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    assert call.phase is Phase.HOLDING
    assert of_type(gone, CancelOwnerRing) == []

    timed_out = call.fire(TimerName.HANDOFF_TIMEOUT)
    ended = _ended(timed_out)
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.ERROR)


def test_voice_gone_outside_holding_ends_with_error() -> None:
    """Fails if a call keeps going in `screening` with no voice left to speak with."""
    call = Call()
    call.send(ev.CallerFileReady(caller_file()))
    call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    commands = call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    ended = _ended(commands)
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.ERROR)
    assert call.phase is Phase.ENDED


def test_turns_on_hold_are_not_screened() -> None:
    """Fails if a turn on hold is screened, or a late high-risk result withdraws the ring:
    the call is frozen at the ring decision (owner, 2026-11-14)."""
    call, _ = _holding_call()
    call.finish_current()
    on_hold = call.turn("Is she there?")
    assert of_type(on_hold, RunScreener) == []
    assert len(of_type(on_hold, Speak)) == 1

    late = call.screen(1, RISKY_PERSONAL)
    assert call.phase is Phase.HOLDING
    assert of_type(late, CancelOwnerRing) == []
    assert _decisions(late) == []


def test_hold_exit_screens_newest_turn() -> None:
    """Fails if a hold that ends without connecting screens every turn on hold (or none),
    so the message flow misses or repeats what was said on hold."""
    call, _ = _holding_call()
    call.finish_current()
    call.turn("Is she coming?")
    call.finish_current()
    call.turn("I'll wait")
    call.finish_current()

    exit_commands = call.fire(TimerName.HANDOFF_TIMEOUT)
    assert call.phase is Phase.AFTER_HOLD
    assert of_type(exit_commands, RunScreener) == [RunScreener(2)]

    decided = call.screen(2, PERSONAL, STRONG_NUMBER_MATCH)
    decision = _decisions(decided)[0]
    assert decision.directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE
    assert call.phase is Phase.SCREENING


def test_after_hold_without_hold_turn_decides_at_once() -> None:
    """Fails if a hold exit with nothing said on hold waits for a screening that will never
    come, so `after_hold` never resolves."""
    call, _ = _holding_call()
    commands = call.fire(TimerName.HANDOFF_TIMEOUT)
    assert of_type(commands, RunScreener) == []
    assert _decisions(commands)[0].directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE
    assert call.phase is Phase.SCREENING


def test_hangup_in_after_hold_keeps_first_cause() -> None:
    """Fails if a hang-up while the hold-exit screening runs overwrites how the hold ended."""
    call, _ = _holding_call()
    call.finish_current()
    call.turn("Still there?")
    call.fire(TimerName.HANDOFF_TIMEOUT)
    commands = call.send(ev.CallerHungUp())
    ended = _ended(commands)
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP)
    assert call.state.phase.hold_end is HoldEnd.TIMED_OUT


def test_turn_in_after_hold_screened_after_decision() -> None:
    """Fails if a turn during the hold-exit screening is screened at once (racing the
    decision) or never."""
    call, _ = _holding_call()
    call.finish_current()
    call.turn("Hello?")
    call.fire(TimerName.HANDOFF_TIMEOUT)
    late_turn = call.turn("Can you hear me?")
    assert of_type(late_turn, RunScreener) == []

    decided = call.screen(1, PERSONAL, STRONG_NUMBER_MATCH)
    assert len(_decisions(decided)) == 1
    assert of_type(decided, RunScreener) == [RunScreener(2)]


# --- Retries and answers ----------------------------------------------------------------


def test_ring_failure_schedules_retry_with_same_ring_id() -> None:
    """Fails if a failed ring is dropped (a silent miss) or retried under a new ring id, so
    the owner sees two rings."""
    call, commands = _holding_call()
    card = only(commands, RingOwner).card
    failed = call.send(
        ev.OwnerRingFailed("c1:r1", 1, 3, ev.ChannelFailure(ev.ChannelFailureKind.ERROR))
    )
    retry_timer = only(failed, StartTimer)
    assert (retry_timer.timer, retry_timer.seconds) == (TimerName.RING_RETRY, 3)
    assert call.send(ev.TimerFired(TimerName.RING_RETRY, retry_timer.generation)) == (
        RingOwner("c1:r1", 2, card),
    )


def test_answer_to_earlier_attempt_connects() -> None:
    """Fails if the owner answering the first attempt after a retry is ignored, so a
    delivered ring is lost (D2, Review Focus 1)."""
    call, _ = _holding_call()
    call.send(ev.OwnerRingFailed("c1:r1", 1, 3, ev.ChannelFailure(ev.ChannelFailureKind.ERROR)))
    call.fire(TimerName.RING_RETRY)
    hold_line = call.current_id()
    commands = call.send(ev.OwnerAnswered("c1:r1"))
    assert call.phase is Phase.CONNECTING
    assert call.state.phase.resolution is Resolution.CONNECTED
    assert StopSpeaking(hold_line) in commands  # the connecting line plays next


def test_connecting_line_ends_connected() -> None:
    """Fails if an answered call isn't resolved as connected when the connecting line ends."""
    call, _ = _holding_call()
    call.finish_current()
    commands = call.send(ev.OwnerAnswered("c1:r1"))
    assert only(commands, Speak).content == FixedSpeech(LINES.connecting)
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.CONNECTED, EndedBy.AGENT)


def test_answer_for_cancelled_ring_is_ignored() -> None:
    """Fails if an answer for a ring that was cancelled (or for an ended call) reconnects or
    changes anything."""
    call, _ = _holding_call()
    timed_out = call.fire(TimerName.HANDOFF_TIMEOUT)
    assert CancelOwnerRing("c1:r1") in timed_out
    before = call.state
    assert call.send(ev.OwnerAnswered("c1:r1")) == ()
    assert call.state == before

    call.send(ev.CallerHungUp())
    ended = call.state
    assert call.send(ev.OwnerAnswered("c1:r1")) == ()
    assert call.state == ended


def test_second_ring_action_ignored_while_ring_active() -> None:
    """Fails if a second ring is sent while one is active (D6), e.g. from a late screening
    that would decide to forward again."""
    call, _ = _holding_call()
    late = call.screen(0, PERSONAL, STRONG_NUMBER_MATCH)
    assert of_type(late, RingOwner) == []
    assert call.state.phase.ring is not None and call.state.phase.ring.ring_id == "c1:r1"


# --- Screener failures ------------------------------------------------------------------


def test_two_screening_failures_take_message() -> None:
    """Fails if two screener failures in a row don't fall back to taking a message, if a
    success doesn't reset the count, or if an older turn's failure counts."""
    call = _screening_call()
    failed = ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT)
    call.turn()
    call.finish_current()
    call.send(ev.ScreeningFailed(0, failed))
    call.turn()
    call.finish_current()
    call.screen(1, claims(purpose=PurposeCategory.PERSONAL))  # resets the count
    call.turn()
    call.finish_current()
    call.send(ev.ScreeningFailed(1, failed))  # older than the newest turn: doesn't count
    call.send(ev.ScreeningFailed(2, failed))
    assert call.state.phase.directive.goal is not Goal.MESSAGE_SAVED
    call.turn()
    call.finish_current()
    call.send(ev.ScreeningFailed(3, failed))
    assert call.state.phase.directive.goal is Goal.MESSAGE_SAVED


# --- Blocked numbers --------------------------------------------------------------------


def test_blocked_number_is_never_answered() -> None:
    """Fails if a blocked number is answered, spoken to, timed, or sent to post-call
    (spec A6)."""
    call = Call()
    commands = call.send(ev.CallerFileReady(caller_file(is_blocked=True)))
    assert commands == (
        Persist(
            CallEnded(
                Resolution.BLOCKED,
                EndedBy.AGENT,
                AT,
                was_answered=False,
                number_e164="+919990000001",
            )
        ),
    )
    assert call.phase is Phase.ENDED


# --- Ask ledger (M14) -------------------------------------------------------------------


def _ask_entry(call: Call, index: int = 0) -> AskStatus:
    return call.state.phase.asks[index].status


def test_answer_over_question_counts_as_answered() -> None:
    """Fails if a purpose given over a question that was cut off isn't counted as an answer,
    so the caller is asked again for what they already said."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()  # acknowledgement while screening is pending
    call.screen(0, NO_PURPOSE)  # only a screened omission authorises the question
    call.end_current(ev.Interrupted("Okay, got it.", final_sentence_played=False))
    assert _ask_entry(call) is AskStatus.NOT_MADE
    call.turn("It's about the bike service")
    call.finish_current()
    decided = call.screen(1, claims(purpose=PurposeCategory.BUSINESS_SERVICE))
    assert _ask_entry(call) is AskStatus.ANSWERED
    assert all(d.directive.goal is not Goal.LEARN_PURPOSE for d in _decisions(decided))


def test_undelivered_question_can_be_reasked_free() -> None:
    """Fails if a question the caller never heard counts toward the purpose limit."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()  # acknowledgement while screening is pending
    call.screen(0, NO_PURPOSE)  # only a screened omission authorises the question
    call.end_current(ev.Interrupted("May I", final_sentence_played=False))
    call.turn("Yes?")
    call.finish_current()
    decided = call.screen(1, NO_PURPOSE)
    assert _ask_entry(call) is AskStatus.NOT_MADE
    assert _decisions(decided)[0].directive.goal is Goal.LEARN_PURPOSE


def test_purpose_asked_twice_then_message() -> None:
    """Fails if pending acknowledgements consume question limits or if two genuinely
    unanswered, screened purpose questions fail to advance to taking a message."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()
    first = call.screen(0, NO_PURPOSE)
    assert _decisions(first)[0].directive.goal is Goal.LEARN_PURPOSE
    call.finish_current()  # first screened question is heard
    call.turn("Just calling")
    call.finish_current()
    second = call.screen(1, NO_PURPOSE)
    assert _decisions(second)[0].directive.goal is Goal.LEARN_PURPOSE
    call.finish_current()  # second screened question is heard
    call.turn("Nothing much")
    call.finish_current()
    last = call.screen(2, NO_PURPOSE)
    # The message offer is a counted ask of its own (owner, 2026-11-19), still playing.
    assert [(a.goal, a.status) for a in call.state.phase.asks] == [
        (Goal.LEARN_PURPOSE, AskStatus.UNANSWERED),
        (Goal.LEARN_PURPOSE, AskStatus.UNANSWERED),
        (Goal.TAKE_MESSAGE, AskStatus.PENDING),
    ]
    assert _decisions(last)[0].directive.goal is Goal.TAKE_MESSAGE


def test_silence_prompt_keeps_ask_open() -> None:
    """Fails if a silence prompt closes an open question, so the answer that follows isn't
    matched to it."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()  # acknowledgement while screening is pending
    call.screen(0, NO_PURPOSE)  # only a screened omission authorises the question
    call.finish_current()  # the purpose ask, delivered
    prompt = call.fire(TimerName.SILENCE_PROMPT)
    assert only(prompt, Speak).content == FixedSpeech(LINES.for_goal(Goal.HANDLE_SILENCE))
    call.finish_current()
    call.turn("Sorry, it's about the gas bill")
    call.finish_current()
    call.screen(1, claims(purpose=PurposeCategory.BUSINESS_SERVICE))
    assert _ask_entry(call) is AskStatus.ANSWERED


def test_identity_question_cut_off_doesnt_use_limit() -> None:
    """Fails if a full-name question cut off before its question consumes a made ask."""
    from receptionist.core.call.asks import ask_counts

    call = _screening_call()
    vague = claims(name="Rahul", has_concrete_reason=False)
    call.turn("It's Rahul")
    call.finish_current()
    call.screen(0, vague, AMBIGUOUS)
    call.finish_current()  # the first full-name question is heard
    call.turn("Just Rahul")
    call.finish_current()  # acknowledgement while screening
    call.screen(1, vague, AMBIGUOUS)
    call.end_current(ev.Interrupted("Sorry,", final_sentence_played=False))
    identity_asks = [a for a in call.state.phase.asks if a.goal is Goal.DISAMBIGUATE_IDENTITY]
    assert [a.delivered for a in identity_asks] == [True, False]
    assert ask_counts(call.state.phase.asks).identity_made == 1


# --- Silence while holding (N3) ---------------------------------------------------------


def test_holding_disarms_silence() -> None:
    """Fails if a forwarded caller on hold can be ended for silence (N3)."""
    call = Call()
    call.answer(caller_file(RAHUL_SHARMA))
    call.turn("Hi, it's Rahul")
    call.finish_current()  # the reply ends: silence timers start
    silence_end = call.state.timers[TimerName.SILENCE_END]
    commands = call.screen(0, PERSONAL, STRONG_NUMBER_MATCH)
    assert CancelTimer(TimerName.SILENCE_PROMPT) in commands
    assert CancelTimer(TimerName.SILENCE_END) in commands
    assert call.send(ev.TimerFired(TimerName.SILENCE_END, silence_end)) == ()
    assert call.phase is Phase.HOLDING


# --- Screening order (D5) ---------------------------------------------------------------


def test_older_screening_recorded_not_acted() -> None:
    """Fails if an older turn's late screening overwrites the newer identity and risk or
    triggers a decision (D5)."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()
    call.turn("It's Rahul from college")
    call.finish_current()
    newer = claims(name="Rahul", purpose=PurposeCategory.PERSONAL)
    call.screen(1, newer, AMBIGUOUS)
    identity, risk = call.state.phase.identity, call.state.phase.risk

    late = call.screen(0, RISKY_NO_PURPOSE, STRONG_NUMBER_MATCH)
    phase = call.state.phase
    assert phase.claims_history == (newer,)
    assert (phase.identity, phase.risk) == (identity, risk)
    assert _decisions(late) == []
    assert phase.claims == newer


def test_decision_record_carries_identity_risk_and_claims() -> None:
    """Fails if a stored decision loses the identity, risk and purpose it was made on, so
    post-call and the trace reader show a decision without its reasons (owner, 2026-11-15:
    the core carries the snapshot)."""
    call, commands = _holding_call()
    [decision] = _decisions(commands)
    assert decision.identity == STRONG_NUMBER_MATCH
    assert decision.risk == call.state.phase.risk
    assert decision.claims == PERSONAL


def test_decision_snapshot_uses_newest_screening_not_late_older_one() -> None:
    """Fails if a late result from an older turn becomes the claims a later decision is
    recorded with (D5)."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()
    call.turn("It's Rahul from college")
    call.finish_current()
    newer = claims(name="Rahul", purpose=PurposeCategory.PERSONAL, purpose_confidence=0.9)
    decided = call.screen(1, newer, AMBIGUOUS)
    call.screen(0, RISKY_NO_PURPOSE, STRONG_NUMBER_MATCH)
    [decision] = _decisions(decided)
    assert (decision.claims, decision.identity) == (newer, AMBIGUOUS)


def test_each_decision_records_the_screening_it_was_made_on() -> None:
    """Fails if a decision records the first screening of the call rather than the newest,
    so every later row shows the caller's opening line as the reason."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()
    first = call.screen(0, NO_PURPOSE)
    if call.state.floor.current is not None:
        call.finish_current()
    call.turn("It's Rahul from college, about the reunion")
    call.finish_current()
    newer = claims(name="Rahul", purpose=PurposeCategory.PERSONAL, purpose_confidence=0.9)
    second = call.screen(1, newer, AMBIGUOUS)
    assert [d.claims for d in _decisions(first)] == [NO_PURPOSE]
    assert [d.claims for d in _decisions(second)] == [newer]


# --- Ending (M10, D3) -------------------------------------------------------------------


def _declining_call() -> tuple[Call, Speak]:
    call = _screening_call()
    call.turn("I'm calling from Acme about a credit card offer")
    call.finish_current()
    commands = call.screen(0, claims(purpose=PurposeCategory.SALES))
    assert call.phase is Phase.ENDING
    line = only(commands, Speak)
    assert line.content == DirectiveSpeech(directives.decline_politely(), is_final_line=True)
    return call, line


def test_closing_line_retry_ends_after_template() -> None:
    """Fails if a closing line that fails before any word ends the call in silence, or loops,
    instead of speaking the template and then ending with the decided resolution (D3)."""
    call, _ = _declining_call()
    retry = call.end_current(ev.Failed(ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN), ""))
    template = only(retry, Speak)
    assert template.content == FixedSpeech(
        LINES.for_goal(Goal.DECLINE_POLITELY, is_final_line=True)
    )
    assert call.phase is Phase.ENDING
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.DECLINED, EndedBy.AGENT)


def test_interrupted_closing_line_keeps_its_resolution() -> None:
    """Fails if a caller talking over the decline line changes the call's resolution (M10)."""
    call, _ = _declining_call()
    call.send(ev.CallerSpeechStarted())
    ended = _ended(call.end_current(ev.Interrupted("Thanks for")))
    assert (ended.resolution, ended.ended_by) == (Resolution.DECLINED, EndedBy.AGENT)


def test_hangup_during_closing_keeps_resolution() -> None:
    """Fails if a caller hanging up on a declined company's closing line loses the DECLINED
    resolution (M10)."""
    declined = rule(RuleScope.WORD, RuleAction.DECLINE, target="acme finance", rule_id="b1")
    call = _screening_call(replace(caller_file(), word_rules=(declined,)))
    call.turn("Hello, Acme Finance here")
    call.finish_current()
    commands = call.screen(0, claims(org_name="Acme Finance"))
    one_liner = only(commands, Speak)
    assert isinstance(one_liner.content, DirectiveSpeech)
    assert one_liner.content.directive.goal is Goal.DECLINE_POLITELY
    ended = _ended(call.send(ev.CallerHungUp()))
    assert (ended.resolution, ended.ended_by) == (Resolution.DECLINED, EndedBy.AGENT)


def test_silence_end_ends_caller_silent() -> None:
    """Fails if a silent caller is never ended, or is ended with the wrong cause."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()
    goodbye = call.fire(TimerName.SILENCE_END)
    assert only(goodbye, Speak).content == FixedSpeech(LINES.silence_goodbye)
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.CALLER_SILENT)


def test_end_order() -> None:
    """Fails if the ending commands come out of order (a write before the cancels, the
    priority notice push before the call end, post-call before either) or an ending starts a
    timer."""
    call = _screening_call()
    call.turn("Hi, I need help")  # turn 0: its screening is still running at the end
    call.finish_current()
    call.turn("It's Rahul")
    call.finish_current()
    call.screen(
        1,
        PERSONAL,
        IdentityRecord(IdentityStatus.SINGLE_STRONG, Verification.CLAIMED_UNVERIFIED, (), 0),
    )
    assert call.phase is Phase.HOLDING
    hold_line = call.current_id()

    commands = call.send(ev.CallerHungUp())
    assert of_type(commands, StartTimer) == []
    kinds = [type(c).__name__ for c in commands]
    assert commands[0] == StopSpeaking(hold_line)
    first_cancel_ring = kinds.index("CancelOwnerRing")
    assert set(kinds[1:first_cancel_ring]) == {"CancelTimer"}
    assert commands[first_cancel_ring] == CancelOwnerRing("c1:r1")
    assert commands[first_cancel_ring + 1] == CancelScreening(0)
    assert isinstance(commands[-3], Persist) and isinstance(commands[-3].item, CallEnded)
    assert isinstance(commands[-2], NotifyOwner)  # the missed call: rung and hung up
    assert commands[-1] == Persist(EnqueuePostCall())


def test_unstamped_event_raises() -> None:
    """Fails if an event the actor didn't stamp is reduced, so a decision has no time."""
    from receptionist.core.call.state import new_call_state
    from receptionist.core.call.transition import transition
    from receptionist.core.config import TimeoutConfig
    from receptionist.core.ids import CallId
    from tests.core.factories import CONFIG

    with pytest.raises(ValueError, match="CallerHungUp"):
        transition(new_call_state(CallId("c1")), ev.CallerHungUp(), CONFIG, TimeoutConfig())


# --- rt-4 review: queued closing lines, voice gone, decline exit ------------------------


def test_queued_closing_line_ends_only_when_it_plays() -> None:
    """Fails if a closing line queued behind a playing reply loses its id (so the call never
    ends), or ends the call when the reply in front of it finishes."""
    call = _screening_call()
    call.turn("Credit card offer for you")
    call.fire(TimerName.SCREENING_WAIT)  # the fixed acknowledgement is still playing
    commands = call.screen(0, claims(purpose=PurposeCategory.SALES))
    assert of_type(commands, Speak) == []  # queued behind the reply
    closing = call.state.phase.closing
    assert closing is not None and call.state.floor.queued is not None
    assert closing.utterance_id == call.state.floor.queued.intent.utterance_id

    reply_done = call.finish_current()
    assert only(reply_done, Speak).utterance_id == closing.utterance_id
    assert call.phase is Phase.ENDING
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.DECLINED, EndedBy.AGENT)


def test_closing_line_waits_for_caller_then_ends() -> None:
    """Fails if a closing line decided while the caller talks is spoken over them, or isn't
    followed once it plays."""
    call = _screening_call()
    call.turn("Credit card offer")
    call.finish_current()
    call.send(ev.CallerSpeechStarted())
    assert of_type(call.screen(0, claims(purpose=PurposeCategory.SALES)), Speak) == []
    plays = call.send(ev.CallerSpeechEnded())
    closing = call.state.phase.closing
    assert closing is not None and only(plays, Speak).utterance_id == closing.utterance_id
    ended = _ended(call.finish_current())
    assert ended.resolution is Resolution.DECLINED


def test_closing_retry_waiting_for_caller_is_followed() -> None:
    """Fails if a closing line that fails while the caller talks ends the call before its
    waiting template retry plays (M10 through `retried_as` and a pending retry)."""
    call, _ = _declining_call()
    call.send(ev.CallerSpeechStarted())
    failed = call.end_current(ev.Failed(ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN), ""))
    assert of_type(failed, Speak) == []
    assert call.phase is Phase.ENDING
    plays = call.send(ev.CallerSpeechEnded())
    closing = call.state.phase.closing
    assert closing is not None and only(plays, Speak).utterance_id == closing.utterance_id
    ended = _ended(call.finish_current())
    assert (ended.resolution, ended.ended_by) == (Resolution.DECLINED, EndedBy.AGENT)


def test_voice_gone_during_closing_keeps_decision() -> None:
    """Fails if losing the voice on a decided closing line loses the decision or marks the
    call an error (owner, 2026-11-15: the decision stands, ended by the agent)."""
    call, _ = _declining_call()
    call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    ended = _ended(call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), "")))
    assert (ended.resolution, ended.ended_by) == (Resolution.DECLINED, EndedBy.AGENT)


def test_closing_line_with_no_voice_ends_as_decided() -> None:
    """Fails if a closing line asked for after the voice is gone (it can't be spoken) leaves
    the call open instead of ending it as decided."""
    from dataclasses import replace

    call = _screening_call()
    call.turn("Credit card offer")
    call.finish_current()
    silent = replace(
        call.state.floor, tts_failures_in_a_row=call.timeouts.tts_failures_before_voice_gone
    )
    call.state = replace(call.state, floor=silent)
    ended = _ended(call.screen(0, claims(purpose=PurposeCategory.SALES)))
    assert (ended.resolution, ended.ended_by) == (Resolution.DECLINED, EndedBy.AGENT)
    assert call.phase is Phase.ENDED


def test_owner_answer_with_voice_gone_connects() -> None:
    """Fails if the owner answering a call whose voice is gone waits for a connecting line
    that can't play, instead of ending it connected."""
    call, _ = _holding_call()
    call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    call.end_current(ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), ""))
    ended = _ended(call.send(ev.OwnerAnswered("c1:r1")))
    assert (ended.resolution, ended.ended_by) == (Resolution.CONNECTED, EndedBy.AGENT)


def test_hangup_while_connecting_stays_connected() -> None:
    """Fails if a caller hanging up during the connecting line loses the connection."""
    call, _ = _holding_call()
    call.finish_current()
    call.send(ev.OwnerAnswered("c1:r1"))
    ended = _ended(call.send(ev.CallerHungUp()))
    assert (ended.resolution, ended.ended_by) == (Resolution.CONNECTED, EndedBy.AGENT)


def test_replaced_queued_ask_is_dropped_from_ledger() -> None:
    """Fails if a queued screened question replaced by a newer caller turn remains in
    the ask ledger and blocks the question selected by that newer turn's screening."""
    call = _screening_call()
    call.turn("Hello, can I speak to Asha?")
    call.fire(TimerName.SCREENING_WAIT)
    reply = call.current_id()
    call.screen(0, NO_PURPOSE)  # question queues behind the pending acknowledgement
    queued = call.state.floor.queued
    assert queued is not None and queued.intent.goal is Goal.LEARN_PURPOSE
    queued_ask = queued.intent.utterance_id
    assert queued_ask in [a.utterance_id for a in call.state.phase.asks]
    call.send(ev.CallerSpeechStarted())
    call.send(ev.CallerSpeechEnded())
    call.send(ev.CallerTurnFinal(1, "Hello?", "en"))
    assert queued_ask not in [a.utterance_id for a in call.state.phase.asks]
    call.screen(1, claims(purpose=PurposeCategory.PERSONAL), AMBIGUOUS)
    assert call.state.floor.queued is not None
    assert call.state.floor.queued.intent.goal is Goal.TAKE_MESSAGE
    assert queued_ask not in [a.utterance_id for a in call.state.phase.asks]
    assert reply != queued_ask


def test_hold_reminder_speaks_still_trying() -> None:
    """Fails if a caller on hold hears nothing when the hold reminder fires."""
    call, _ = _holding_call()
    call.finish_current()
    reminder = call.fire(TimerName.HOLD_REMINDER)
    assert only(reminder, Speak).content == FixedSpeech(LINES.still_trying)


def test_owner_decline_exits_hold_without_cancel() -> None:
    """Fails if an owner decline sends a ring cancel the owner already acted on, lets the
    hold line play on into the message flow, or doesn't move to the message flow."""
    call, _ = _holding_call()
    hold_line = call.current_id()
    declined = call.send(ev.OwnerDeclined("c1:r1"))
    assert StopSpeaking(hold_line) in declined
    assert of_type(declined, CancelOwnerRing) == []
    assert _decisions(declined)[0].directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE
    assert call.state.phase.hold_end is HoldEnd.OWNER_DECLINED


def test_turn_after_hold_gets_filler() -> None:
    """Fails if a caller who speaks during the hold-exit screening waits in silence (owner,
    2026-11-15: a fixed "one moment"), or if that turn is screened before the decision."""
    call, _ = _holding_call()
    call.finish_current()
    call.turn("Is she coming?")
    call.finish_current()
    call.send(ev.OwnerDeclined("c1:r1"))
    assert call.phase is Phase.AFTER_HOLD
    commands = call.turn("Hello?")
    filler = LINES.filler_for(call.state.phase.latest_turn_index)
    assert only(commands, Speak).content == FixedSpeech(filler)
    assert of_type(commands, RunScreener) == []


def test_answer_after_ring_cancelled_is_ignored() -> None:
    """Fails if an answer for a ring the owner channel reported cancelled still connects."""
    call, _ = _holding_call()
    call.send(ev.OwnerRingCancelled("c1:r1"))
    before = call.state
    assert call.send(ev.OwnerAnswered("c1:r1")) == ()
    assert call.state == before


def test_stale_hold_reply_dropped_on_decline() -> None:
    """Fails if a "still checking" reply queued on hold plays after the owner declined,
    telling the caller something no longer true (rt-4 review)."""
    call, _ = _holding_call()
    hold_line = call.current_id()
    call.send(ev.CallerSpeechStarted())
    call.send(ev.CallerSpeechEnded())
    call.send(ev.CallerTurnFinal(1, "Is she there?", "en"))  # reply queues behind
    assert call.state.floor.queued is not None
    call.send(ev.OwnerDeclined("c1:r1"))
    after = call.send(ev.UtteranceEnded(hold_line, ev.Interrupted("Let me")))
    still_checking = [
        s
        for s in of_type(after, Speak)
        if isinstance(s.content, DirectiveSpeech)
        and s.content.directive.goal is Goal.HOLD_FOR_OWNER
    ]
    assert still_checking == []


def test_waiting_hold_retry_dropped_on_decline() -> None:
    """Fails if a "please hold" template retry, waiting for the caller to stop talking, plays
    after the owner declined instead of the message line (rt-4 fix review)."""
    call, _ = _holding_call()
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Failed(ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN), ""))
    assert call.state.floor.pending_retry is not None
    call.send(ev.OwnerDeclined("c1:r1"))
    commands = call.send(ev.CallerSpeechEnded())
    spoken = of_type(commands, Speak)
    assert len(spoken) == 1
    content = spoken[0].content
    assert isinstance(content, DirectiveSpeech)
    assert content.directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE


def test_risk_computed_in_phase_only() -> None:
    """Fails if risk travels on the screening event, or if the phase doesn't compute it from
    the claims history itself (design §3.5): a replay or a late result would then decide on
    a risk that no longer matches the history."""
    import dataclasses

    from receptionist.core.risk import assess_risk

    assert "risk" not in {f.name for f in dataclasses.fields(ev.ScreeningCompleted)}
    call = _screening_call()
    call.turn("It's Rahul, read me the OTP")
    call.finish_current()
    asks_otp = claims(
        name="Rahul",
        requests=frozenset({RestrictedRequest.OTP_OR_CODE}),
        purpose=PurposeCategory.PERSONAL,
    )
    commands = call.screen(0, asks_otp)
    phase = call.state.phase
    assert phase.risk == assess_risk(phase.claims_history, phase.identity, phase.consistency)
    assert "requests_restricted_info" in phase.risk.red_flags
    (decision,) = _decisions(commands)
    assert decision.risk == phase.risk
    assert decision.directive.goal is Goal.DECLINE_POLITELY


def test_purpose_does_not_falsely_answer_full_name_question() -> None:
    """Fails if a delivery reason is counted as a full name and silently trusts the caller."""
    call = _screening_call()
    call.turn("Hello")
    call.finish_current()
    asked = call.screen(0, claims(has_concrete_reason=False))
    assert _decisions(asked)[0].directive.goal is Goal.LEARN_IDENTITY
    call.finish_current()  # full-name question heard
    call.turn("Aapka Swiggy order tha")
    call.finish_current()
    call.screen(1, claims(purpose=PurposeCategory.DELIVERY))
    who = [a for a in call.state.phase.asks if a.goal is Goal.LEARN_IDENTITY]
    assert [a.status for a in who] == [AskStatus.UNANSWERED]


def test_message_written_before_brief_acknowledgement() -> None:
    """Fails if a saved message isn't written durably by the deciding transition, before any
    line (spec §7.5; tr-7 review I1), or its confirm line isn't the fixed read-back with the
    number in digit words, spoken at once (Decision 1: no LLM speaks the digits)."""
    from receptionist.core.call.commands import MessageSaved, Speak
    from receptionist.core.phone import spoken_number

    call = _screening_call()
    call.turn("I'm calling about the invoice")
    call.finish_current()
    invoice = claims(
        purpose=PurposeCategory.BUSINESS_SERVICE,
        purpose_summary="the invoice",
        identity_refused=True,
    )
    commands = call.screen(0, invoice)
    kinds = [
        type(c.item).__name__ if isinstance(c, Persist) else type(c).__name__ for c in commands
    ]
    assert "MessageSaved" in kinds and "Speak" in kinds
    assert kinds.index("MessageSaved") < kinds.index("Speak")
    (saved,) = [
        c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, MessageSaved)
    ]
    assert saved.saved.brief.what == "the invoice"
    (speak,) = [c for c in commands if isinstance(c, Speak)]
    assert isinstance(speak.content, FixedSpeech)
    assert spoken_number("+919990000001", "en") not in speak.content.text
    assert call.state.phase.message == saved.saved


# --- Sticky caller language (owner ruling D5, vfix3) -------------------------------------


def test_unsignalled_turns_keep_a_hindi_callers_language() -> None:
    """Fails if a Hindi caller's one-word replies ("Haan", "Nahi", "Ji", "Kya?", "Yes"),
    which carry no language signal, switch the call to English, so fixed lines and the
    Responder answer a Hindi caller in English (vfix2 review I1)."""
    call = Call()
    call.answer(caller_file())
    call.turn("नमस्ते, मैं सुनील बोल रहा हूँ", "hi")
    assert call.state.phase.language == "hi"
    for text in ("Haan", "Nahi", "Ji", "Kya?", "Yes"):
        if call.state.floor.current is not None:
            call.finish_current()
        call.turn(text, None)
        assert call.state.phase.language == "hi", text


def test_first_unsignalled_turn_is_english_and_a_signal_switches() -> None:
    """Fails if an unsignalled first turn isn't English (the default), or a Hindi-signalled
    turn after it doesn't switch the call to Hindi (D5)."""
    call = Call()
    call.answer(caller_file())
    call.turn("Hello", None)
    assert call.state.phase.language == "en"
    call.finish_current()
    call.turn("Haan ji, theek hai, parcel aaya hai", "hi")
    assert call.state.phase.language == "hi"


def test_hindi_filler_updates_language_for_the_next_unmarked_turn() -> None:
    """Fails if an ignored Hindi filler leaves the retained caller language English, so the
    following unmarked reply switches away from the language of the preceding turn (D5)."""
    call = Call()
    call.answer(caller_file())
    assert call.turn("जी", "hi") == ()
    assert call.state.phase.language == "hi"
    call.turn("Yes, please ask her to call me.", None)
    assert call.state.phase.language == "hi"


def test_grounded_dropoff_uses_fixed_approved_reply_after_one_screen() -> None:
    """A classified drop-off can play approved instructions without calling the Responder."""
    call = _screening_call()
    dropoff = claims(name="Ravi", purpose=PurposeCategory.DELIVERY)
    dropoff = replace(dropoff, intent=replace(dropoff.intent, delivery_dropoff_requested=True))
    assert (
        len(of_type(call.turn("I'm Ravi from Swiggy. Where do I leave the order?"), RunScreener))
        == 1
    )
    speak = only(call.screen(0, dropoff), Speak)
    assert speak.content == FixedSpeech(LINES.for_goal(Goal.GIVE_DELIVERY_INSTRUCTIONS))
