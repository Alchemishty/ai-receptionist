"""`transition(state, event) -> (state, commands)`: the call's one public reducer (§6.1).

In a fixed order: the floor handles the event (and may signal the phase), the phase reducer
decides, then the floor turns the phase's speech requests into speech commands. Output order
is the same: floor, phase, speech; `Persist(EnqueuePostCall())` always comes last.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Literal

from receptionist.core.call.abort import abort, aborting_on_event
from receptionist.core.call.commands import (
    Command,
    EnqueuePostCall,
    Persist,
    Speak,
    StartTimer,
    StopSpeaking,
)
from receptionist.core.call.events import (
    CallAborted,
    CallerFileReady,
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
    Event,
    OwnerAnswered,
    OwnerDeclined,
    OwnerNotified,
    OwnerNotifyFailed,
    OwnerRingCancelled,
    OwnerRingFailed,
    OwnerRung,
    TimerFired,
    UtteranceEnded,
)
from receptionist.core.call.floor import floor_on_event, say_line
from receptionist.core.call.phase import PhaseOutput, end_call, note_spoken, phase_on_event
from receptionist.core.call.state import CallState, Phase
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.fixed_lines import FixedLines, fixed_lines

type Verdict = Literal["legal", "noop", "illegal"]

_CALLER_SPEECH = (CallerSpeechStarted, CallerSpeechEnded, CallerTurnFinal)
_RING_RESULTS = (
    OwnerAnswered,
    OwnerDeclined,
    OwnerRung,
    OwnerRingFailed,
    OwnerRingCancelled,
    OwnerNotified,
    OwnerNotifyFailed,
)
_CLOSING_PHASES = (Phase.ENDING, Phase.CONNECTING)


class IllegalTransition(Exception):
    """An event that can't happen in this phase. In a live call the actor aborts the call."""

    def __init__(self, phase: Phase, event_type: str) -> None:
        super().__init__(f"event {event_type} is not valid in call phase {phase.value}")
        self.phase = phase
        self.event_type = event_type


def classify(phase: Phase, event: Event) -> Verdict:
    """The transition table: whether an event is handled, a no-op, or impossible here.

    Results (speech, screening, owner, effects, timers) are impossible before the caller file,
    because no command has been issued yet. A second caller file is impossible anywhere.
    """
    if phase in (Phase.ENDED, Phase.REJECTED):
        return "noop"
    if phase is Phase.ABORTING:
        # Everything but the apology's end, a hang-up and the deadline is a no-op (§7.8).
        return "legal" if isinstance(event, UtteranceEnded | CallerHungUp | TimerFired) else "noop"
    if isinstance(event, CallAborted):
        return "legal"
    if isinstance(event, CallerFileReady):
        return "legal" if phase is Phase.RINGING else "illegal"
    if phase is Phase.RINGING:
        if isinstance(event, CallerHungUp):
            return "legal"
        return "noop" if isinstance(event, _CALLER_SPEECH) else "illegal"
    if isinstance(event, _RING_RESULTS):
        # Only a hold has a ring; elsewhere an owner or effect result is a late no-op.
        return "legal" if phase is Phase.HOLDING else "noop"
    if isinstance(event, CallerTurnFinal) and phase in _CLOSING_PHASES:
        return "noop"  # the closing line plays out; no reply (owner, 2026-11-15)
    return "legal"


def transition(
    state: CallState, event: Event, config: PolicyConfig, timeouts: TimeoutConfig
) -> tuple[CallState, tuple[Command, ...]]:
    """Apply one stamped event. Raises `IllegalTransition` for an impossible event and
    `ValueError` if the actor didn't stamp `occurred_at`."""
    at = event.occurred_at
    if at is None:
        raise ValueError(
            f"{type(event).__name__} has no occurred_at: the call actor stamps every event"
        )
    verdict = classify(state.phase.phase, event)
    if verdict == "illegal":
        raise IllegalTransition(state.phase.phase, type(event).__name__)
    if verdict == "noop" and not (
        state.phase.phase is Phase.ENDING
        and state.phase.soft_closing
        and isinstance(event, CallerTurnFinal)
    ):
        return state, ()
    if isinstance(event, CallAborted):
        return abort(state, event.reason, timeouts, cause_event_id=event.event_id)
    if state.phase.phase is Phase.ABORTING:
        return aborting_on_event(state, event, at, config)

    # 1. The floor (not before the caller file: no line can exist yet).
    lines = _lines(state)
    floor_commands: tuple[Command, ...] = ()
    signal = None
    if lines is not None:
        floor, timers, ids, signal, floor_commands = floor_on_event(
            state.floor, state.timers, state.ids, state.call_id, event, lines, timeouts
        )
        state = replace(state, floor=floor, timers=timers, ids=ids)

    # 2. The phase.
    out = phase_on_event(state, event, signal, lines, config, timeouts, at)

    # 3. The floor speaks what the phase asked for.
    out, speech_commands = _say_all(out, timeouts, at, config)

    if out.state.phase.phase is Phase.ENDED:
        floor_commands, out = _drop_floor_starts(floor_commands, out)
    commands = floor_commands + out.commands + speech_commands
    return out.state, _post_call_last(commands)


def _lines(state: CallState) -> FixedLines | None:
    caller_file = state.phase.caller_file
    return None if caller_file is None else fixed_lines(state.phase.language, caller_file.owner)


def _say_all(
    out: PhaseOutput, timeouts: TimeoutConfig, at: datetime, config: PolicyConfig
) -> tuple[PhaseOutput, tuple[Command, ...]]:
    requests, out = out.requests, replace(out, requests=())
    state = out.state
    lines = _lines(state)
    commands: tuple[Command, ...] = ()
    for request in requests:
        if lines is None:
            raise ValueError("a line was asked for before the caller file arrived")
        queued_before = state.floor.queued
        floor, timers, ids, utterance_id, spoken = say_line(
            state.floor, state.timers, state.ids, state.call_id, request, lines, timeouts
        )
        state = replace(state, floor=floor, timers=timers, ids=ids)
        commands += spoken
        if utterance_id is None:
            if request.ends_call:
                out = replace(out, state=state)
                return _end_without_line(out, commands, at, config)
            continue
        replaced = None
        if queued_before is not None and queued_before.intent.utterance_id != utterance_id:
            replaced = queued_before.intent.utterance_id if floor.queued is not None else None
        state = note_spoken(state, request, utterance_id, replaced)
    return replace(out, state=state), commands


def _end_without_line(
    out: PhaseOutput, commands: tuple[Command, ...], at: datetime, config: PolicyConfig
) -> tuple[PhaseOutput, tuple[Command, ...]]:
    """The voice is gone, so the closing line can't be spoken: end now as decided (owner,
    2026-11-15)."""
    phase = out.state.phase
    if phase.resolution is None:
        raise ValueError(f"a closing line was asked for in {phase.phase.value} with no resolution")
    ended = end_call(
        replace(out, commands=()), phase.resolution, phase.closing_ended_by, at, config
    )
    return replace(ended, commands=out.commands), commands + ended.commands


def _drop_floor_starts(
    floor_commands: tuple[Command, ...], out: PhaseOutput
) -> tuple[tuple[Command, ...], PhaseOutput]:
    """An ending transition never starts a timer or a line from step 1 (design §6.1)."""
    dropped = {c.utterance_id for c in floor_commands if isinstance(c, Speak)}
    kept = tuple(c for c in floor_commands if not isinstance(c, StartTimer | Speak))
    phase_commands = tuple(
        c for c in out.commands if not (isinstance(c, StopSpeaking) and c.utterance_id in dropped)
    )
    return kept, replace(out, commands=phase_commands)


def _post_call_last(commands: tuple[Command, ...]) -> tuple[Command, ...]:
    post_call = Persist(EnqueuePostCall())
    if post_call not in commands:
        return commands
    return (*(c for c in commands if c != post_call), post_call)
