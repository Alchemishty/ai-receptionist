"""Greeting protection ignores raw VAD; committed words remain interruptible and retained."""

from __future__ import annotations

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import FixedSpeech, RunScreener, Speak, StopSpeaking
from receptionist.core.echo_text import repeats
from tests.core.call.driver import Call, of_type
from tests.core.factories import caller_file

FILE = caller_file()
GREETING = "Hi, this is Asha's AI assistant, answering for her. May I know who's calling?"


def _greeting_playing() -> Call:
    call = Call()
    call.send(ev.CallerFileReady(FILE))
    return call


def test_speech_onset_does_not_stop_protected_greeting() -> None:
    """Fails if raw VAD from startup echo cuts off the protected greeting."""
    call = _greeting_playing()
    commands = call.send(ev.CallerSpeechStarted())
    assert of_type(commands, StopSpeaking) == []
    assert of_type(commands, RunScreener) == []
    assert of_type(commands, Speak) == []


@pytest.mark.parametrize("words", ["This is Asha", "answering for her", "Emergency!"])
def test_greeting_words_are_not_discarded_as_echo(words: str) -> None:
    """Fails if browser-cleaned caller words are still rejected by greeting similarity."""
    call = _greeting_playing()
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Interrupted(""))
    call.send(ev.CallerSpeechEnded())
    commands = call.send(ev.CallerTurnFinal(0, words, "en"))
    assert len(of_type(commands, RunScreener)) == 1
    assert call.state.phase.caller_texts == (words,)
    assert call.state.phase.greeting_unheard is None


@pytest.mark.parametrize("words", ["Ruko, ruko.", "Hello, Swiggy here.", "This is Rahul"])
def test_caller_words_over_the_greeting_stop_it_and_are_answered(words: str) -> None:
    """Fails if a real interruption ("ruko", "hello", a name) leaves the greeting playing or
    goes unscreened, or if the cut greeting is replayed over the reply afterwards."""
    call = _greeting_playing()
    greeting_id = call.current_id()
    call.send(ev.CallerSpeechStarted())
    call.send(ev.CallerSpeechEnded())
    commands = call.send(ev.CallerTurnFinal(0, words, None))
    assert StopSpeaking(greeting_id) in commands
    assert of_type(commands, RunScreener) != []
    commands = call.end_current(ev.Interrupted(""))
    assert of_type(commands, Speak) == []
    assert call.state.phase.greeting_unheard is None


@pytest.mark.parametrize("words", ["haan", "Hai!", "okay", "हम्म"])
def test_backchannel_over_the_greeting_leaves_it_playing(words: str) -> None:
    """Fails if a backchannel (or its echo: "Hai!") cuts the greeting. Nothing would resume
    it, since the caller's turn is already over, so the caller would wait in silence."""
    call = _greeting_playing()
    call.send(ev.CallerSpeechStarted())
    call.send(ev.CallerSpeechEnded())
    commands = call.send(ev.CallerTurnFinal(0, words, None))
    assert of_type(commands, StopSpeaking) == []
    assert of_type(commands, RunScreener) == []


def test_bare_hello_during_pickup_stops_it_and_queues_the_disclosure() -> None:
    """Fails if a bare hello over pickup is sent to screening or the follow-up is lost."""
    call = _greeting_playing()
    pickup_id = call.current_id()
    commands = call.turn("Hello?")
    assert StopSpeaking(pickup_id) in commands
    assert of_type(commands, RunScreener) == []
    followup = of_type(call.end_current(ev.Interrupted("")), Speak)
    assert len(followup) == 1
    assert isinstance(followup[0].content, FixedSpeech)
    assert followup[0].prefix == "This is Asha's AI assistant, answering for her."
    assert followup[0].content.text == "May I know who's calling?"
    assert call.state.phase.greeting_unheard is None


@pytest.mark.parametrize(
    "heard", ["This is", "Hai!", "Miras", "Hi. The Mira's AI", "This is Mira", "Answering", ""]
)
def test_garbled_echo_still_repeats_the_greeting(heard: str) -> None:
    """Fails if STT's real transcripts of the greeting's echo (2026-11-18 calls) aren't
    recognised, so echo would become a caller turn."""
    said = "Hi, this is Meera's AI assistant, answering for her. May I know who's calling?"
    assert repeats(heard, said)


@pytest.mark.parametrize("heard", ["Hello?", "Ruko, ruko.", "This is Rahul", "haan ji", "Rahul"])
def test_callers_own_words_do_not_repeat_the_greeting(heard: str) -> None:
    """Fails if a caller's interruption is mistaken for echo and ignored."""
    assert not repeats(heard, GREETING.replace("Asha", "Meera"))
