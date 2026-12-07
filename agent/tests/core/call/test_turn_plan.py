from dataclasses import replace

from receptionist.core.call import events as ev
from receptionist.core.call.commands import FixedSpeech, RingOwner, Speak
from receptionist.core.call.turn_plan import TurnAction, TurnPlan
from receptionist.core.models import OwnerMode
from tests.core.call.driver import STRONG_NUMBER_MATCH, Call, only
from tests.core.factories import OWNER, caller_file, claims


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


def test_declining_a_call_uses_a_signoff_without_a_message_offer():
    call = Call()
    call.answer(caller_file())
    caller_text = "I want to sell an insurance policy."
    call.turn(caller_text)
    plan = TurnPlan("Would you like to leave a message?", TurnAction.DECLINE, caller_text)
    commands = call.send(ev.ScreeningCompleted(0, claims(), STRONG_NUMBER_MATCH, plan))
    assert only(commands, Speak).content != FixedSpeech(plan.speech)
