"""The abort path (runtime design §7.8): an impossible event ends the call with an apology.

It reads only what can't be in doubt (the ring, the line playing, the timer registry and the
language) and needs no owner profile, so it works even before the caller file arrives. The
call's end then reads the phase's ring, importance, message, last risk and flags, so an abort
while holding still notifies the owner (triage Task 8).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from receptionist.core.call.commands import (
    CancelOwnerRing,
    CancelTimer,
    Command,
    FixedSpeech,
    Speak,
    StopSpeaking,
)
from receptionist.core.call.events import CallerHungUp, Event, TimerFired, TimerName, UtteranceEnded
from receptionist.core.call.floor import fixed_speech_seconds
from receptionist.core.call.phase import PhaseOutput, end_call
from receptionist.core.call.state import (
    CallState,
    ClosingLine,
    HoldEnd,
    Phase,
    Speaker,
    UtteranceIntent,
    UtteranceKind,
    next_utterance_id,
)
from receptionist.core.call.timers import is_current, start_timer
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.greeting import error_disclosure, internal_error_line
from receptionist.core.models import EndedBy, Resolution


def abort(
    state: CallState, reason: str, timeouts: TimeoutConfig, cause_event_id: str
) -> tuple[CallState, tuple[Command, ...]]:
    """Stop what's playing, cancel timers and any ring, speak the fixed apology and bound it
    with `ABORT_DEADLINE`. `reason` is recorded by the `CallAborted` event in the log;
    `cause_event_id` is that event's id."""
    del reason  # kept in the event log; nothing here depends on it
    floor = state.floor
    phase = state.phase
    commands: list[Command] = []
    if floor.current is not None:
        commands.append(StopSpeaking(floor.current.utterance_id))
    commands.extend(CancelTimer(timer) for timer in sorted(state.timers))
    if phase.ring is not None and phase.ring.status != "cancelled":
        commands.append(CancelOwnerRing(phase.ring.ring_id))
    ids, apology_id = next_utterance_id(state.call_id, state.ids)
    text = internal_error_line(phase.language)
    owner = phase.caller_file.owner if phase.caller_file is not None else None
    prefix = None if floor.disclosure_heard else error_disclosure(owner, phase.language)
    disclosure_seconds = fixed_speech_seconds(prefix, timeouts) if prefix is not None else 0
    registry, ids, deadline = start_timer(
        {}, ids, TimerName.ABORT_DEADLINE, timeouts.abort_deadline_seconds + disclosure_seconds
    )
    commands += [Speak(apology_id, FixedSpeech(text), prefix, cause_event_id), deadline]
    apology = UtteranceIntent(apology_id, UtteranceKind.APOLOGY, None, True, None, fixed_text=text)
    floor = replace(
        floor,
        speaker=Speaker.AGENT,
        current=apology,
        queued=None,
        pending_retry=None,
        silence_armed=False,
    )
    ringing = phase.ring is not None and phase.ring.status != "cancelled"
    phase = replace(
        phase,
        phase=Phase.ABORTING,
        ring=None,
        hold_end=phase.hold_end or (HoldEnd.ERROR if ringing else None),
        resolution=Resolution.UNRESOLVED,  # an abort ends UNRESOLVED / ERROR (state-and-events)
        closing=ClosingLine(apology_id),
        closing_ended_by=EndedBy.ERROR,
    )
    aborted = replace(
        state, phase=phase, floor=floor, timers=registry, ids=ids, had_internal_error=True
    )
    return aborted, tuple(commands)


def aborting_on_event(
    state: CallState, event: Event, at: datetime, config: PolicyConfig
) -> tuple[CallState, tuple[Command, ...]]:
    """In `aborting`, the apology's end, a hang-up or `ABORT_DEADLINE` ends the call
    `UNRESOLVED` / `ERROR`. Every other event is a no-op."""
    closing = state.phase.closing
    match event:
        case UtteranceEnded() if closing is not None and event.utterance_id == closing.utterance_id:
            state = replace(state, floor=replace(state.floor, current=None))
        case CallerHungUp():
            pass
        case TimerFired(timer=TimerName.ABORT_DEADLINE) if is_current(state.timers, event):
            pass
        case _:
            return state, ()
    out = end_call(PhaseOutput(state), Resolution.UNRESOLVED, EndedBy.ERROR, at, config)
    return out.state, out.commands
