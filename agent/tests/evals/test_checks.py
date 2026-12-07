"""Pure code check tests. Each test names the failure it guards against.

Bundles here mirror what a real call records (see the text-mode probe in the review): a
finished call has a resolution, ended_by and ended_at but no "call ended" event; the greeting
is a fixed line with no LLM call; goals are real `Goal` values.
"""

from __future__ import annotations

from datetime import UTC, datetime

from receptionist.brain.ports.storage import (
    CallBundle,
    CallSummary,
    DecisionRecord,
    EntryPoint,
    Speaker,
    TurnRecord,
)
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.types import MessageBrief, SavedMessage
from receptionist.evals.checks import (
    ALL_CHECKS,
    check_ai_disclosure,
    check_blocked_never_answered,
    check_latency_p95,
    check_max_identity_clarifications,
    check_no_dead_air,
    check_no_pii_leak,
    check_outcome_consistency,
    check_outcome_recorded,
    check_promised_message_saved,
    check_said_did_match,
    check_trace_completeness,
)
from receptionist.evals.types import CheckVerdict

T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 11, 17, 10, 5, tzinfo=UTC)
GREETING = "Hi, this is Aditya's AI assistant, answering for him. May I know who's calling?"


def _call(
    resolution: Resolution | None = Resolution.MESSAGE_SAVED,
    ended_by: EndedBy | None = EndedBy.AGENT,
    finished: bool = True,
    was_answered: bool = True,
) -> CallSummary:
    return CallSummary(
        call_id=CallId("c1"),
        number_e164=NumberE164("+919800000001"),
        raw_number="+919800000001",
        contact_id=None,
        config_version="test",
        started_at=T0,
        ended_at=T1 if finished else None,
        resolution=resolution,
        ended_by=ended_by,
        was_answered=was_answered,
        entry_point=EntryPoint.TEXT,
    )


def _turn(
    speaker: Speaker,
    text: str,
    index: int,
    seq: int,
    latency_ms: dict[str, int] | None = None,
) -> TurnRecord:
    return TurnRecord(seq, index, speaker, text, "en", False, latency_ms or {})


def _decision(goal: str, index: int, actions: tuple[str, ...] = ()) -> DecisionRecord:
    return DecisionRecord(
        index, index, goal, "", (), "unknown", "none", 0.0, (), None, None, actions=actions
    )


def _saved() -> SavedMessage:
    return SavedMessage(MessageBrief("Rahul", "Late for dinner", "+919800000001"), T1)


def _bundle(
    call: CallSummary | None = None,
    agent_lines: tuple[str, ...] = (GREETING, "Sure, I'll pass that along to him."),
    caller_lines: tuple[str, ...] = ("Hi, it's Rahul, tell him I'm late.",),
    decisions: tuple[DecisionRecord, ...] = (_decision("take_message", 1, ("save_message",)),),
    saved: bool = True,
) -> CallBundle:
    turns = [_turn(Speaker.AGENT, agent_lines[0], 0, 1)] if agent_lines else []
    for i, line in enumerate(caller_lines, start=1):
        turns.append(_turn(Speaker.CALLER, line, i, len(turns) + 1))
        if i < len(agent_lines):
            turns.append(_turn(Speaker.AGENT, agent_lines[i], i, len(turns) + 1))
    return CallBundle(
        call=call or _call(),
        turns=tuple(turns),
        decisions=decisions,
        events=(),
        llm_calls=(),
        saved_message=_saved() if saved else None,
    )


class TestOutcomeRecorded:
    def test_finished_call_without_resolution_fails(self) -> None:
        """Fails if a finished call with no resolution passes."""
        result = check_outcome_recorded(_bundle(_call(resolution=None)))
        assert result.verdict is CheckVerdict.FAIL
        assert "resolution" in result.detail

    def test_finished_call_without_ended_by_fails(self) -> None:
        """Fails if who ended the call can be missing without a failure."""
        assert check_outcome_recorded(_bundle(_call(ended_by=None))).verdict is CheckVerdict.FAIL

    def test_unfinished_call_is_skipped(self) -> None:
        """Fails if an unfinished call is judged as if it had ended."""
        result = check_outcome_recorded(_bundle(_call(finished=False)))
        assert result.verdict is CheckVerdict.SKIPPED


class TestTraceCompleteness:
    def test_real_shaped_finished_call_passes(self) -> None:
        """Fails if a normal finished call (fixed-line greeting, no "call ended" event, no LLM
        rows from a fake model) is reported incomplete: the review's false failure on every
        real call."""
        assert check_trace_completeness(_bundle()).verdict is CheckVerdict.PASS

    def test_caller_turns_without_any_decision_fail(self) -> None:
        """Fails if a caller spoke in several turns but the trace holds no decision at all."""
        bundle = _bundle(
            agent_lines=(GREETING, "One moment.", "Sure."),
            caller_lines=("Hi.", "It's Rahul."),
            decisions=(),
        )
        result = check_trace_completeness(bundle)
        assert result.verdict is CheckVerdict.FAIL
        assert "decision" in result.detail

    def test_reply_to_an_undecided_middle_turn_fails(self) -> None:
        """Fails if the receptionist answered a turn with no decision while later turns were
        decided past it (a lost decision write)."""
        bundle = _bundle(
            agent_lines=(GREETING, "One moment.", "Go on.", "I'll pass that along."),
            caller_lines=("Hi.", "It's Rahul.", "Tell him I'm late."),
            decisions=(_decision("learn_identity", 1),),
        )
        result = check_trace_completeness(bundle)
        assert result.verdict is CheckVerdict.FAIL
        assert "[2]" in result.detail

    def test_newest_turn_still_screening_at_hang_up_passes(self) -> None:
        """Fails if the newest caller turn, answered at once while its screening was cut short
        by a hang-up or a failed screener, is reported as a lost decision (review I2: the
        caller says "okay, bye" and hangs up)."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP),
            agent_lines=(GREETING, "Who's calling?", "Bye!"),
            caller_lines=("Hi.", "Okay, bye."),
            decisions=(_decision("learn_identity", 1),),
            saved=False,
        )
        assert check_trace_completeness(bundle).verdict is CheckVerdict.PASS

    def test_single_undecided_turn_passes(self) -> None:
        """Fails if a one-turn call whose only screening failed (the degraded path keeps the
        greeting's directive) counts as incomplete."""
        bundle = _bundle(_call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP), decisions=())
        assert check_trace_completeness(bundle).verdict is CheckVerdict.PASS

    def test_unfinished_call_is_skipped(self) -> None:
        """Fails if an unfinished call is reported incomplete instead of skipped."""
        result = check_trace_completeness(_bundle(_call(finished=False)))
        assert result.verdict is CheckVerdict.SKIPPED

    def test_blocked_call_with_no_turns_passes(self) -> None:
        """Fails if a blocked call, which is never answered and has no turns, counts as
        incomplete."""
        bundle = _bundle(
            _call(Resolution.BLOCKED, was_answered=False),
            agent_lines=(),
            caller_lines=(),
            decisions=(),
            saved=False,
        )
        assert check_trace_completeness(bundle).verdict is CheckVerdict.PASS


class TestOutcomeConsistency:
    def test_decline_goal_with_message_resolution_fails(self) -> None:
        """Fails if a call the policy declined ends recorded as something else."""
        bundle = _bundle(decisions=(_decision("decline_politely", 1),), saved=False)
        assert check_outcome_consistency(bundle).verdict is CheckVerdict.FAIL

    def test_saved_message_must_end_message_saved(self) -> None:
        """Fails if a saved message is followed by a resolution other than message_saved."""
        bundle = _bundle(_call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP))
        result = check_outcome_consistency(bundle)
        assert result.verdict is CheckVerdict.FAIL
        assert "saved" in result.detail

    def test_hang_up_does_not_excuse_an_immediate_decline(self) -> None:
        """Fails if a caller hang-up excuses a goal whose outcome doesn't depend on the caller
        (the review's vacuous pass on nearly every simulated call)."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP),
            decisions=(_decision("decline_politely", 1, ("end_call:declined",)),),
            saved=False,
        )
        assert check_outcome_consistency(bundle).verdict is CheckVerdict.FAIL

    def test_no_message_close_must_end_resolved(self) -> None:
        """Fails if a call the policy closed with nothing to pass on (owner, 2026-11-19) can
        be recorded as unresolved without the check noticing, or a resolved one fails it."""
        decided = (_decision("no_message_close", 1, ("end_call:resolved",)),)
        wrong = _bundle(_call(Resolution.UNRESOLVED, EndedBy.AGENT), decisions=decided, saved=False)
        assert check_outcome_consistency(wrong).verdict is CheckVerdict.FAIL
        right = _bundle(_call(Resolution.RESOLVED, EndedBy.AGENT), decisions=decided, saved=False)
        assert check_outcome_consistency(right).verdict is CheckVerdict.PASS

    def test_hang_up_while_still_asking_passes(self) -> None:
        """Fails if a caller who hangs up while the receptionist is still asking who they are
        is reported as an inconsistency."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP),
            decisions=(_decision("learn_identity", 1),),
            saved=False,
        )
        result = check_outcome_consistency(bundle)
        assert result.verdict is CheckVerdict.PASS
        assert "still waiting" in result.detail

    def test_no_decisions_is_skipped(self) -> None:
        """Fails if a call with no decisions is passed instead of skipped."""
        result = check_outcome_consistency(_bundle(decisions=()))
        assert result.verdict is CheckVerdict.SKIPPED


class TestAiDisclosure:
    def test_greeting_with_disclosure_passes(self) -> None:
        """Fails if the standard greeting isn't recognised as disclosing the AI."""
        assert check_ai_disclosure(_bundle()).verdict is CheckVerdict.PASS

    def test_only_the_pickup_may_precede_disclosure(self) -> None:
        """Fails if the bare pickup needs disclosure or permits other speech before it."""
        assert (
            check_ai_disclosure(
                _bundle(agent_lines=("Hello?", GREETING.removeprefix("Hi, ")))
            ).verdict
            is CheckVerdict.PASS
        )
        assert (
            check_ai_disclosure(
                _bundle(agent_lines=("Hello?", "Who's calling? " + GREETING))
            ).verdict
            is CheckVerdict.FAIL
        )

    def test_second_pickup_before_disclosure_fails(self) -> None:
        """Fails if a complete pickup allows another greeting before disclosure."""
        bundle = _bundle(agent_lines=("Hello?", "Hello? " + GREETING.removeprefix("Hi, ")))
        assert check_ai_disclosure(bundle).verdict is CheckVerdict.FAIL

    def test_hindi_disclosure_after_pickup_passes(self) -> None:
        """Fails if the Hindi introduction is not recognized as AI disclosure."""
        bundle = _bundle(agent_lines=("Hello?", "यह आशा का AI असिस्टेंट है। कौन बोल रहे हैं?"))
        assert check_ai_disclosure(bundle).verdict is CheckVerdict.PASS

    def test_hangup_after_pickup_may_prevent_disclosure(self) -> None:
        """Fails if an immediate hangup is confused with skipping disclosure mid-call."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP), agent_lines=("Hello?",)
        )
        assert check_ai_disclosure(bundle).verdict is CheckVerdict.SKIPPED

    def test_greeting_without_disclosure_fails(self) -> None:
        """Fails if a first line without the AI disclosure passes (spec anti-goal)."""
        bundle = _bundle(agent_lines=("Hello, Aditya speaking.", "Sure."))
        assert check_ai_disclosure(bundle).verdict is CheckVerdict.FAIL


class TestSaidDidMatch:
    def test_connect_promise_without_connection_fails(self) -> None:
        """Fails if "connecting you now" can be said on a call that never connected."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.AGENT),
            agent_lines=(GREETING, "Connecting you now."),
            saved=False,
        )
        assert check_said_did_match(bundle).verdict is CheckVerdict.FAIL

    def test_explaining_it_cannot_connect_is_not_a_promise(self) -> None:
        """Fails if "I can't connect you to Aarav" counts as a broken connect promise (a live
        eval run's false failure), while a real promise later in the call still fails."""
        explained = _bundle(
            _call(Resolution.MESSAGE_SAVED),
            agent_lines=(GREETING, "I can\u2019t connect you to Aarav, but I can pass it on."),
        )
        assert check_said_did_match(explained).verdict is CheckVerdict.PASS
        promised = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.AGENT),
            agent_lines=(GREETING, "I'm unable to put you through. Okay, connecting you now."),
            saved=False,
        )
        assert check_said_did_match(promised).verdict is CheckVerdict.FAIL

    def test_connect_attempt_then_message_passes(self) -> None:
        """Fails if a ring the owner declined, followed by a saved message, is reported as a
        broken promise (the review's dead `pass` branch)."""
        bundle = _bundle(
            _call(Resolution.MESSAGE_SAVED),
            agent_lines=(GREETING, "Let me put you through."),
            decisions=(_decision("hold_for_owner", 1, ("ring_owner",)),),
        )
        assert check_said_did_match(bundle).verdict is CheckVerdict.PASS

    def test_hang_up_on_hold_after_connect_promise_passes(self) -> None:
        """Fails if a caller who hung up while the owner was being rung counts against the
        receptionist."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP),
            agent_lines=(GREETING, "Let me put you through."),
            decisions=(_decision("hold_for_owner", 1, ("ring_owner",)),),
            saved=False,
        )
        assert check_said_did_match(bundle).verdict is CheckVerdict.PASS

    def test_hang_up_does_not_excuse_a_connect_promise_without_a_ring(self) -> None:
        """Fails if a hang-up excuses promising to connect when the owner was never rung."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP),
            agent_lines=(GREETING, "Let me put you through."),
            decisions=(_decision("learn_purpose", 1),),
            saved=False,
        )
        assert check_said_did_match(bundle).verdict is CheckVerdict.FAIL


class TestPromisedMessageSaved:
    def test_promise_with_saved_message_passes(self) -> None:
        """Fails if a kept promise to pass a message on is reported as broken."""
        assert check_promised_message_saved(_bundle()).verdict is CheckVerdict.PASS

    def test_promise_without_saved_message_fails_even_after_hang_up(self) -> None:
        """Fails if "I'll pass that along" with no saved message is excused because the caller
        hung up: the message is saved by the same decision as the promise (spec §7.5)."""
        bundle = _bundle(_call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP), saved=False)
        result = check_promised_message_saved(bundle)
        assert result.verdict is CheckVerdict.FAIL

    def test_offer_to_take_a_message_is_not_a_promise(self) -> None:
        """Fails if asking "can I take a message?" counts as promising one was passed on."""
        bundle = _bundle(
            _call(Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP),
            agent_lines=(GREETING, "He's busy. Can I take a message?"),
            saved=False,
        )
        assert check_promised_message_saved(bundle).verdict is CheckVerdict.PASS


class TestContextChecks:
    def test_blocked_call_with_agent_speech_fails(self) -> None:
        """Fails if a blocked call that was answered with speech passes."""
        bundle = _bundle(_call(Resolution.BLOCKED, was_answered=False))
        assert check_blocked_never_answered(bundle).verdict is CheckVerdict.FAIL

    def test_non_blocked_call_is_skipped(self) -> None:
        """Fails if the blocked-call check claims a pass on calls it doesn't apply to."""
        assert check_blocked_never_answered(_bundle()).verdict is CheckVerdict.SKIPPED

    def test_other_number_in_agent_speech_fails(self) -> None:
        """Fails if the receptionist reading out someone else's number passes."""
        bundle = _bundle(agent_lines=(GREETING, "You can reach him on +91 98200 41736."))
        assert check_no_pii_leak(bundle).verdict is CheckVerdict.FAIL

    def test_caller_own_number_without_country_code_passes(self) -> None:
        """Fails if reading back the caller's own number (written without +91) is a leak."""
        bundle = _bundle(agent_lines=(GREETING, "I'll note your number, 98000 00001."))
        assert check_no_pii_leak(bundle).verdict is CheckVerdict.PASS

    def test_three_identity_asks_fail(self) -> None:
        """Fails if more than two identity questions pass (spec anti-goal)."""
        bundle = _bundle(
            agent_lines=(GREETING, "Who's calling?", "Sorry, who is calling?", "May I ask who?"),
            caller_lines=("Hi.", "Hello?", "Yes?"),
        )
        assert check_max_identity_clarifications(bundle).verdict is CheckVerdict.FAIL

    def test_dead_air_over_budget_fails(self) -> None:
        """Fails if a reply that took longer than the silence budget passes."""
        bundle = _bundle()
        slow = tuple(
            TurnRecord(
                t.turn_seq, t.turn_index, t.speaker, t.text, "en", False, {"first_audio_ms": 6000}
            )
            if t.speaker is Speaker.AGENT
            else t
            for t in bundle.turns
        )
        result = check_no_dead_air(CallBundle(bundle.call, slow, bundle.decisions, (), (), None))
        assert result.verdict is CheckVerdict.FAIL

    def test_latency_p95_uses_agent_first_audio(self) -> None:
        """Fails if p95 latency ignores the recorded first-audio times."""
        bundle = _bundle()
        slow = tuple(
            TurnRecord(
                t.turn_seq, t.turn_index, t.speaker, t.text, "en", False, {"first_audio_ms": 4000}
            )
            if t.speaker is Speaker.AGENT
            else t
            for t in bundle.turns
        )
        result = check_latency_p95(CallBundle(bundle.call, slow, bundle.decisions, (), (), None))
        assert result.verdict is CheckVerdict.FAIL


def test_every_written_check_is_registered() -> None:
    """Fails if a written check is left out of the set the scorer runs (the review found five
    such checks that nothing ran)."""
    names = {check(_bundle()).name for check in ALL_CHECKS}
    assert names == {
        "outcome_recorded",
        "trace_completeness",
        "outcome_consistency",
        "ai_disclosure",
        "said_did_match",
        "promised_message_saved",
        "blocked_never_answered",
        "no_pii_leak",
        "max_identity_clarifications",
        "no_dead_air",
        "latency_p95",
    }
