from dataclasses import replace

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import FixedSpeech, RingOwner, RunScreener, Speak
from receptionist.core.call.state import Phase
from receptionist.core.call.turn_plan import (
    CallerReason,
    CallerRequest,
    ConversationState,
    TurnAction,
    TurnPlan,
)
from receptionist.core.models import OwnerMode, Resolution, RuleAction, RuleScope
from tests.core.call.driver import STRONG_NUMBER_MATCH, Call, only
from tests.core.factories import OWNER, caller_file, claims, rule


def test_turn_plan_speaks_directly():
    call = Call()
    call.answer(caller_file())
    call.turn("I'm calling about an appointment.")
    plan = TurnPlan("What time is the appointment?", TurnAction.CONTINUE, "")
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert only(commands, Speak).content == FixedSpeech(plan.speech)


def test_a_model_ring_is_blocked_in_do_not_disturb():
    call = Call()
    call.answer(caller_file(owner=replace(OWNER, mode=OwnerMode.DND)))
    caller_text = "Please put me through about dinner."
    call.turn(caller_text)
    plan = TurnPlan("I'll put you through.", TurnAction.RING, caller_text)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert not any(isinstance(command, RingOwner) for command in commands)
    assert only(commands, Speak).content != FixedSpeech(plan.speech)
    assert call.state.phase.message is not None
    assert call.state.phase.message.brief.what == caller_text


def test_a_model_ring_does_not_run_while_the_caller_has_resumed_speaking():
    call = Call()
    call.answer(caller_file())
    caller_text = "Please put me through."
    call.turn(caller_text)
    call.send(ev.CallerSpeechStarted())
    plan = TurnPlan("I'll put you through.", TurnAction.RING, caller_text)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert not any(isinstance(command, RingOwner | Speak) for command in commands)


@pytest.mark.parametrize("without_words", [True, False])
def test_plan_paused_by_caller_speech_only_resumes_on_wordless_end(without_words):
    call = Call()
    call.answer(caller_file())
    call.turn("I'm calling about a birthday event.")
    call.send(ev.CallerSpeechStarted())
    reply = "Which date are you planning for?"
    plan = TurnPlan(reply, TurnAction.CONTINUE, "")
    call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    commands = call.send(ev.CallerSpeechEnded(without_words=without_words))
    if without_words:
        assert only(commands, Speak).content == FixedSpeech(reply)
    else:
        assert not any(isinstance(command, Speak) for command in commands)
        call.send(ev.CallerTurnFinal(1, "Actually, the booking is confirmed.", "en"))
    assert call.state.phase.paused_screening is None


def test_runtime_rejects_message_save_when_caller_asked_to_connect():
    call = Call()
    call.answer(caller_file(owner=replace(OWNER, mode=OwnerMode.DND)))
    text = "Can you connect me with her?"
    call.turn(text)
    conversation = ConversationState(
        request=CallerRequest.SPEAK, request_quote=text, message_consent=True
    )
    plan = TurnPlan("", TurnAction.SAVE_MESSAGE, text, conversation)
    call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert call.state.phase.message is None


def test_declining_a_call_uses_a_signoff_without_a_message_offer():
    call = Call()
    call.answer(caller_file())
    caller_text = "I want to sell an insurance policy."
    call.turn(caller_text)
    plan = TurnPlan("Would you like to leave a message?", TurnAction.DECLINE, caller_text)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert only(commands, Speak).content != FixedSpeech(plan.speech)


def test_unknown_caller_with_a_specific_reason_can_ring_in_normal_mode():
    call = Call()
    call.answer(caller_file())
    reason = "I'm from her clinic calling about a post-surgery appointment."
    request = "Can I speak with her?"
    call.turn(f"{reason} {request}")
    conversation = ConversationState(
        reason=CallerReason.LEGITIMATE,
        reason_quote=reason,
        request=CallerRequest.SPEAK,
        request_quote=request,
    )
    plan = TurnPlan("What details do you need?", TurnAction.CONTINUE, "", conversation)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert any(isinstance(command, RingOwner) for command in commands)
    assert call.state.phase.conversation == conversation

    call.finish_current()
    call.fire(ev.TimerName.HANDOFF_TIMEOUT)
    call.send(ev.CallerHungUp())
    assert call.phase is Phase.ENDED


def test_unknown_caller_stating_only_a_relationship_does_not_ring():
    call = Call()
    call.answer(caller_file())
    call.turn("I'm her friend. Can I speak with her?")
    conversation = ConversationState(
        reason=CallerReason.UNCLEAR,
        request=CallerRequest.SPEAK,
        request_quote="Can I speak with her?",
    )
    plan = TurnPlan("I'll connect you.", TurnAction.RING, "", conversation)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert not any(isinstance(command, RingOwner) for command in commands)
    assert only(commands, Speak).content != FixedSpeech(plan.speech)


def test_routine_ring_blocked_by_busy_mode_offers_message_without_saving():
    call = Call()
    call.answer(caller_file(owner=replace(OWNER, mode=OwnerMode.BUSY)))
    reason = "I'm calling about a regular follow-up appointment."
    request = "Can I speak with her?"
    call.turn(f"{reason} {request}")
    conversation = ConversationState(
        reason=CallerReason.LEGITIMATE,
        reason_quote=reason,
        request=CallerRequest.SPEAK,
        request_quote=request,
    )
    plan = TurnPlan("I'll connect you.", TurnAction.RING, reason, conversation)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert not any(isinstance(command, RingOwner) for command in commands)
    assert call.state.phase.message is None
    assert only(commands, Speak).content == FixedSpeech("Would you like to leave a message?")


def test_runtime_blocks_dropoff_when_caller_corrected_the_location():
    call = Call()
    call.answer(caller_file())
    correction = "There is no front desk here."
    call.turn(correction)
    conversation = ConversationState(
        delivery_known=True, location_blocked=True, location_quote=correction
    )
    plan = TurnPlan("", TurnAction.DROPOFF, correction, conversation)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert only(commands, Speak).content == FixedSpeech(
        "I can't confirm a drop-off spot. Would you like to leave a message?"
    )
    assert call.state.phase.conversation.location_blocked


def test_runtime_does_not_save_a_reason_as_a_message_without_consent():
    call = Call()
    call.answer(caller_file())
    call.turn("I just wanted to say hello.")
    plan = TurnPlan(
        "I'll pass your message along.",
        TurnAction.SAVE_MESSAGE,
        "I just wanted to say hello.",
        ConversationState(reason=CallerReason.CASUAL),
    )
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert call.state.phase.message is None
    assert only(commands, Speak).content == FixedSpeech("Would you like to leave a message?")


def test_continue_cannot_promise_a_message_or_invent_a_dropoff():
    call = Call()
    call.answer(caller_file())
    correction = "There is no front desk here."
    call.turn(correction)
    conversation = ConversationState(
        delivery_known=True,
        location_blocked=True,
        location_quote=correction,
    )
    plan = TurnPlan(
        "Leave the package with security. I'll pass that along.",
        TurnAction.CONTINUE,
        "",
        conversation,
    )
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert only(commands, Speak).content == FixedSpeech("Would you like to leave a message?")
    assert call.state.phase.message is None


@pytest.mark.parametrize(
    ("mode", "rule_action", "rings"),
    [
        (OwnerMode.NORMAL, None, True),
        (OwnerMode.BUSY, None, True),
        (OwnerMode.DND, None, False),
        (OwnerMode.NORMAL, RuleAction.NEVER_RING, False),
        (OwnerMode.BUSY, RuleAction.TAKE_MESSAGE, False),
    ],
)
def test_unavailable_delivery_location_rings_only_when_policy_allows(mode, rule_action, rings):
    call = Call()
    rules = (rule(RuleScope.NUMBER, rule_action),) if rule_action else ()
    call.answer(replace(caller_file(owner=replace(OWNER, mode=mode)), number_rules=rules))
    correction = "There is no front desk here."
    call.turn(correction)
    conversation = ConversationState(
        delivery_known=True,
        location_blocked=True,
        delivery_handoff_blocked=True,
        location_quote=correction,
    )
    plan = TurnPlan("I'll ask the owner.", TurnAction.CONTINUE, "", conversation)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    if rings:
        assert only(commands, RingOwner).card.purpose_line == correction
    else:
        assert not any(isinstance(c, RingOwner) for c in commands)
        assert "leave a message" in only(commands, Speak).content.text
    assert call.state.phase.message is None


def test_unanswered_delivery_escalation_offers_message_without_saving_or_reringing():
    call = Call()
    call.answer(caller_file())
    correction = "There is no front desk here."
    call.turn(correction)
    conversation = ConversationState(
        delivery_known=True,
        location_blocked=True,
        delivery_handoff_blocked=True,
        location_quote=correction,
    )
    plan = TurnPlan("", TurnAction.RING, correction, conversation)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert any(isinstance(c, RingOwner) for c in commands)
    call.finish_current()
    commands = call.fire(ev.TimerName.HANDOFF_TIMEOUT)
    assert "leave a message" in only(commands, Speak).content.text
    assert call.state.phase.message is None
    call.finish_current()
    call.turn("There still is no front desk.")
    commands = call.send(ev.ScreeningCompleted(1, claims(), STRONG_NUMBER_MATCH, plan))
    assert not any(isinstance(c, RingOwner) for c in commands)
    assert call.state.phase.message is None


def test_hangup_after_unanswered_delivery_escalation_ends_cleanly():
    call = Call()
    call.answer(caller_file())
    call.turn("No front desk.")
    conversation = ConversationState(
        delivery_known=True,
        location_blocked=True,
        delivery_handoff_blocked=True,
        location_quote="No front desk.",
    )
    plan = TurnPlan("", TurnAction.RING, "No front desk.", conversation)
    call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    call.finish_current()
    call.fire(ev.TimerName.HANDOFF_TIMEOUT)
    call.finish_current("Would you like to leave a message about the delivery?")
    call.send(ev.CallerHungUp())
    assert call.phase is Phase.ENDED
    assert call.state.phase.message is None


@pytest.mark.parametrize("stop_first", [True, False])
def test_wordless_interruption_resumes_unheard_sentence(stop_first):
    call = Call()
    call.answer(caller_file())
    call.turn("It's about the appointment.")
    first = "I can help with that."
    remaining = "Which date should I tell her?"
    plan = TurnPlan(f"{first} {remaining}", TurnAction.CONTINUE, "")
    call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    call.send(ev.CallerSpeechStarted())
    stop = ev.Interrupted(first, False)
    if stop_first:
        call.end_current(stop)
        commands = call.send(ev.CallerSpeechEnded(without_words=True))
    else:
        call.send(ev.CallerSpeechEnded(without_words=True))
        commands = call.end_current(stop)
    assert only(commands, Speak).content == FixedSpeech(remaining)


@pytest.mark.parametrize("stop_first", [True, False])
@pytest.mark.parametrize("saved_message", [True, False])
def test_caller_can_interrupt_a_soft_signoff(stop_first, saved_message):
    call = Call()
    call.answer(caller_file())
    call.turn("The appointment is at four.")
    conversation = ConversationState(request=CallerRequest.MESSAGE, message_consent=True)
    if saved_message:
        plan = TurnPlan("", TurnAction.SAVE_MESSAGE, "The appointment is at four.", conversation)
        call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    else:
        plan = TurnPlan("Which date?", TurnAction.CONTINUE, "")
        call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
        call.finish_current("Which date?")
        call.fire(ev.TimerName.SILENCE_END)
    call.send(ev.CallerSpeechStarted())
    stop = ev.Interrupted("", False)
    if stop_first:
        call.end_current(stop)
    call.send(ev.CallerSpeechEnded())
    commands = call.send(ev.CallerTurnFinal(1, "Actually, it's at five.", "en"))
    assert only(commands, RunScreener).turn_index == 1
    if not stop_first:
        call.end_current(stop)
    assert call.phase is Phase.SCREENING
    if saved_message:
        updated = TurnPlan("", TurnAction.SAVE_MESSAGE, "Actually, it's at five.", conversation)
        call.send(ev.ScreeningCompleted(1, claims(), STRONG_NUMBER_MATCH, updated))
        call.finish_current()
        assert (
            call.state.phase.message.brief.what
            == "The appointment is at four.\nActually, it's at five."
        )


def test_one_model_timeouts_offer_message_without_saving_spoken_call_context():
    call = Call()
    call.answer(caller_file())
    failure = ev.ScreenerFailure(ev.ScreenerStage.TIMEOUT)
    call.turn("I need to discuss the appointment.")
    call.send(ev.ScreeningFailed(0, failure, requires_message_consent=True))
    call.finish_current()
    call.turn("Can you put me through?")
    commands = call.send(ev.ScreeningFailed(1, failure, requires_message_consent=True))
    offer = only(commands, Speak).content.text
    assert "leave a message" in offer
    assert call.state.phase.message is None
    call.finish_current(offer)
    assert only(call.turn("Yes."), RunScreener).turn_index == 2


def test_acknowledging_delivery_directions_records_instructions_given():
    call = Call()
    call.answer(caller_file())
    call.turn("Swiggy delivery.")
    plan = TurnPlan(
        "", TurnAction.DROPOFF, "Swiggy delivery.", ConversationState(delivery_known=True)
    )
    call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    call.finish_current("Please leave it at the front desk. Does that work?")
    call.turn("Okay.")
    call.finish_current()
    assert call.state.phase.resolution is Resolution.DELIVERY_INSTRUCTIONS_GIVEN
