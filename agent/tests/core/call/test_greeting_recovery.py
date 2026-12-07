"""A greeting cut off before its question was heard is said again when the caller's turn
brings nothing to answer, and the silence prompt never runs before the caller has heard the
greeting's question (owner, 2026-11-18: echo of the greeting cut it off, then "Hello, are
you still there?" played before the caller could answer)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import Command, FixedSpeech, RunScreener, Speak
from receptionist.core.call.events import TimerName
from receptionist.core.call.state import Phase, UtteranceKind
from receptionist.core.config import TimeoutConfig
from receptionist.core.greeting import PICKUP_HELLO, opening_line
from receptionist.core.triage.grant import CallbackGreeting
from tests.core.call.driver import Call, of_type, only
from tests.core.factories import caller_file

FILE = caller_file()
GREETING = opening_line(FILE, CallbackGreeting.NONE, "en")
FIRST_SENTENCE = "This is Asha's AI assistant, answering for her."
QUESTION = GREETING


def _cut_greeting(call: Call, spoken_text: str = "") -> None:
    """The greeting starts and a barge-in stops it with `spoken_text` heard in full."""
    call.send(ev.CallerFileReady(FILE))
    call.finish_current(PICKUP_HELLO)
    call.turn("Hello?")
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Interrupted(spoken_text))


def _spoken(commands: tuple[Command, ...]) -> list[Speak]:
    return of_type(commands, Speak)


def test_wordless_barge_in_replays_the_whole_greeting_without_a_silence_prompt() -> None:
    """Fails if a noise or echo burst that cut the greeting leaves the caller in silence
    until "are you still there?", instead of hearing the greeting again at once."""
    call = Call()
    _cut_greeting(call)
    commands = call.send(ev.CallerSpeechEnded(without_words=True))
    resumed = only(commands, Speak)
    assert resumed.content == FixedSpeech(GREETING)
    assert call.state.floor.current is not None
    assert call.state.floor.current.kind is UtteranceKind.GREETING
    assert TimerName.SILENCE_PROMPT not in call.state.timers


def test_resume_says_only_the_sentences_not_yet_heard() -> None:
    """Fails if a greeting cut during its question repeats the disclosure the caller already
    heard, or drops the question."""
    call = Call()
    _cut_greeting(call, spoken_text=FIRST_SENTENCE)
    resumed = only(call.send(ev.CallerSpeechEnded(without_words=True)), Speak)
    assert resumed.content == FixedSpeech(QUESTION)
    assert resumed.prefix is None  # the disclosure was heard in the first sentence


@pytest.mark.parametrize("text", ["Hello?", "Hai!", "hello hello", "हैलो", "haan"])
def test_hello_or_filler_after_a_cut_greeting_resumes_it_instead_of_screening(text: str) -> None:
    """Fails if "Hello?" said over the greeting (or echo transcribed as "Hai!") is screened
    as the caller's reason for calling, while the greeting's question was never heard."""
    call = Call()
    _cut_greeting(call)
    call.send(ev.CallerSpeechEnded())
    commands = call.send(ev.CallerTurnFinal(1, text, "en"))
    assert of_type(commands, RunScreener) == []
    assert only(commands, Speak).content == FixedSpeech(GREETING)
    assert TimerName.SILENCE_PROMPT not in call.state.timers


def test_turn_with_content_after_a_cut_greeting_is_screened_not_answered_with_the_greeting() -> (
    None
):
    """Fails if a caller who barged in with their reason for calling hears the greeting
    again instead of a reply, or if the unheard greeting is replayed later."""
    call = Call()
    _cut_greeting(call)
    call.send(ev.CallerSpeechEnded())
    commands = call.send(ev.CallerTurnFinal(1, "Ruko, this is Rahul from the bank", "en"))
    assert of_type(commands, RunScreener) != []
    assert _spoken(commands) == []
    assert call.state.phase.greeting_unheard is None


def test_speech_end_that_words_may_follow_waits_for_the_turn() -> None:
    """Fails if the greeting is replayed on a speech end that a transcribed turn follows,
    talking over the reply that turn needs."""
    call = Call()
    _cut_greeting(call)
    commands = call.send(ev.CallerSpeechEnded())
    assert _spoken(commands) == []
    assert call.state.phase.greeting_unheard == GREETING


def test_silence_prompt_starts_only_after_the_resumed_greeting_is_heard() -> None:
    """Fails if the silence timers run while the caller hasn't heard the greeting's
    question, so "are you still there?" plays before they had a chance to answer."""
    call = Call()
    _cut_greeting(call)
    call.send(ev.CallerSpeechEnded(without_words=True))
    assert TimerName.SILENCE_PROMPT not in call.state.timers
    call.finish_current(GREETING)
    assert TimerName.SILENCE_PROMPT in call.state.timers


def test_resumes_are_bounded_then_silence_handling_takes_over() -> None:
    """Fails if constant noise makes the greeting loop forever, or if past the bound a
    "hello" turn is swallowed instead of handled as an ordinary turn."""
    call = Call(timeouts=TimeoutConfig(greeting_resumes_max=1))
    _cut_greeting(call)
    call.send(ev.CallerSpeechEnded(without_words=True))  # resume 1
    call.send(ev.CallerSpeechStarted())
    call.end_current(ev.Interrupted(""))
    commands = call.send(ev.CallerSpeechEnded(without_words=True))
    assert _spoken(commands) == []
    assert TimerName.SILENCE_PROMPT in call.state.timers
    commands = call.send(ev.CallerTurnFinal(1, "Hello?", "en"))
    assert of_type(commands, RunScreener) != []


def test_a_greeting_that_finished_is_never_resumed() -> None:
    """Fails if a wordless burst after a fully heard greeting repeats it."""
    call = Call()
    call.send(ev.CallerFileReady(FILE))
    call.finish_current(PICKUP_HELLO)
    call.send(ev.CallerSpeechStarted())
    commands = call.send(ev.CallerSpeechEnded(without_words=True))
    assert _spoken(commands) == []
    assert TimerName.SILENCE_PROMPT in call.state.timers


def test_cut_greeting_is_not_resumed_outside_screening() -> None:
    """Fails if a cut greeting is replayed once the call has left screening (a hold), or a
    turn there is swallowed by the greeting check."""
    call = Call()
    call.send(ev.CallerFileReady(FILE))
    held = replace(
        call.state.phase,
        phase=Phase.HOLDING,
        greeting_unheard=GREETING,
        awaiting_opening_reply=False,
    )
    call.state = replace(call.state, phase=held)
    commands = call.send(ev.CallerSpeechEnded(without_words=True))
    assert _spoken(commands) == []
    assert call.state.phase.greeting_unheard is None


@pytest.mark.parametrize(
    ("known", "opener"), [(False, "May I know who's calling?"), (True, "How can I help?")]
)
def test_hello_first_responds_to_bare_hello_without_screening(known: bool, opener: str) -> None:
    """Fails if pickup starts with a question, or a bare hello needs a model request."""
    from tests.core.factories import RAHUL_SHARMA

    call = Call()
    pickup = only(
        call.send(ev.CallerFileReady(caller_file(RAHUL_SHARMA if known else None))), Speak
    )
    call.finish_current(PICKUP_HELLO)
    assert pickup.content == FixedSpeech(PICKUP_HELLO)
    assert pickup.prefix is None
    commands = call.turn("Hello?")
    assert of_type(commands, RunScreener) == []
    reply = only(commands, Speak)
    assert isinstance(reply.content, FixedSpeech)
    assert reply.prefix == FIRST_SENTENCE
    assert reply.content.text == opener


@pytest.mark.parametrize(
    "text", ["Hello, this is Rahul.", "Hello, Swiggy delivery.", "Hello, emergency!"]
)
def test_first_reply_with_contents_goes_straight_to_screening(text: str) -> None:
    """Fails if the hello-only shortcut swallows identity, purpose, or an urgent first turn."""
    call = Call()
    call.send(ev.CallerFileReady(FILE))
    call.finish_current(PICKUP_HELLO)
    commands = call.turn(text)
    assert of_type(commands, RunScreener)
    assert not of_type(commands, Speak)
    assert call.state.phase.caller_texts == (text,)


def test_hello_after_silence_prompt_asks_without_repeating_disclosure() -> None:
    """Fails if the opening question repeats the disclosure that the caller already heard."""
    call = Call()
    call.send(ev.CallerFileReady(FILE))
    call.finish_current(PICKUP_HELLO)
    only(call.fire(TimerName.SILENCE_PROMPT), Speak)
    call.finish_current(FIRST_SENTENCE + " Hello, are you still there?")
    reply = only(call.turn("Hello?"), Speak)
    assert reply.prefix is None and reply.content == FixedSpeech(QUESTION)


def test_substantive_turn_supersedes_the_queued_opening_question() -> None:
    """Fails if an old identity question plays after the caller already gave their name."""
    call = Call()
    call.send(ev.CallerFileReady(FILE))
    call.turn("Hello?")
    assert call.state.floor.queued is not None
    commands = call.turn("This is Rahul. There's an emergency.")
    assert only(commands, RunScreener).turn_index == 1
    assert not _spoken(call.end_current(ev.Interrupted("")))
    assert call.state.floor.queued is None


def test_interrupted_opening_keeps_disclosure_heard_across_language_switch() -> None:
    """Fails if a Hindi interruption makes the already-heard English disclosure repeat."""
    call = Call()
    call.send(ev.CallerFileReady(FILE))
    call.finish_current(PICKUP_HELLO)
    call.turn("Hello?")
    call.turn("राहुल बोल रहा हूँ।", language="hi")
    call.end_current(ev.Interrupted(FIRST_SENTENCE))
    assert call.state.floor.disclosure_heard
