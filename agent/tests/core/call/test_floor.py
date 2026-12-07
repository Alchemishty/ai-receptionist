"""The floor: turn-taking, silence timers, speech failures and the AI disclosure (design §6.5),
plus the fixed lines and the greeting it speaks (design §6.8)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

import pytest

from receptionist.core import directives
from receptionist.core.call import events as ev
from receptionist.core.call.commands import (
    CancelTimer,
    Command,
    DirectiveSpeech,
    FixedSpeech,
    Speak,
    StartTimer,
    StopSpeaking,
)
from receptionist.core.call.events import TimerName
from receptionist.core.call.floor import (
    FloorSignal,
    SpeechRequest,
    UtteranceDone,
    VoiceGone,
    fixed_line_deadline_seconds,
    floor_on_event,
    floor_say,
)
from receptionist.core.call.state import (
    FloorState,
    IdCounters,
    UtteranceKind,
    next_effect_id,
    next_ring_id,
    next_utterance_id,
)
from receptionist.core.call.timers import cancel_timer, is_current, start_timer
from receptionist.core.config import TimeoutConfig
from receptionist.core.directive import Directive, Goal
from receptionist.core.fixed_lines import FixedLines, fixed_lines
from receptionist.core.greeting import GENERIC_INTERNAL_ERROR_EN, greeting, internal_error_line
from receptionist.core.ids import CallId
from receptionist.core.triage.grant import CallbackGreeting
from tests.core.factories import OWNER, RAHUL_SHARMA, caller_file

CALL_ID = CallId("c1")
LINES = fixed_lines("en", OWNER)
TIMEOUTS = TimeoutConfig()
HOLD = directives.hold_for_owner()
PURPOSE = directives.learn_purpose()


@dataclass
class Floor:
    """A floor plus its timer registry and id counters, threaded through each call."""

    floor: FloorState = field(default_factory=lambda: FloorState(disclosure_heard=True))
    registry: Mapping[TimerName, int] = field(default_factory=dict)
    ids: IdCounters = field(default_factory=IdCounters)

    def on(self, event: ev.Event) -> tuple[FloorSignal | None, tuple[Command, ...]]:
        self.floor, self.registry, self.ids, signal, commands = floor_on_event(
            self.floor, self.registry, self.ids, CALL_ID, event, LINES, TIMEOUTS
        )
        return signal, commands

    def say(
        self,
        content: DirectiveSpeech | FixedSpeech,
        goal: Goal | None = Goal.LEARN_PURPOSE,
        kind: UtteranceKind = UtteranceKind.DIRECTIVE,
    ) -> tuple[Command, ...]:
        request = SpeechRequest(content, kind, goal, cause_event_id="cause")
        self.floor, self.registry, self.ids, commands = floor_say(
            self.floor, self.registry, self.ids, CALL_ID, request, LINES, TIMEOUTS
        )
        return commands

    def say_directive(self, directive: Directive = PURPOSE) -> str:
        commands = self.say(DirectiveSpeech(directive, is_final_line=False), directive.goal)
        return _only(commands, Speak).utterance_id


def _only[C](commands: tuple[Command, ...], kind: type[C]) -> C:
    matching = [c for c in commands if isinstance(c, kind)]
    assert len(matching) == 1, commands
    return matching[0]


def _silence_starts(commands: tuple[Command, ...]) -> list[StartTimer]:
    silence = (TimerName.SILENCE_PROMPT, TimerName.SILENCE_END)
    return [c for c in commands if isinstance(c, StartTimer) and c.timer in silence]


def _ended(utterance_id: str, reason: ev.UtteranceEndReason) -> ev.UtteranceEnded:
    return ev.UtteranceEnded(utterance_id, reason)


def _responder_failed(
    spoken: str = "", stage: ev.ResponderStage = ev.ResponderStage.FIRST_TOKEN
) -> ev.Failed:
    return ev.Failed(ev.ResponderFailure(stage), spoken)


def _tts_failed(spoken: str = "") -> ev.Failed:
    return ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), spoken)


# --- Silence (M9, N3) -------------------------------------------------------------------


def test_noise_barge_in_restarts_timers_on_speech_end() -> None:
    """Fails if a noise barge-in (started, interrupted, ended, no turn) leaves the silence
    timers stopped, so a caller who then says nothing is never prompted, or if they restart
    while the caller is still making noise (Review Focus 5, M9)."""
    f = Floor(floor=FloorState(disclosure_heard=True, silence_armed=True))
    u1 = f.say_directive()
    _, started = f.on(ev.CallerSpeechStarted())
    assert StopSpeaking(u1) in started
    _, interrupted = f.on(_ended(u1, ev.Interrupted("")))
    assert _silence_starts(started + interrupted) == []

    generation = f.ids.timer_generation + 1
    _, speech_ended = f.on(ev.CallerSpeechEnded())

    assert speech_ended == (
        StartTimer(TimerName.SILENCE_PROMPT, 5, generation),
        StartTimer(TimerName.SILENCE_END, 12, generation + 1),
    )


def test_noise_barge_in_restarts_timers_when_stop_reported_last() -> None:
    """Fails if a noise barge-in whose speech ends before the supervisor reports the
    interruption (a cough shorter than the stop) leaves the silence timers stopped, so a
    caller who then says nothing is never prompted and the call hangs (rt-3 review)."""
    f = Floor(floor=FloorState(disclosure_heard=True, silence_armed=True))
    u1 = f.say_directive()
    f.on(ev.CallerSpeechStarted())
    _, speech_ended = f.on(ev.CallerSpeechEnded())
    assert _silence_starts(speech_ended) == []  # the agent line is still being stopped

    generation = f.ids.timer_generation + 1
    _, interrupted = f.on(_ended(u1, ev.Interrupted("")))

    assert _silence_starts(interrupted) == [
        StartTimer(TimerName.SILENCE_PROMPT, 5, generation),
        StartTimer(TimerName.SILENCE_END, 12, generation + 1),
    ]


def test_interrupt_alone_does_not_start_silence() -> None:
    """Fails if an interrupted agent line starts the silence timers while the caller is still
    talking, so a long answer is cut off by the silence prompt."""
    f = Floor(floor=FloorState(disclosure_heard=True, silence_armed=True))
    u1 = f.say_directive()
    f.on(ev.CallerSpeechStarted())
    _, commands = f.on(_ended(u1, ev.Interrupted("May I")))
    assert _silence_starts(commands) == []


def test_silence_timers_only_when_armed() -> None:
    """Fails if silence handling runs outside `screening` (unarmed), e.g. a forwarded caller on
    hold is prompted or ended for silence (N3)."""
    f = Floor(floor=FloorState(disclosure_heard=True, silence_armed=False))
    _, speech_ended = f.on(ev.CallerSpeechEnded())
    u1 = f.say_directive()
    _, finished = f.on(_ended(u1, ev.Finished("May I ask what it's about?")))
    assert _silence_starts(speech_ended + finished) == []

    before = (f.floor, dict(f.registry), f.ids)
    signal, fired = f.on(ev.TimerFired(TimerName.SILENCE_END, f.ids.timer_generation))
    assert (signal, fired) == (None, ())
    assert (f.floor, dict(f.registry), f.ids) == before


def test_stale_timer_generation_is_ignored() -> None:
    """Fails if a fire from a cancelled timer is acted on, so a caller is prompted for a
    silence that a later restart superseded."""
    f = Floor(floor=FloorState(disclosure_heard=True, silence_armed=True))
    _, first = f.on(ev.CallerSpeechEnded())
    g1 = first[0].generation if isinstance(first[0], StartTimer) else -1
    f.on(ev.CallerSpeechStarted())
    _, second = f.on(ev.CallerSpeechEnded())
    g2 = second[0].generation if isinstance(second[0], StartTimer) else -1
    assert g2 > g1 > 0

    before = (f.floor, dict(f.registry), f.ids)
    assert f.on(ev.TimerFired(TimerName.SILENCE_PROMPT, g1)) == (None, ())
    assert (f.floor, dict(f.registry), f.ids) == before

    _, accepted = f.on(ev.TimerFired(TimerName.SILENCE_PROMPT, g2))
    prompt = _only(accepted, Speak)
    assert prompt.content == FixedSpeech(LINES.for_goal(Goal.HANDLE_SILENCE))


def test_silence_prompt_keeps_end_timer_running() -> None:
    """Fails if the silence prompt's own playback restarts the silence timers, so a silent
    caller is prompted every few seconds and the call never ends."""
    f = Floor(floor=FloorState(disclosure_heard=True, silence_armed=True))
    _, started = f.on(ev.CallerSpeechEnded())
    prompt_generation = started[0].generation if isinstance(started[0], StartTimer) else -1
    _, fired = f.on(ev.TimerFired(TimerName.SILENCE_PROMPT, prompt_generation))
    prompt = _only(fired, Speak)
    assert not any(isinstance(c, CancelTimer) and c.timer is TimerName.SILENCE_END for c in fired)

    _, finished = f.on(_ended(prompt.utterance_id, ev.Finished("Hello, are you still there?")))
    assert _silence_starts(finished) == []
    assert TimerName.SILENCE_END in f.registry


# --- Speech failures (M2, D3, M13) ------------------------------------------------------


def test_responder_failure_with_nothing_spoken_retries_template_once() -> None:
    """Fails if a Responder failure before any word leaves the caller in silence, changes the
    goal, or retries the same goal more than once (M2, D3)."""
    f = Floor()
    u1 = f.say_directive(HOLD)
    failed = _ended(u1, _responder_failed())
    signal, commands = f.on(failed)

    retry = _only(commands, Speak)
    assert retry == Speak(
        "c1:u2", FixedSpeech(LINES.for_goal(Goal.HOLD_FOR_OWNER)), None, failed.event_id
    )
    assert isinstance(signal, UtteranceDone)
    assert signal.retried_as == "c1:u2"
    assert f.floor.current is not None and f.floor.current.retried_from == u1

    signal, commands = f.on(_ended("c1:u2", _responder_failed()))
    assert [c for c in commands if isinstance(c, Speak)] == []
    assert isinstance(signal, UtteranceDone)
    assert signal.retried_as is None


def test_second_responder_failure_on_same_goal_still_gets_template() -> None:
    """Fails if a second line with an already-retried goal (two purpose asks, say) fails
    before any word and gets no template: the caller's turn goes unanswered and the ask is
    lost, so the call decides differently (owner, 2026-11-15; Task 5 metamorphic property)."""
    f = Floor()
    first = f.say_directive(PURPOSE)
    f.on(_ended(first, _responder_failed()))
    f.on(_ended("c1:u2", ev.Finished(LINES.for_goal(Goal.LEARN_PURPOSE))))

    second = f.say_directive(PURPOSE)
    failed = _ended(second, _responder_failed())
    signal, commands = f.on(failed)

    retry = _only(commands, Speak)
    assert retry == Speak(
        "c1:u4", FixedSpeech(LINES.for_goal(Goal.LEARN_PURPOSE)), None, failed.event_id
    )
    assert isinstance(signal, UtteranceDone)
    assert signal.retried_as == "c1:u4"


def test_first_token_failure_after_filler_retries_template() -> None:
    """Fails if a Responder that missed its first-token deadline after the filler played
    gets no template, so the caller hears "One moment." and then silence. The filler isn't
    the reply, so the line counts as unheard (owner, 2026-11-15, rt-12)."""
    f = Floor()
    u1 = f.say_directive(HOLD)
    failed = _ended(u1, _responder_failed(LINES.filler_for(0), ev.ResponderStage.FIRST_TOKEN))
    signal, commands = f.on(failed)

    retry = _only(commands, Speak)
    assert retry == Speak(
        "c1:u2", FixedSpeech(LINES.for_goal(Goal.HOLD_FOR_OWNER)), None, failed.event_id
    )
    assert isinstance(signal, UtteranceDone)
    assert signal.retried_as == "c1:u2"
    assert f.floor.responder_failures == 1


def test_responder_failure_after_speaking_is_done() -> None:
    """Fails if a Responder failure after words were heard is retried, so the caller hears the
    line twice."""
    f = Floor()
    u1 = f.say_directive(HOLD)
    reason = _responder_failed("Let me check.", ev.ResponderStage.STREAM)
    signal, commands = f.on(_ended(u1, reason))
    assert [c for c in commands if isinstance(c, Speak)] == []
    assert isinstance(signal, UtteranceDone)
    assert (signal.intent.utterance_id, signal.reason, signal.retried_as) == (u1, reason, None)


def test_tts_failure_retries_once_then_voice_gone() -> None:
    """Fails if a TTS failure isn't retried with the template, or if a second one in a row
    keeps trying to speak instead of reporting that the voice is gone."""
    f = Floor()
    u1 = f.say_directive()
    _, commands = f.on(_ended(u1, _tts_failed()))
    retry = _only(commands, Speak)
    assert retry.content == FixedSpeech(LINES.for_goal(Goal.LEARN_PURPOSE))

    signal, commands = f.on(_ended(retry.utterance_id, _tts_failed()))
    assert signal == VoiceGone()
    assert [c for c in commands if isinstance(c, Speak)] == []
    assert f.say(DirectiveSpeech(PURPOSE, is_final_line=False)) == ()


def test_circuit_breaker_switches_to_templates() -> None:
    """Fails if the Responder keeps being called after two failures in one call, so every
    later line risks the same failure (D3)."""
    f = Floor()
    for _ in range(TIMEOUTS.responder_failures_before_templates):
        u = f.say_directive()
        f.on(_ended(u, _responder_failed("Okay.", ev.ResponderStage.STREAM)))
    commands = f.say(DirectiveSpeech(PURPOSE, is_final_line=False))
    assert _only(commands, Speak).content == FixedSpeech(LINES.for_goal(Goal.LEARN_PURPOSE))


def test_failure_for_stale_utterance_is_ignored() -> None:
    """Fails if a late result for an earlier utterance changes the floor or speaks, e.g. a
    retry for a line that was already replaced (M13)."""
    f = Floor()
    u1 = f.say_directive()
    f.on(_ended(u1, ev.Finished("May I ask what it's about?")))
    f.say_directive(HOLD)

    before = (f.floor, dict(f.registry), f.ids)
    assert f.on(_ended(u1, _responder_failed())) == (None, ())
    assert (f.floor, dict(f.registry), f.ids) == before


def test_speech_while_speaking_is_queued() -> None:
    """Fails if a new line talks over the one playing, or if a queued line is never spoken."""
    f = Floor()
    u1 = f.say_directive()
    assert f.say(DirectiveSpeech(HOLD, is_final_line=False), Goal.HOLD_FOR_OWNER) == ()
    _, commands = f.on(_ended(u1, ev.Finished("May I ask what it's about?")))
    queued = _only(commands, Speak)
    assert queued.content == DirectiveSpeech(HOLD, is_final_line=False)
    assert queued.utterance_id == "c1:u2"


def test_new_line_waits_while_caller_talks() -> None:
    """Fails if a line decided while the caller is talking (e.g. a screening result) is
    spoken over them instead of waiting until they stop (owner, 2026-11-15)."""
    f = Floor()
    f.on(ev.CallerSpeechStarted())
    assert f.say(DirectiveSpeech(PURPOSE, is_final_line=False)) == ()
    _, commands = f.on(ev.CallerSpeechEnded())
    assert _only(commands, Speak).content == DirectiveSpeech(PURPOSE, is_final_line=False)


def test_retry_waits_while_caller_talks_and_keeps_its_id() -> None:
    """Fails if a template retry is spoken over a talking caller, or if its id isn't
    reported at once, so the phase loses a closing line it is following through retries
    (owner, 2026-11-15). A line decided meanwhile plays after the retry."""
    f = Floor()
    u1 = f.say_directive(HOLD)
    f.on(ev.CallerSpeechStarted())
    signal, commands = f.on(_ended(u1, _responder_failed()))
    assert isinstance(signal, UtteranceDone)
    assert signal.retried_as == "c1:u2"
    assert [c for c in commands if isinstance(c, Speak)] == []
    assert f.say(DirectiveSpeech(PURPOSE, is_final_line=False)) == ()

    _, commands = f.on(ev.CallerSpeechEnded())
    retry = _only(commands, Speak)
    assert retry.utterance_id == "c1:u2"
    assert retry.content == FixedSpeech(LINES.for_goal(Goal.HOLD_FOR_OWNER))
    assert f.floor.current is not None and f.floor.current.retried_from == u1

    _, commands = f.on(_ended("c1:u2", ev.Finished("Let me check if she's free.")))
    assert _only(commands, Speak).content == DirectiveSpeech(PURPOSE, is_final_line=False)


def test_failed_final_line_retries_with_closing_template() -> None:
    """Fails if a failed closing line is retried with a template that asks a question, so
    the caller is asked something and then hung up on (owner, 2026-11-15)."""
    f = Floor()
    close = directives.neutral_close()
    u1 = _only(f.say(DirectiveSpeech(close, is_final_line=True), close.goal), Speak)
    _, commands = f.on(_ended(u1.utterance_id, _responder_failed()))
    retry = _only(commands, Speak)
    assert retry.content == FixedSpeech(LINES.for_goal(Goal.NEUTRAL_CLOSE, is_final_line=True))
    assert "?" not in LINES.for_goal(Goal.NEUTRAL_CLOSE, is_final_line=True)
    assert f.floor.current is not None and f.floor.current.is_final_line


def test_greeting_retried_once_when_nothing_heard() -> None:
    """Fails if a greeting lost to a TTS failure leaves the caller in silence instead of
    being replayed once, or if it is replayed more than once (owner, 2026-11-15)."""
    f = Floor(floor=FloorState(disclosure_heard=False))
    text = greeting(caller_file(RAHUL_SHARMA), callback=CallbackGreeting.NONE, language="en")
    hello = _only(f.say(FixedSpeech(text), goal=None, kind=UtteranceKind.GREETING), Speak)
    signal, commands = f.on(_ended(hello.utterance_id, _tts_failed()))
    retry = _only(commands, Speak)
    assert retry.content == FixedSpeech(text)
    assert retry.prefix is None
    assert isinstance(signal, UtteranceDone) and signal.retried_as == retry.utterance_id

    signal, commands = f.on(_ended(retry.utterance_id, _responder_failed()))
    assert [c for c in commands if isinstance(c, Speak)] == []


def test_queued_line_gets_its_id_at_once() -> None:
    """Fails if a queued line has no id until it plays, so the phase can't follow a closing
    line or an ask that had to wait."""
    from receptionist.core.call.floor import say_line

    f = Floor()
    f.say_directive()
    request = SpeechRequest(
        DirectiveSpeech(HOLD, is_final_line=False),
        UtteranceKind.DIRECTIVE,
        Goal.HOLD_FOR_OWNER,
        "cause",
    )
    floor, _, _, utterance_id, commands = say_line(
        f.floor, f.registry, f.ids, CALL_ID, request, LINES, TIMEOUTS
    )
    assert commands == ()
    assert utterance_id == "c1:u2"
    assert floor.queued is not None and floor.queued.intent.utterance_id == utterance_id


def test_queued_final_line_is_never_overwritten() -> None:
    """Fails if an ordinary line decided after the closing line replaces it in the queue, so
    the call never ends or ends without its closing line."""
    f = Floor()
    u1 = f.say_directive()
    close = directives.decline_politely()
    f.say(DirectiveSpeech(close, is_final_line=True), close.goal)
    assert f.say(DirectiveSpeech(PURPOSE, is_final_line=False)) == ()
    _, commands = f.on(_ended(u1, ev.Finished("May I ask what it's about?")))
    assert _only(commands, Speak).content == DirectiveSpeech(close, is_final_line=True)


# --- Disclosure (M8) and deadlines (D13, N5) --------------------------------------------


def test_disclosure_prefixed_until_heard() -> None:
    """Fails if a Responder line can play before the caller has heard the AI disclosure in
    full, or if the disclosure keeps being repeated once it was heard (M8)."""
    f = Floor(floor=FloorState(disclosure_heard=False))
    text = greeting(caller_file(RAHUL_SHARMA), callback=CallbackGreeting.NONE, language="en")
    commands = f.say(FixedSpeech(text), goal=None, kind=UtteranceKind.GREETING)
    hello = _only(commands, Speak)
    assert hello.prefix is None  # the greeting carries the disclosure itself

    f.on(ev.CallerSpeechStarted())
    f.on(_ended(hello.utterance_id, ev.Interrupted("")))
    f.on(ev.CallerSpeechEnded())
    second = _only(f.say(DirectiveSpeech(PURPOSE, is_final_line=False)), Speak)
    assert second.prefix == LINES.disclosure_sentence

    f.on(_ended(second.utterance_id, ev.Finished(LINES.disclosure_sentence + " What's it about?")))
    assert f.floor.disclosure_heard
    third = _only(f.say(DirectiveSpeech(PURPOSE, is_final_line=False)), Speak)
    assert third.prefix is None


def test_speak_deadline_keeps_what_was_heard() -> None:
    """Fails if a hung `speak()` holds the floor, if what was heard before the deadline is
    lost from the record or the disclosure, or if it counts toward the voice being gone
    (D13, N5)."""
    f = Floor(floor=FloorState(disclosure_heard=False))
    commands = f.say(DirectiveSpeech(PURPOSE, is_final_line=False))
    u1 = _only(commands, Speak).utterance_id
    deadline = _only(commands, StartTimer)
    assert deadline.timer is TimerName.UTTERANCE_DEADLINE

    assert f.on(ev.TimerFired(TimerName.UTTERANCE_DEADLINE, deadline.generation)) == (
        None,
        (StopSpeaking(u1),),
    )

    spoken = LINES.disclosure_sentence
    signal, _ = f.on(_ended(u1, ev.Interrupted(spoken)))
    assert isinstance(signal, UtteranceDone)
    assert signal.reason == ev.Failed(ev.TtsFailure(ev.TtsFailureKind.SPEAK_DEADLINE), spoken)
    assert f.floor.disclosure_heard
    assert f.floor.tts_failures_in_a_row == 0


def test_deadline_scales_with_content() -> None:
    """Fails if a Responder line gets the fixed-line deadline (cut off mid-reply) or a fixed
    line the long one (a hung line holds the floor longer than needed)."""
    responder = Floor().say(DirectiveSpeech(PURPOSE, is_final_line=False))
    fixed = Floor().say(FixedSpeech("Connecting you now."), goal=Goal.CONNECTING)
    assert _only(responder, StartTimer).seconds == 15.5
    assert _only(fixed, StartTimer).seconds == 10


# Fixed lines and their speech length on the pinned Cartesia voice (vfix2/vfix3 probes): the
# Hindi read-back measured 11.85 s and 12.41 s, the English one 10.97 s and 11.21 s.
HINDI_READBACK = (
    "Aasha तक आपका मैसेज पहुँचा देंगे: Caller Sunil wants to discuss flat rent with Aasha। "
    "आपका नंबर नौ आठ सात छह पाँच, शून्य शून्य शून्य चार चार है। सही है?"
)
ENGLISH_READBACK = (
    "I'll pass this on to Aasha: you called about Rahul will be late for dinner tonight. "
    "I have your number as nine nine nine zero zero, zero zero one zero one. Is that right?"
)


@pytest.mark.parametrize(
    ("text", "measured_seconds"), [(HINDI_READBACK, 12.41), (ENGLISH_READBACK, 11.21)]
)
def test_long_fixed_line_deadline_outlasts_its_speech(text: str, measured_seconds: float) -> None:
    """Fails if a long fixed line (the Hindi or English message read-back) gets a deadline
    shorter than its measured speech plus margin, so its last sentence ("सही है?") is cut and
    the line never counts as heard (owner ruling D4; Task 9 to vfix2 live Hindi calls); or one
    so long that a hung line holds the floor for more than twice its speech."""
    heard = Floor(floor=FloorState(disclosure_heard=True))
    seconds = _only(heard.say(FixedSpeech(text), goal=Goal.MESSAGE_SAVED), StartTimer).seconds
    assert measured_seconds * 1.3 <= seconds <= measured_seconds * 2


def test_hung_short_fixed_line_caught_at_the_minimum() -> None:
    """Fails if a short fixed line loses the minimum deadline, so a hung `speak()` on it holds
    the floor without a timer, or the deadline stops it later than the minimum."""
    f = Floor(floor=FloorState(disclosure_heard=True))
    commands = f.say(FixedSpeech("One moment."), goal=Goal.ACKNOWLEDGE)
    deadline = _only(commands, StartTimer)
    assert deadline.seconds == TIMEOUTS.fixed_line_min_deadline_seconds
    utterance_id = _only(commands, Speak).utterance_id
    assert f.on(ev.TimerFired(TimerName.UTTERANCE_DEADLINE, deadline.generation)) == (
        None,
        (StopSpeaking(utterance_id),),
    )


def test_fixed_line_deadline_rates_by_script() -> None:
    """Fails if Devanagari characters aren't charged at their own (slower) rate, the safety
    factor isn't applied, or the minimum doesn't hold below the scaled length."""
    timeouts = TimeoutConfig(
        fixed_line_latin_ms_per_character=10,
        fixed_line_devanagari_ms_per_character=100,
        fixed_line_deadline_safety_factor=2,
        fixed_line_min_deadline_seconds=0.001,
    )
    assert fixed_line_deadline_seconds("ab", None, timeouts) == pytest.approx(0.04)
    assert fixed_line_deadline_seconds("अब", None, timeouts) == pytest.approx(0.4)
    assert fixed_line_deadline_seconds("Hi आप", None, timeouts) == pytest.approx(2 * (0.03 + 0.2))
    floor = replace(timeouts, fixed_line_min_deadline_seconds=1)
    assert fixed_line_deadline_seconds("ab", None, floor) == 1


def test_fixed_line_deadline_counts_the_disclosure_prefix() -> None:
    """Fails if a long fixed line spoken with the disclosure prefix in front of it gets the
    deadline of the line alone, so the prefix eats the time the line's last sentence needs."""
    with_prefix = Floor(floor=FloorState(disclosure_heard=False))
    without = Floor(floor=FloorState(disclosure_heard=True))
    say = FixedSpeech(ENGLISH_READBACK)
    prefixed = with_prefix.say(say, goal=Goal.MESSAGE_SAVED)
    assert _only(prefixed, Speak).prefix == LINES.disclosure_sentence
    assert _only(prefixed, StartTimer).seconds == pytest.approx(
        fixed_line_deadline_seconds(ENGLISH_READBACK, LINES.disclosure_sentence, TIMEOUTS)
    )
    assert (
        _only(prefixed, StartTimer).seconds
        > _only(without.say(say, goal=Goal.MESSAGE_SAVED), StartTimer).seconds
    )


@pytest.mark.parametrize("language", ["en", "hi"])
def test_every_fixed_template_gets_the_scaled_deadline(language: str) -> None:
    """Fails if any fixed line, including a template that replaces a failed Responder line,
    skips the length-scaled deadline (owner ruling D4: every fixed line)."""
    lines = fixed_lines(language, OWNER)
    for goal in Goal:
        text = lines.for_goal(goal, is_final_line=False)
        f = Floor(floor=FloorState(disclosure_heard=True))
        seconds = _only(f.say(FixedSpeech(text), goal=goal), StartTimer).seconds
        assert seconds == fixed_line_deadline_seconds(text, None, TIMEOUTS), goal


# --- Timer registry ---------------------------------------------------------------------


def test_timer_registry_tracks_current_generation() -> None:
    """Fails if a cancelled timer still counts as current, or a restart reuses a generation,
    so a superseded fire is acted on."""
    registry, ids, first = start_timer({}, IdCounters(), TimerName.RING_RETRY, 3)
    registry, cancels = cancel_timer(registry, TimerName.RING_RETRY)
    assert cancels == (CancelTimer(TimerName.RING_RETRY),)
    assert cancel_timer(registry, TimerName.RING_RETRY) == (registry, ())
    registry, ids, second = start_timer(registry, ids, TimerName.RING_RETRY, 3)
    assert (first.generation, second.generation) == (1, 2)
    assert not is_current(registry, ev.TimerFired(TimerName.RING_RETRY, first.generation))
    assert is_current(registry, ev.TimerFired(TimerName.RING_RETRY, second.generation))


def test_ids_are_derived_per_family() -> None:
    """Fails if two utterances, rings or effects in one call share an id, or if ids aren't
    reproducible from the counters, so a replay would correlate results to the wrong work."""
    ids = IdCounters()
    ids, u1 = next_utterance_id(CALL_ID, ids)
    ids, u2 = next_utterance_id(CALL_ID, ids)
    ids, r1 = next_ring_id(CALL_ID, ids)
    ids, e1 = next_effect_id(CALL_ID, ids)
    assert (u1, u2, r1, e1) == ("c1:u1", "c1:u2", "c1:r1", "c1:e1")
    assert ids == IdCounters(utterance=2, ring=1, effect=1)


# --- Fixed lines and the greeting (§6.8) ------------------------------------------------

LANGUAGES = ("en", "hi")
ASK_GOALS = (Goal.LEARN_PURPOSE, Goal.LEARN_IDENTITY, Goal.DISAMBIGUATE_IDENTITY)


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.?!।])\s+", text.strip()) if s]


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_goal_has_a_template(language: str) -> None:
    """Fails if a goal has no fixed template, so a Responder failure on it can't be spoken."""
    lines = fixed_lines(language, OWNER)
    for goal in Goal:
        assert lines.for_goal(goal).strip(), goal


@pytest.mark.parametrize("language", LANGUAGES)
def test_ask_templates_end_with_question(language: str) -> None:
    """Fails if an ask template's last sentence isn't its question, so 'the question was
    delivered' can't be judged from the final sentence (M14)."""
    lines = fixed_lines(language, OWNER)
    for goal in ASK_GOALS:
        assert _sentences(lines.for_goal(goal))[-1].endswith("?"), goal


FINAL_LINE_GOALS = (
    Goal.TAKE_MESSAGE,
    Goal.DECLINE_POLITELY,
    Goal.GIVE_DELIVERY_INSTRUCTIONS,
    Goal.REJECT_BLOCKED,
    Goal.END_CALL,
)


@pytest.mark.parametrize("language", LANGUAGES)
def test_closing_templates_ask_nothing(language: str) -> None:
    """Fails if a goal that can end the call has a closing template ending in a question, so
    the caller is asked something just before the call ends."""
    lines = fixed_lines(language, OWNER)
    for goal in FINAL_LINE_GOALS:
        assert not lines.for_goal(goal, is_final_line=True).rstrip().endswith("?"), goal


def _greeting_variants() -> list[tuple[str, CallbackGreeting, str]]:
    """Every caller kind, callback variant (none, ring again, cut off) and language."""
    return [
        (who, callback, language)
        for who in ("contact", "unknown")
        for callback in CallbackGreeting
        for language in LANGUAGES
    ]


@pytest.mark.parametrize(("who", "callback", "language"), _greeting_variants())
def test_greeting_starts_with_disclosure(
    who: str, callback: CallbackGreeting, language: str
) -> None:
    """Fails if an opening question or handoff precedes the exact AI disclosure."""
    contact = RAHUL_SHARMA if who == "contact" else None
    text = greeting(caller_file(contact), callback, language)
    disclosure = fixed_lines(language, OWNER).disclosure_sentence
    assert text.startswith(disclosure)


@pytest.mark.parametrize(("who", "callback", "language"), _greeting_variants())
def test_greeting_never_states_availability(
    who: str, callback: CallbackGreeting, language: str
) -> None:
    """Fails if the greeting claims an outcome no decision produced, such as the owner being
    unavailable (A5)."""
    contact = RAHUL_SHARMA if who == "contact" else None
    text = greeting(caller_file(contact), callback, language).casefold()
    for phrase in (
        "can't take",
        "not available",
        "unavailable",
        "busy",
        "उपलब्ध नहीं",
        "व्यस्त",
        "बिज़ी",
    ):
        assert phrase not in text


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("en", "Sorry, something went wrong on my side. Please call again."),
        ("en-IN", "Sorry, something went wrong on my side. Please call again."),
        ("xx", "Sorry, something went wrong on my side. Please call again."),
        ("hi", "माफ़ कीजिए, मेरी तरफ़ से कुछ गड़बड़ हो गई। कृपया दोबारा कॉल करें।"),
    ],
)
def test_internal_error_line_needs_no_owner(language: str, expected: str) -> None:
    """Fails if the abort apology needs an owner profile (so an abort before the caller file
    would be silent), or an unknown language gets no line (N6a)."""
    assert internal_error_line(language) == expected
    assert internal_error_line("en") == GENERIC_INTERNAL_ERROR_EN


def test_fixed_lines_for_goal_fails_loudly_on_missing_template() -> None:
    """Fails if a FixedLines without a template for a goal returns an empty or wrong line
    instead of naming the goal."""
    partial = replace(LINES, templates={Goal.ACKNOWLEDGE: "Okay."})
    assert isinstance(partial, FixedLines)
    with pytest.raises(KeyError, match="end_call"):
        partial.for_goal(Goal.END_CALL)
