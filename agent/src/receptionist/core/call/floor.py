"""The floor reducer: who speaks, silence timers, speech failures and the disclosure (§6.5).

Pure. The floor never decides the business outcome: it reports what happened to each line
through a `FloorSignal`, and the phase reducer decides what that means. The floor owns the
`SILENCE_PROMPT`, `SILENCE_END` and `UTTERANCE_DEADLINE` timers; a `SILENCE_END` fire is left
to the phase, which ends the call for silence.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from receptionist.core.call.commands import (
    Command,
    DirectiveSpeech,
    FixedSpeech,
    Speak,
    SpeechContent,
    StopSpeaking,
)
from receptionist.core.call.events import (
    CallerSpeechEnded,
    CallerSpeechStarted,
    Event,
    Failed,
    Finished,
    Interrupted,
    ResponderFailure,
    ResponderStage,
    TimerFired,
    TimerName,
    TtsFailure,
    TtsFailureKind,
    UtteranceEnded,
    UtteranceEndReason,
)
from receptionist.core.call.state import (
    FloorState,
    IdCounters,
    ReservedLine,
    Speaker,
    SpeechRequest,
    UtteranceIntent,
    UtteranceKind,
    next_utterance_id,
)
from receptionist.core.call.timers import (
    TimerRegistry,
    cancel_timer,
    clear_fired,
    is_current,
    start_timer,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import FixedLines
from receptionist.core.greeting import PICKUP_HELLO
from receptionist.core.ids import CallId

__all__ = [
    "CallerTookFloor",
    "FloorSignal",
    "SpeechRequest",
    "UtteranceDone",
    "VoiceGone",
    "fixed_line_deadline_seconds",
    "floor_on_event",
    "floor_say",
    "say_line",
]

_SILENCE_TIMERS = (TimerName.SILENCE_PROMPT, TimerName.SILENCE_END)


# --- Signals to the phase ---------------------------------------------------------------


@dataclass(frozen=True)
class UtteranceDone:
    """An agent line is over. `reason` is the effective reason (a line stopped by its
    deadline reports `Failed(TtsFailure(speak_deadline))`); `retried_as` names the template
    retry that replaces it, if one was started."""

    intent: UtteranceIntent
    reason: UtteranceEndReason
    retried_as: str | None


@dataclass(frozen=True)
class CallerTookFloor:
    pass


@dataclass(frozen=True)
class VoiceGone:
    """Speech failed twice in a row with nothing played; the floor stops issuing speech."""


type FloorSignal = UtteranceDone | CallerTookFloor | VoiceGone


# --- One step of the reducer ------------------------------------------------------------


@dataclass(frozen=True)
class _Step:
    floor: FloorState
    registry: TimerRegistry
    ids: IdCounters
    commands: tuple[Command, ...] = ()

    def emit(self, *commands: Command) -> _Step:
        return replace(self, commands=self.commands + commands)


@dataclass(frozen=True)
class _Context:
    call_id: CallId
    lines: FixedLines
    timeouts: TimeoutConfig


def floor_on_event(
    floor: FloorState,
    registry: TimerRegistry,
    ids: IdCounters,
    call_id: CallId,
    event: Event,
    lines: FixedLines,
    timeouts: TimeoutConfig,
) -> tuple[FloorState, TimerRegistry, IdCounters, FloorSignal | None, tuple[Command, ...]]:
    """Apply one event to the floor. Events the floor doesn't own leave it unchanged."""
    step = _Step(floor, registry, ids)
    context = _Context(call_id, lines, timeouts)
    signal: FloorSignal | None = None
    match event:
        case CallerSpeechStarted():
            step, signal = _on_speech_started(step), CallerTookFloor()
        case CallerSpeechEnded():
            step = _on_speech_ended(step, context)
        case UtteranceEnded():
            step, signal = _on_utterance_ended(step, event, context)
        case TimerFired():
            step = _on_timer(step, event, context)
        case _:
            pass
    return step.floor, step.registry, step.ids, signal, step.commands


def floor_say(
    floor: FloorState,
    registry: TimerRegistry,
    ids: IdCounters,
    call_id: CallId,
    request: SpeechRequest,
    lines: FixedLines,
    timeouts: TimeoutConfig,
) -> tuple[FloorState, TimerRegistry, IdCounters, tuple[Command, ...]]:
    """Speak `request` now, or queue it while an agent line is playing, a retry is waiting or
    the caller is talking: the floor never starts a line over the caller (owner,
    2026-11-15). Once the voice is gone, nothing is spoken."""
    floor, registry, ids, _, commands = say_line(
        floor, registry, ids, call_id, request, lines, timeouts
    )
    return floor, registry, ids, commands


def say_line(
    floor: FloorState,
    registry: TimerRegistry,
    ids: IdCounters,
    call_id: CallId,
    request: SpeechRequest,
    lines: FixedLines,
    timeouts: TimeoutConfig,
) -> tuple[FloorState, TimerRegistry, IdCounters, str | None, tuple[Command, ...]]:
    """`floor_say`, also returning the line's utterance id. A queued line gets its id now,
    so the phase can follow it (a closing line, an ask). The id is None when nothing will
    be spoken: the voice is gone, or the request is an ordinary line arriving after a queued
    final line (the call is ending, so the final line is never overwritten)."""
    step = _Step(floor, registry, ids)
    context = _Context(call_id, lines, timeouts)
    if _voice_gone(floor, timeouts):
        return floor, registry, ids, None, ()
    is_busy = (
        floor.current is not None
        or floor.pending_retry is not None
        or floor.speaker is Speaker.CALLER
    )
    if not is_busy:
        step, utterance_id = _speak(step, request, context)
        return step.floor, step.registry, step.ids, utterance_id, step.commands
    queued = floor.queued
    if queued is not None and queued.intent.is_final_line and not request.ends_call:
        return floor, registry, ids, None, ()
    step, intent = _reserve(step, request, context)
    step = replace(step, floor=replace(step.floor, queued=ReservedLine(intent, request)))
    return step.floor, step.registry, step.ids, intent.utterance_id, step.commands


# --- Event handlers ---------------------------------------------------------------------


def _on_speech_started(step: _Step) -> _Step:
    step = _cancel_silence(step)
    current = step.floor.current
    # Startup echo can trip VAD before browser AEC adapts. Protect the greeting
    # from wordless onset; any committed caller words still stop it in the phase.
    if current is not None and current.kind is not UtteranceKind.GREETING:
        step = step.emit(StopSpeaking(current.utterance_id))
    return replace(step, floor=replace(step.floor, speaker=Speaker.CALLER))


def _on_speech_ended(step: _Step, context: _Context) -> _Step:
    floor = step.floor
    speaker = Speaker.AGENT if floor.current is not None else Speaker.IDLE
    step = replace(step, floor=replace(floor, speaker=speaker))
    if floor.current is not None:
        return step
    step, played = _play_next(step, context)
    return step if played else _start_silence(step, context.timeouts)


def _on_timer(step: _Step, fired: TimerFired, context: _Context) -> _Step:
    if not is_current(step.registry, fired):
        return step
    floor = step.floor
    match fired.timer:
        case TimerName.UTTERANCE_DEADLINE:
            step = replace(step, registry=clear_fired(step.registry, fired))
            if floor.current is None:
                return step
            expired = replace(floor.current, deadline_expired=True)
            step = replace(step, floor=replace(floor, current=expired))
            return step.emit(StopSpeaking(expired.utterance_id))
        case TimerName.SILENCE_PROMPT if floor.silence_armed:
            step = replace(step, registry=clear_fired(step.registry, fired))
            if floor.current is not None:
                return step
            prompt = SpeechRequest(
                FixedSpeech(context.lines.for_goal(Goal.HANDLE_SILENCE)),
                UtteranceKind.SILENCE_PROMPT,
                Goal.HANDLE_SILENCE,
                fired.event_id,
            )
            step, _ = _speak(step, prompt, context)
            return step
        case _:
            return step  # SILENCE_END and the phase's timers are the phase's to act on


def _on_utterance_ended(
    step: _Step, ended: UtteranceEnded, context: _Context
) -> tuple[_Step, FloorSignal | None]:
    intent = step.floor.current
    if intent is None or intent.utterance_id != ended.utterance_id:
        return step, None  # stale: a result for a line that is no longer on the floor
    reason = _effective_reason(intent, ended.reason)
    registry, cancels = cancel_timer(step.registry, TimerName.UTTERANCE_DEADLINE)
    floor = step.floor
    disclosure = intent.disclosure_sentence or context.lines.disclosure_sentence
    heard = floor.disclosure_heard or _contains(reason.spoken_text, disclosure)
    speaker = Speaker.CALLER if floor.speaker is Speaker.CALLER else Speaker.IDLE
    floor = replace(floor, current=None, speaker=speaker, disclosure_heard=heard)
    step = replace(step, floor=floor, registry=registry).emit(*cancels)

    match reason:
        case Failed(cause=TtsFailure(), spoken_text=""):
            tts_failures = floor.tts_failures_in_a_row + 1
            step = replace(step, floor=replace(floor, tts_failures_in_a_row=tts_failures))
            if tts_failures >= context.timeouts.tts_failures_before_voice_gone:
                cleared = replace(step.floor, queued=None, pending_retry=None)
                return replace(step, floor=cleared), VoiceGone()
            return _retry_or_done(step, intent, reason, ended.event_id, context)
        case Failed(cause=ResponderFailure(), spoken_text=text) if (
            not text or text.strip() == disclosure
        ):
            # The pickup may defer disclosure to this line; disclosure alone isn't a reply.
            step = _count_responder_failure(step)
            return _retry_or_done(step, intent, reason, ended.event_id, context)
        case Failed(cause=ResponderFailure(stage=ResponderStage.FIRST_TOKEN)):
            # Only the filler (or the disclosure prefix) can have played before the first
            # token: none of the reply was heard, so the template follows (owner, 2026-11-15).
            step = _count_responder_failure(step)
            return _retry_or_done(step, intent, reason, ended.event_id, context)
        case Failed(cause=ResponderFailure()):
            step = _after_line(_count_responder_failure(step), intent, context, starts_silence=True)
        case Failed():
            step = _after_line(step, intent, context, starts_silence=True)
        case Finished():
            step = replace(step, floor=replace(step.floor, tts_failures_in_a_row=0))
            step = _after_line(step, intent, context, starts_silence=True)
        case Interrupted():
            if reason.spoken_text:
                step = replace(step, floor=replace(step.floor, tts_failures_in_a_row=0))
            # Restarts silence only if the caller's speech already ended; `_after_line`
            # skips it while the caller is still talking.
            step = _after_line(step, intent, context, starts_silence=True)
    return step, UtteranceDone(intent, reason, None)


# --- Helpers ----------------------------------------------------------------------------


def _effective_reason(intent: UtteranceIntent, reason: UtteranceEndReason) -> UtteranceEndReason:
    """A line stopped by its deadline is a speak-deadline failure; what was heard is kept."""
    if intent.deadline_expired and isinstance(reason, Interrupted):
        return Failed(
            TtsFailure(TtsFailureKind.SPEAK_DEADLINE),
            reason.spoken_text,
            reason.final_sentence_played,
        )
    return reason


def _count_responder_failure(step: _Step) -> _Step:
    failures = step.floor.responder_failures + 1
    return replace(step, floor=replace(step.floor, responder_failures=failures))


def _retry_or_done(
    step: _Step,
    intent: UtteranceIntent,
    reason: UtteranceEndReason,
    cause_event_id: str,
    context: _Context,
) -> tuple[_Step, FloorSignal]:
    """Nothing of the line was heard (a first-token failure may have played the filler):
    speak the same goal's fixed template (its closing variant for a
    final line). After a Responder failure that's every time, unless the failed line was
    itself a retry; the circuit breaker bounds it (owner, 2026-11-15). After a TTS failure
    it's once per goal per call. A greeting replays its own text, once. While the caller is
    talking, the retry waits, but its id is reported now so the phase can follow a closing
    line through it."""
    floor = step.floor
    goal = intent.goal
    request: SpeechRequest | None = None
    responder_failed = isinstance(reason, Failed) and isinstance(reason.cause, ResponderFailure)
    if intent.kind is UtteranceKind.GREETING and intent.fixed_text and not floor.greeting_retried:
        floor = replace(floor, greeting_retried=True)
        request = SpeechRequest(FixedSpeech(intent.fixed_text), intent.kind, None, cause_event_id)
    elif goal is not None and (
        (responder_failed and intent.retried_from is None) or goal not in floor.retried_goals
    ):
        floor = replace(floor, retried_goals=floor.retried_goals | {goal})
        template = context.lines.for_goal(goal, is_final_line=intent.is_final_line)
        request = SpeechRequest(FixedSpeech(template), intent.kind, goal, cause_event_id)
    if request is None or _voice_gone(floor, context.timeouts):
        step = _after_line(step, intent, context, starts_silence=True)
        return step, UtteranceDone(intent, reason, None)
    step, retry = _reserve(
        replace(step, floor=floor),
        request,
        context,
        retried_from=intent.utterance_id,
        is_final_line=intent.is_final_line,
    )
    if step.floor.speaker is Speaker.CALLER:
        waiting = replace(step.floor, pending_retry=ReservedLine(retry, request))
        step = replace(step, floor=waiting)
    else:
        step = _play(step, retry, request, context)
    return step, UtteranceDone(intent, reason, retry.utterance_id)


def _after_line(
    step: _Step, intent: UtteranceIntent, context: _Context, starts_silence: bool
) -> _Step:
    """After a line: play the next waiting line unless the caller is talking; otherwise
    restart the silence timers (not after the silence prompt itself, which keeps
    SILENCE_END running)."""
    if step.floor.speaker is Speaker.CALLER:
        return step
    step, played = _play_next(step, context)
    if not played and starts_silence and intent.kind is not UtteranceKind.SILENCE_PROMPT:
        return _start_silence(step, context.timeouts)
    return step


def _play_next(step: _Step, context: _Context) -> tuple[_Step, bool]:
    """Play the waiting retry, else the queued line. Returns whether a line started."""
    floor = step.floor
    if floor.pending_retry is not None:
        retry = floor.pending_retry
        step = replace(step, floor=replace(floor, pending_retry=None))
        return _play(step, retry.intent, retry.request, context), True
    if floor.queued is not None and not _voice_gone(floor, context.timeouts):
        queued = floor.queued
        step = replace(step, floor=replace(floor, queued=None))
        return _play(step, queued.intent, queued.request, context), True
    return step, False


def _speak(
    step: _Step,
    request: SpeechRequest,
    context: _Context,
    retried_from: str | None = None,
    is_final_line: bool | None = None,
) -> tuple[_Step, str | None]:
    """Issue one utterance now. Returns its id, or None if the voice is gone."""
    if _voice_gone(step.floor, context.timeouts):
        return step, None
    step, intent = _reserve(step, request, context, retried_from, is_final_line)
    return _play(step, intent, request, context), intent.utterance_id


def _reserve(
    step: _Step,
    request: SpeechRequest,
    context: _Context,
    retried_from: str | None = None,
    is_final_line: bool | None = None,
) -> tuple[_Step, UtteranceIntent]:
    """Allocate the utterance id and intent, without speaking yet."""
    ids, utterance_id = next_utterance_id(context.call_id, step.ids)
    content = request.content
    intent = UtteranceIntent(
        utterance_id,
        request.kind,
        request.goal,
        is_final_line if is_final_line is not None else request.ends_call,
        retried_from,
        fixed_text=content.text if isinstance(content, FixedSpeech) else None,
    )
    return replace(step, ids=ids), intent


def _play(step: _Step, intent: UtteranceIntent, request: SpeechRequest, context: _Context) -> _Step:
    """Put a reserved utterance on the floor: `Speak` plus its deadline timer."""
    floor = step.floor
    timeouts = context.timeouts
    content = request.content
    if (
        isinstance(content, DirectiveSpeech)
        and floor.responder_failures >= timeouts.responder_failures_before_templates
    ):
        goal = content.directive.goal
        content = FixedSpeech(context.lines.for_goal(goal, is_final_line=intent.is_final_line))
    if request.kind is not UtteranceKind.SILENCE_PROMPT:
        step = _cancel_silence(step)
    disclosure = context.lines.disclosure_sentence
    has_disclosure = isinstance(content, FixedSpeech) and _contains(content.text, disclosure)
    is_pickup = (
        request.kind is UtteranceKind.GREETING
        and isinstance(content, FixedSpeech)
        and content.text == PICKUP_HELLO
    )
    needs_prefix = not floor.disclosure_heard and not has_disclosure and not is_pickup
    prefix = disclosure if needs_prefix else None
    if has_disclosure or needs_prefix:
        intent = replace(intent, disclosure_sentence=disclosure)
    registry, ids, deadline = start_timer(
        step.registry,
        step.ids,
        TimerName.UTTERANCE_DEADLINE,
        _deadline_seconds(content, prefix, timeouts),
    )
    step = replace(
        step,
        floor=replace(step.floor, current=intent, speaker=Speaker.AGENT),
        registry=registry,
        ids=ids,
    )
    speak = Speak(intent.utterance_id, content, prefix, request.cause_event_id)
    return step.emit(speak, deadline)


def _voice_gone(floor: FloorState, timeouts: TimeoutConfig) -> bool:
    return floor.tts_failures_in_a_row >= timeouts.tts_failures_before_voice_gone


def _deadline_seconds(content: SpeechContent, prefix: str | None, timeouts: TimeoutConfig) -> float:
    if isinstance(content, DirectiveSpeech):  # unchanged by D4: first token + stream + margin
        return (
            timeouts.responder_first_token_deadline_ms / 1000
            + timeouts.responder_stream_seconds
            + timeouts.utterance_deadline_margin_seconds
        )
    return fixed_line_deadline_seconds(content.text, prefix, timeouts)


def fixed_line_deadline_seconds(text: str, prefix: str | None, timeouts: TimeoutConfig) -> float:
    """How long a fixed line (and the disclosure prefix spoken before it) may take before the
    floor stops it (owner ruling D4): each character at its script's measured speech rate,
    times the safety factor, never below the minimum that catches a hung line."""
    spoken = f"{prefix} {text}" if prefix else text
    return max(timeouts.fixed_line_min_deadline_seconds, fixed_speech_seconds(spoken, timeouts))


def fixed_speech_seconds(text: str, timeouts: TimeoutConfig) -> float:
    """Estimate playout time using the configured rates and safety factor."""
    devanagari = sum(1 for character in text if "\u0900" <= character <= "\u097f")
    speech_ms = (
        devanagari * timeouts.fixed_line_devanagari_ms_per_character
        + (len(text) - devanagari) * timeouts.fixed_line_latin_ms_per_character
    )
    return speech_ms / 1000 * timeouts.fixed_line_deadline_safety_factor


def _start_silence(step: _Step, timeouts: TimeoutConfig) -> _Step:
    if not step.floor.silence_armed:
        return step
    registry, ids, prompt = start_timer(
        step.registry, step.ids, TimerName.SILENCE_PROMPT, timeouts.silence_prompt_seconds
    )
    registry, ids, end = start_timer(
        registry, ids, TimerName.SILENCE_END, timeouts.silence_end_seconds
    )
    return replace(step, registry=registry, ids=ids).emit(prompt, end)


def _cancel_silence(step: _Step) -> _Step:
    registry = step.registry
    cancels: tuple[Command, ...] = ()
    for timer in _SILENCE_TIMERS:
        registry, cancelled = cancel_timer(registry, timer)
        cancels += cancelled
    return replace(step, registry=registry).emit(*cancels)


def _contains(spoken_text: str, sentence: str) -> bool:
    """Whether `sentence` was heard in full; case and spacing don't matter."""

    def normalised(text: str) -> str:
        return " ".join(text.split()).casefold()

    return normalised(sentence) in normalised(spoken_text)
