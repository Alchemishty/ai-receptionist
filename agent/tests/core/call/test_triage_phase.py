"""Triage in the call phase (triage plan Task 8): wrap-up, callbacks, hold endings, and the
call's end outcomes (notices, grant write, decline hold)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from receptionist.core import directives
from receptionist.core.call import events as ev
from receptionist.core.call.commands import (
    CallEnded,
    DecisionRecorded,
    DirectiveSpeech,
    FixedSpeech,
    MessageSaved,
    NotifyOwner,
    Persist,
    RingOwner,
    RunScreener,
    Speak,
    StartTimer,
)
from receptionist.core.call.events import TimerName
from receptionist.core.call.floor import fixed_line_deadline_seconds
from receptionist.core.call.phase import note_spoken
from receptionist.core.call.state import Phase, SpeechRequest, UtteranceKind
from receptionist.core.config import TimeoutConfig
from receptionist.core.directive import Goal
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import (
    EndedBy,
    IdentityRecord,
    IdentityStatus,
    NumberMemory,
    OwnerMode,
    PurposeCategory,
    Resolution,
    RestrictedRequest,
    RuleAction,
    RuleScope,
    Verification,
)
from receptionist.core.phone import spoken_number
from receptionist.core.triage.grant import ClearGrant, KeepGrant, SetGrant
from receptionist.core.triage.types import (
    ForwardGrant,
    HoldEnd,
    Importance,
    Need,
    NoticeKind,
    Relationship,
    Urgency,
)
from tests.core.call.driver import AT, STRONG_NUMBER_MATCH, Call, of_type, only
from tests.core.factories import OWNER, RAHUL_SHARMA, caller_file, claims, rule

INVOICE = claims(
    purpose=PurposeCategory.BUSINESS_SERVICE, purpose_summary="the invoice", identity_refused=True
)
PERSONAL = claims(purpose=PurposeCategory.PERSONAL, purpose_summary="dinner tonight")
EMERGENCY = claims(purpose=PurposeCategory.EMERGENCY, mentions_emergency=True)
DELIVERY = claims(purpose=PurposeCategory.DELIVERY, purpose_summary="a parcel")
RISKY_EMERGENCY = claims(
    purpose=PurposeCategory.EMERGENCY,
    mentions_emergency=True,
    requests=frozenset({RestrictedRequest.MONEY, RestrictedRequest.OTP_OR_CODE}),
)
RISKY = claims(
    purpose=PurposeCategory.PERSONAL, requests=frozenset({RestrictedRequest.OTP_OR_CODE})
)
RUNG = Importance(
    0.8, Relationship.SAVED_CONTACT, Need.ROUTINE, ("saved_contact", "grant_mode:normal")
)


def _ended(commands: tuple[object, ...]) -> CallEnded:
    (ended,) = [
        c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, CallEnded)
    ]
    return ended


def _decisions(commands: tuple[object, ...]) -> list[DecisionRecorded]:
    return [
        c.item for c in commands if isinstance(c, Persist) and isinstance(c.item, DecisionRecorded)
    ]


def _message_call() -> tuple[Call, Speak]:
    """An unknown caller whose message is saved and briefly acknowledged."""
    call = Call()
    call.answer(caller_file())
    call.turn("I'm calling about the invoice")
    call.finish_current()
    commands = call.screen(0, INVOICE)
    confirm = only(commands, Speak)
    assert isinstance(confirm.content, FixedSpeech)
    assert spoken_number("+919990000001", "en") not in confirm.content.text
    return call, confirm


def _holding(caller: object = None, claim: object = PERSONAL) -> tuple[Call, tuple[object, ...]]:
    call = Call()
    call.answer(caller_file(RAHUL_SHARMA) if caller is None else caller)  # type: ignore[arg-type]  # a CallerFile
    call.turn("Hi, it's about dinner tonight")
    call.finish_current()
    commands = call.screen(0, claim, STRONG_NUMBER_MATCH)  # type: ignore[arg-type]  # a claim
    assert call.phase is Phase.HOLDING
    return call, commands


# --- Messages and delivery --------------------------------------------------------------


def test_water_leak_emergency_rings_with_unresolved_identity() -> None:
    """Regression: Vikram's partial name match must not leave an emergency screening
    without a ring; routing takes effect even while the initial reply is playing."""
    call = Call()
    call.answer(caller_file())
    call.turn("This is Vikram from your building. Water is leaking into my flat.")
    identity = IdentityRecord(IdentityStatus.UNRESOLVED, Verification.CLAIMED_UNVERIFIED, (), 0)
    commands = call.screen(
        0,
        claims(
            name="Vikram",
            purpose=PurposeCategory.EMERGENCY,
            urgency=Urgency.EMERGENCY,
            needs_owner=True,
            mentions_emergency=True,
            purpose_summary="Water leaking from the owner's flat into the neighbour's flat",
        ),
        identity,
    )
    assert call.phase is Phase.HOLDING
    only(commands, RingOwner)
    decision = only(tuple(c.item for c in commands if isinstance(c, Persist)), DecisionRecorded)
    assert decision.directive.goal is Goal.HOLD_FOR_OWNER


def test_message_written_at_decision() -> None:
    """Fails if `SaveMessageAction` isn't written durably in the deciding transition, before
    any line (owner, spec §7.5)."""
    call = Call()
    call.answer(caller_file())
    call.turn("I'm calling about the invoice")
    call.finish_current()
    commands = call.screen(0, INVOICE)
    names = [
        type(c.item).__name__ if isinstance(c, Persist) else type(c).__name__ for c in commands
    ]
    assert names.index("MessageSaved") < names.index("Speak")


def test_hangup_during_confirm_keeps_message() -> None:
    """Review Focus 1. Fails if a caller hanging up while the confirm line plays loses the
    message: expect MESSAGE_SAVED by CALLER_HUNG_UP, the brief already written, and one
    message notice."""
    call, confirm = _message_call()
    del confirm
    commands = call.send(ev.CallerHungUp())
    ended = _ended(commands)
    assert (ended.resolution, ended.ended_by) == (Resolution.MESSAGE_SAVED, EndedBy.CALLER_HUNG_UP)
    assert [(n.kind,) for n in ended.notices.notices] == [(NoticeKind.MESSAGE,)]
    assert ended.notices.notices[0].brief is not None
    assert len(of_type(commands, NotifyOwner)) == 1  # all call notices use the same delivery path


def test_ack_over_unheard_confirm_does_not_close() -> None:
    """Fails if a filler that interrupts the confirm line before its last sentence closes the
    call (the acknowledgement must follow a line that was made)."""
    call, _ = _message_call()
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Interrupted("I'll pass this on", final_sentence_played=False))
    commands = call.turn("ok")
    assert all(d.directive.goal is not Goal.END_CALL for d in _decisions(commands))
    assert call.phase is Phase.SCREENING


def test_delivery_ends_on_ack_not_after_instructions() -> None:
    """Fails if a delivery call ends straight after the instructions (spec §7.5: it ends when
    the rider acknowledges), or the rider's "ok" doesn't end it as DELIVERY_RESOLVED."""
    call = Call()
    call.answer(caller_file())
    call.turn("Parcel for Asha")
    call.finish_current()
    instructions = call.screen(0, DELIVERY)
    assert of_type(instructions, Speak)
    call.finish_current()
    assert call.phase is Phase.SCREENING
    assert call.state.phase.resolution is None
    call.turn("ok")
    ended = _ended(call.finish_current())
    assert ended.resolution is Resolution.DELIVERY_RESOLVED


def test_ack_during_running_screening_closes_once() -> None:
    """Review Focus 4. Fails if a rider's "ok" after the instructions, while an earlier turn's
    screening is still running, gives two closing lines, or the late screening reopens the
    call."""
    call = Call()
    call.answer(caller_file())
    call.turn("Parcel for Asha")
    call.finish_current()
    call.screen(0, DELIVERY)
    call.turn("Gate number?")  # turn 1, screening running
    call.finish_current()  # the instructions line, made
    call.finish_current()
    closing = call.turn("ok")
    assert len(of_type(closing, Speak)) == 1
    late = call.screen(1, DELIVERY)
    assert of_type(late, Speak) == []
    ended = _ended(call.finish_current())
    assert ended.resolution is Resolution.DELIVERY_RESOLVED


def test_late_emergency_in_wrap_up_rings() -> None:
    """Fails if a turn screened as an emergency after a saved message doesn't ring the owner
    (owner: screening keeps running in wrap-up, and importance only rises)."""
    call, _ = _message_call()
    call.end_current(ev.Interrupted("message recorded", final_sentence_played=False))
    call.turn("Actually, my father just collapsed")
    call.finish_current()
    commands = call.screen(1, EMERGENCY)
    assert of_type(commands, RingOwner)
    assert call.phase is Phase.HOLDING


# --- Wrap-up acknowledgement from the screener (owner ruling D3(B), vfix2) ---------------

ACK_INVOICE = claims(
    purpose=PurposeCategory.BUSINESS_SERVICE,
    purpose_summary="the invoice",
    identity_refused=True,
    is_closing_acknowledgement=True,
)
ACK_DELIVERY = claims(
    purpose=PurposeCategory.DELIVERY, purpose_summary="a parcel", is_closing_acknowledgement=True
)


def _instructions_heard() -> Call:
    """A rider who has heard the delivery instructions in full (wrap-up, DELIVERY_RESOLVED)."""
    call = Call()
    call.answer(caller_file())
    call.turn("Parcel for Asha")
    call.finish_current()
    call.screen(0, DELIVERY)
    call.finish_current()
    assert call.state.phase.wrap_up_line_made
    return call


def _finish_until_ended(call: Call) -> CallEnded:
    for _ in range(3):
        commands = call.finish_current()
        if call.phase is Phase.ENDED:
            return _ended(commands)
    raise AssertionError(f"the call never ended: {call.phase}")


def test_screened_restatement_closes_delivery() -> None:
    """Fails if a rider restating the instructions ("Theek hai, Gate 2 pe de deta hoon. Thank
    you.") doesn't end the delivery call as DELIVERY_RESOLVED once the screener marks it a
    closing acknowledgement (Task 9 live: `delivery_hinglish`)."""
    call = _instructions_heard()
    reply = call.turn("Theek hai, Gate 2 pe de deta hoon. Thank you.")
    assert of_type(reply, RunScreener)
    commands = call.screen(1, ACK_DELIVERY)
    (decision,) = _decisions(commands)
    assert decision.directive.goal is Goal.END_CALL
    ended = _finish_until_ended(call)
    assert (ended.resolution, ended.ended_by) == (Resolution.DELIVERY_RESOLVED, EndedBy.AGENT)


def test_heard_wrap_up_line_is_not_repeated_as_the_reply() -> None:
    """Fails if a non-filler turn after the confirm or instructions line was heard gets that
    line again as its reply. Under screening-first no reply is produced at turn time; the
    turn only starts screening. The guarantee is that the post-screening decision doesn't
    repeat the wrap-up line."""
    call = _instructions_heard()
    reply = call.turn("हाँ, सही है। धन्यवाद।")
    assert of_type(reply, RunScreener), "the turn must be screened"
    assert of_type(reply, Speak) == [], "no immediate reply before screening"


def test_new_content_at_wrap_up_does_not_close() -> None:
    """Fails if a turn with new content after the confirm line (the screener does not mark it
    a closing acknowledgement) ends the call."""
    call = _instructions_heard()
    call.turn("Yes, and tell her the invoice is overdue")
    commands = call.screen(1, INVOICE)
    assert all(d.directive.goal is not Goal.END_CALL for d in _decisions(commands))
    assert call.phase is Phase.SCREENING


def test_screener_failure_at_wrap_up_falls_back_to_filler_rule() -> None:
    """Fails if a failed or timed-out screening of a wrap-up turn ends the call (a missing
    field never closes), or stops a later filler from closing it as before."""
    call = _instructions_heard()
    call.turn("Yes, that's right. Thanks, bye.")
    failed = call.send(ev.ScreeningFailed(1, ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT)))
    assert _decisions(failed) == []
    assert call.phase is Phase.SCREENING
    call.finish_current()  # the acknowledgement line
    closing = call.turn("ok")
    assert of_type(closing, RunScreener) == []
    assert call.phase is Phase.ENDING
    ended = _finish_until_ended(call)
    assert (ended.resolution, ended.ended_by) == (Resolution.DELIVERY_RESOLVED, EndedBy.AGENT)


def test_screened_acknowledgement_over_unheard_confirm_does_not_close() -> None:
    """Fails if a closing acknowledgement that interrupted the confirm line before its last
    sentence closes the call (it must follow a line that was made, as for fillers)."""
    call, _ = _message_call()
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Interrupted("I'll pass this on", final_sentence_played=False))
    call.turn("Yes, that's right. Thanks, bye.")
    commands = call.screen(1, ACK_INVOICE)
    assert all(d.directive.goal is not Goal.END_CALL for d in _decisions(commands))
    assert call.phase is Phase.SCREENING


def test_screened_acknowledgement_outside_wrap_up_does_not_close() -> None:
    """Fails if a turn the screener marks a closing acknowledgement ends a call that has no
    decided wrap-up (closing outside wrap-up is not in the owner's ruling)."""
    call = Call()
    call.answer(caller_file())
    call.turn("Okay, thanks, bye")
    call.finish_current()
    commands = call.screen(0, ACK_INVOICE)
    assert all(d.directive.goal is not Goal.END_CALL for d in _decisions(commands))


def test_acknowledgement_screened_after_a_newer_turn_does_not_close() -> None:
    """Fails if an acknowledgement's screening that lands after the caller has said something
    newer closes the call over that newer turn."""
    call = _instructions_heard()
    call.turn("Yes, that's right. Thanks.")
    call.finish_current()  # the acknowledgement line
    call.turn("Actually, one more thing")
    late = call.screen(1, ACK_DELIVERY)
    assert all(d.directive.goal is not Goal.END_CALL for d in _decisions(late))
    assert call.phase is Phase.SCREENING


def test_new_wrap_up_line_clears_the_stale_reply_turn() -> None:
    """Fails if a wrap-up reply turn recorded against an earlier wrap-up line survives a new
    wrap-up line (vfix2 review M4): once that new line is heard, the old turn's late
    screening would close the call on an answer to a line the caller heard before."""
    call = _instructions_heard()
    call.turn("Yes, that's right. Thanks.")  # turn 1, said after the confirm line was heard
    assert call.state.phase.wrap_up_reply_turn == 1
    confirm = SpeechRequest(
        DirectiveSpeech(directives.give_delivery_instructions(), is_final_line=False),
        UtteranceKind.DIRECTIVE,
        Goal.GIVE_DELIVERY_INSTRUCTIONS,
        "cause",
    )
    call.state = note_spoken(call.state, confirm, "c1:u-new", None)
    assert call.state.phase.wrap_up_reply_turn is None
    # The new line is heard before turn 1's screening lands: it must not close the call.
    call.state = replace(call.state, phase=replace(call.state.phase, wrap_up_line_made=True))
    late = call.screen(1, ACK_DELIVERY)
    assert all(d.directive.goal is not Goal.END_CALL for d in _decisions(late))


def test_message_ack_uses_the_fixed_line_deadline() -> None:
    """Fails if the message read-back the phase asks for goes out with the 10 s minimum
    rather than the fixed-line deadline appropriate to its short acknowledgement."""
    call = Call()
    call.answer(caller_file())
    call.turn("I'm calling about the invoice")
    call.finish_current()
    commands = call.screen(
        0, replace(INVOICE, intent=replace(INVOICE.intent, callback_digits="9876543210"))
    )
    confirm = only(commands, Speak)
    assert isinstance(confirm.content, FixedSpeech)
    (deadline,) = [
        c for c in commands if isinstance(c, StartTimer) and c.timer is TimerName.UTTERANCE_DEADLINE
    ]
    expected = fixed_line_deadline_seconds(confirm.content.text, confirm.prefix, TimeoutConfig())
    assert deadline.seconds == expected >= TimeoutConfig().fixed_line_min_deadline_seconds


# --- Callbacks --------------------------------------------------------------------------


def _with_grant(score: float, owner: object = OWNER) -> object:
    granted = replace(RUNG, score=score)
    memory = NumberMemory(
        NumberE164("+919990000001"),
        1,
        (),
        None,
        None,
        forward_grant=ForwardGrant(AT + timedelta(minutes=10), granted, CallId("c0")),
    )
    return replace(caller_file(owner=owner), memory=memory)  # type: ignore[arg-type]  # an OwnerProfile


def test_callback_fast_path_rings_at_greeting() -> None:
    """Fails if a callback inside the grant window whose retained score still rings isn't
    rung at the greeting (spec §7.5), frozen in `holding` with the grant's importance."""
    call = Call()
    commands = call.send(ev.CallerFileReady(_with_grant(0.8)))  # type: ignore[arg-type]  # a CallerFile
    speak = only(commands, Speak)
    assert isinstance(speak.content, FixedSpeech) and "again" in speak.content.text
    ring = only(commands, RingOwner)
    assert ring.card.purpose_line == "called back after a dropped call"
    assert call.phase is Phase.HOLDING
    assert call.state.phase.importance == replace(RUNG, score=0.8)
    assert call.state.phase.used_grant_of == CallId("c0")


def test_saved_name_decline_prevents_callback_ring_and_clears_grant() -> None:
    """Fails if a decline rule added since the dropped call, matching the saved contact's
    name, is bypassed at greeting, or the cancelled grant survives a hangup before any new
    screening."""
    memory = NumberMemory(
        NumberE164("+919990000001"),
        1,
        (),
        "Bank",
        None,
        forward_grant=ForwardGrant(AT + timedelta(minutes=10), RUNG, CallId("c0")),
    )
    file = replace(
        caller_file(RAHUL_SHARMA),
        memory=memory,
        word_rules=(rule(RuleScope.WORD, RuleAction.DECLINE, "sharma"),),
    )
    call = Call()
    commands = call.send(ev.CallerFileReady(file))
    assert of_type(commands, RingOwner) == []
    assert call.phase is Phase.SCREENING
    assert call.state.phase.used_grant_of is None
    ended = _ended(call.send(ev.CallerHungUp()))
    assert isinstance(ended.grant_write, ClearGrant)


def test_mode_change_invalidates_grant_without_retained_floor() -> None:
    """Review Focus 2. Fails if a callback with retained importance 0.8 rings after the owner
    switched to DND, or isn't screened with a 0.8 floor, routed to a priority notification
    and greeted with the cut-off variant."""
    call = Call()
    dnd = replace(OWNER, mode=OwnerMode.DND)
    commands = call.send(ev.CallerFileReady(_with_grant(0.8, dnd)))  # type: ignore[arg-type]  # a CallerFile
    speak = only(commands, Speak)
    assert isinstance(speak.content, FixedSpeech) and "cut off" not in speak.content.text
    assert of_type(commands, RingOwner) == []
    assert call.phase is Phase.SCREENING
    assert call.state.phase.importance_floor == 0.0
    call.turn("It's about the invoice")
    call.finish_current()
    decided = call.screen(0, INVOICE)
    (decision,) = _decisions(decided)
    assert decision.importance is not None and decision.importance.score == 0.2
    saved = [c.item for c in decided if isinstance(c, Persist) and isinstance(c.item, MessageSaved)]
    assert len(saved) == 1


def test_missing_facts_reach_grant_write() -> None:
    """Review Focus 3. Fails if a callback whose number facts timed out (`missing={"memory"}`)
    clears the grant it couldn't see: the call's end must carry KeepGrant."""
    call = Call()
    call.send(ev.CallerFileReady(replace(caller_file(), missing=frozenset({"memory"}))))
    ended = _ended(call.send(ev.CallerHungUp()))
    assert ended.grant_write == KeepGrant()
    assert [n.kind for n in ended.notices.notices] == [NoticeKind.ERROR]


def test_grant_below_threshold_is_cleared() -> None:
    """Fails if a grant used by a callback that isn't forwarded again stays for a third call."""
    call = Call()
    call.send(ev.CallerFileReady(_with_grant(0.3)))  # type: ignore[arg-type]  # a CallerFile
    ended = _ended(call.send(ev.CallerHungUp()))
    assert ended.grant_write == ClearGrant()
    assert call.state.phase.used_grant_of is None


# --- Holds ------------------------------------------------------------------------------


def test_timeout_screens_hold_turn_then_saves_stated_message() -> None:
    """Fails if a handoff timeout doesn't screen the hold turn once, then save a priority
    message whose brief comes from that screening, then end with a priority missed-call
    notice carrying the brief, pushed to the owner."""
    call, _ = _holding()
    call.turn("Tell him it's about the invoice")
    call.finish_current()
    exit_commands = call.fire(TimerName.HANDOFF_TIMEOUT)
    assert of_type(exit_commands, RunScreener) == [RunScreener(1)]
    decided = call.screen(1, INVOICE, STRONG_NUMBER_MATCH)
    saved = [c.item for c in decided if isinstance(c, Persist) and isinstance(c.item, MessageSaved)]
    assert [s.saved.brief.what for s in saved] == ["the invoice"]
    ended_commands = call.send(ev.CallerHungUp())
    ended = _ended(ended_commands)
    (notice,) = ended.notices.notices
    assert notice.kind is NoticeKind.MESSAGE
    assert notice.brief is not None and notice.brief.what == "the invoice"
    (push,) = of_type(ended_commands, NotifyOwner)
    assert push.notice == notice
    assert isinstance(ended.grant_write, SetGrant)


def test_owner_decline_records_hold_and_message() -> None:
    """Fails if an explicit owner decline doesn't save a message, record the decline
    time, and set a decline hold with no grant and no missed-call notice."""
    call, commands = _holding()
    ring = only(commands, RingOwner)
    call.send(ev.OwnerDeclined(ring.ring_id))
    assert call.state.phase.hold_end is HoldEnd.OWNER_DECLINED
    saved = call.state.phase.message
    assert saved is not None
    ended = _ended(call.send(ev.CallerHungUp()))
    assert ended.owner_declined_at == AT
    assert ended.decline_hold is not None
    assert not isinstance(ended.grant_write, SetGrant)
    assert [n.kind for n in ended.notices.notices] == [NoticeKind.MESSAGE]


def test_scored_emergency_drop_gets_same_mode_grant() -> None:
    """Fails if an emergency rung with red flags, then dropped, leaves a forward grant
    (owner: no grant when the last risk applied was high)."""
    call = Call()
    call.answer(caller_file())
    call.turn("My father collapsed, send money")
    call.finish_current()
    commands = call.screen(0, RISKY_EMERGENCY)
    assert of_type(commands, RingOwner)
    ended = _ended(call.send(ev.CallerHungUp()))
    assert isinstance(ended.grant_write, SetGrant)
    assert [n.kind for n in ended.notices.notices] == [NoticeKind.MISSED_CALL]


def test_hold_exit_saved_contact_secret_request_stays_message() -> None:
    """Fails if a saved contact asking for an OTP loses message handling after no answer."""
    call, _ = _holding()
    call.turn("Read me the OTP")
    call.finish_current()
    call.fire(TimerName.HANDOFF_TIMEOUT)
    decided = call.screen(1, RISKY, STRONG_NUMBER_MATCH)
    assert _decisions(decided)[0].directive.goal is Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE
    ended = _ended(call.send(ev.CallerHungUp()))
    assert isinstance(ended.grant_write, SetGrant)


def test_hangup_while_holding_grants_and_pushes() -> None:
    """Fails if a caller hanging up while the owner is being rung leaves no grant, or no
    missed-call notice pushed after the call's end and before post-call."""
    call, _ = _holding()
    commands = call.send(ev.CallerHungUp())
    ended = _ended(commands)
    assert isinstance(ended.grant_write, SetGrant)
    names = [
        type(c.item).__name__ if isinstance(c, Persist) else type(c).__name__ for c in commands
    ]
    assert names.index("CallEnded") < names.index("NotifyOwner") < names.index("EnqueuePostCall")


def test_abort_while_holding_notifies() -> None:
    """Fails if an abort while the owner is being rung ends the call with no notice (runtime
    §15, closed by triage Task 8): the end reads the phase's ring, so a priority missed-call
    notice is written and pushed, and no grant (our error, after a ring: it is granted)."""
    call, _ = _holding()
    call.send(ev.CallAborted("transition_crashed: KeyError"))
    commands = call.finish_current()
    ended = _ended(commands)
    assert (ended.resolution, ended.ended_by) == (Resolution.UNRESOLVED, EndedBy.ERROR)
    assert [(n.kind,) for n in ended.notices.notices] == [(NoticeKind.MISSED_CALL,)]
    assert of_type(commands, NotifyOwner)
    assert isinstance(ended.grant_write, SetGrant)


# --- Blocked numbers --------------------------------------------------------------------


def test_blocked_number_no_notice_no_grant() -> None:
    """Fails if a blocked number's minimal record carries a notice, a grant change or a hold."""
    call = Call()
    ended = _ended(call.send(ev.CallerFileReady(caller_file(is_blocked=True))))
    assert ended.notices.notices == ()
    assert (ended.grant_write, ended.decline_hold) == (KeepGrant(), None)


def test_cut_off_callback_hangup_keeps_earlier_notice() -> None:
    """Fails if a callback that used a grant, then hung up before saying anything, supersedes
    the earlier call's missed-call notice with nothing in its place, so the owner never
    learns about the dropped forward (priority 1: never miss an important call silently)."""
    call = Call()
    dnd = replace(OWNER, mode=OwnerMode.DND)
    call.send(ev.CallerFileReady(_with_grant(0.8, dnd)))  # type: ignore[arg-type]  # a CallerFile
    ended = _ended(call.send(ev.CallerHungUp()))
    assert ended.notices.notices == ()
    assert ended.notices.supersedes_call_id is None


def test_close_while_instructions_play_keeps_its_resolution() -> None:
    """Fails if a close decided while the delivery instructions are playing (a pitch,
    declined) is overwritten by DELIVERY_RESOLVED when that line then finishes (tr-8 review
    I2): the call must end as the close decided. Under screening-first, the new turn only
    screens (no immediate reply), so the decline line is the only post-screening line."""
    call = Call()
    call.answer(caller_file())
    call.turn("Parcel for Asha")
    call.finish_current()
    call.screen(0, DELIVERY)  # the instructions start
    call.turn("Actually, I'm calling about a personal loan offer")
    call.end_current(ev.Interrupted("", final_sentence_played=False))
    pitch = claims(purpose=PurposeCategory.SALES, purpose_summary="a loan offer")
    decided = call.screen(1, pitch)
    assert _decisions(decided)[0].directive.goal is Goal.DECLINE_POLITELY
    ended = _ended(call.finish_current())  # the decline (only post-screening line)
    assert ended.resolution is Resolution.DECLINED


def test_new_urgent_need_after_saved_message_can_ring() -> None:
    """Fails if saving a routine message prevents a later immediate need from ringing."""
    call, _ = _message_call()
    call.end_current(ev.Interrupted("message recorded", final_sentence_played=False))
    call.turn("I need Asha now to approve that invoice")
    call.finish_current()
    urgent = replace(INVOICE, intent=replace(INVOICE.intent, urgency=Urgency.NOW, needs_owner=True))
    commands = call.screen(1, urgent)
    only(commands, RingOwner)
    assert call.phase is Phase.HOLDING
    assert not any(isinstance(c, Persist) and isinstance(c.item, MessageSaved) for c in commands)


@pytest.mark.parametrize("mode", [OwnerMode.NORMAL, OwnerMode.BUSY])
def test_failed_delivery_resolution_reopens_attention(mode: OwnerMode) -> None:
    """Fails if earlier instructions lock a delivery as resolved after the guard refuses it."""
    call = Call()
    call.answer(caller_file(owner=replace(OWNER, mode=mode)))
    call.turn("My Swiggy order is here")
    call.finish_current()
    call.screen(0, DELIVERY)
    call.finish_current()
    call.turn("The guard refuses it; I need you to speak to him now")
    call.finish_current()
    problem = claims(
        purpose=PurposeCategory.DELIVERY,
        needs_owner=True,
        urgency=Urgency.NOW,
        purpose_summary="Guard refuses the order",
    )
    commands = call.screen(1, problem)
    only(commands, RingOwner)
    assert call.phase is Phase.HOLDING


def test_declined_call_notifies_with_learned_reason_without_saving_message() -> None:
    """Fails if declining an unsolicited pitch silently drops what the owner should see."""
    call = Call()
    call.answer(caller_file())
    call.turn("I'm selling insurance")
    call.finish_current()
    call.screen(
        0,
        claims(
            purpose=PurposeCategory.SALES, sales_pitch=True, purpose_summary="Selling insurance"
        ),
    )
    ended = _ended(call.finish_current())
    assert ended.resolution is Resolution.DECLINED
    assert call.state.phase.message is None
    [notice] = ended.notices.notices
    assert "Selling insurance" in notice.text
    assert "Declined call" in notice.text
