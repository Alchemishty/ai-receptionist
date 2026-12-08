"""Hands each command of the call state machine to its executor (runtime design §5 rule 3).

`dispatch` is a plain function: it starts a task, queues a write or an effect, or changes a
timer, and returns. Nothing here waits; every result comes back to the call as an event.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from receptionist.brain.call.effects import EffectExecutor
from receptionist.brain.call.screening_runner import ScreeningRunner
from receptionist.brain.call.speech_supervisor import SpeechSupervisor
from receptionist.brain.call.write_queue import WriteQueue
from receptionist.brain.ports.call_runtime import Timers
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.commands import (
    CancelOwnerRing,
    CancelScreening,
    CancelTimer,
    Command,
    EnqueuePostCall,
    NotifyOwner,
    Persist,
    RingOwner,
    RunScreener,
    Speak,
    StartTimer,
    StopSpeaking,
)
from receptionist.core.call.state import CallState


@dataclass(frozen=True)
class Executors:
    speech: SpeechSupervisor
    screening: ScreeningRunner
    effects: EffectExecutor
    writes: WriteQueue
    timers: Timers


class CallView(Protocol):
    """What dispatch may read from the running call: the state after the transition that
    produced the command, what was said so far, and when a cause event was received."""

    @property
    def state(self) -> CallState: ...

    @property
    def transcript(self) -> Sequence[TranscriptLine]: ...

    def cause_at_seconds(self, event_id: str) -> float: ...


def dispatch(command: Command, executors: Executors, view: CallView) -> None:
    state = view.state
    phase = state.phase
    match command:
        case Speak(cause_event_id=cause_event_id):
            executors.speech.start(
                command,
                phase.caller_file,
                view.transcript,
                phase.language,
                view.cause_at_seconds(cause_event_id),
            )
        case StopSpeaking(utterance_id):
            executors.speech.stop(utterance_id)
        case RunScreener(turn_index, pending_confirmation):
            if phase.caller_file is None:
                raise ValueError(f"RunScreener for turn {turn_index} before the caller file")
            prior = phase.claims_history[-1].raw if phase.claims_history else None
            executors.screening.run(
                turn_index,
                view.transcript,
                phase.caller_file,
                pending_confirmation,
                prior,
                phase.conversation,
            )
        case CancelScreening(turn_index):
            executors.screening.cancel(turn_index)
        case RingOwner():
            executors.effects.ring(state.call_id, command)
        case CancelOwnerRing():
            executors.effects.cancel(state.call_id, command)
        case NotifyOwner():
            executors.effects.notify(state.call_id, command)
        case StartTimer(timer, seconds, generation):
            executors.timers.start(timer, seconds, generation)
        case CancelTimer(timer):
            executors.timers.cancel(timer)
        case Persist(EnqueuePostCall() as post_call):
            # Held back until the call's tasks are joined, then released last (D1).
            executors.writes.hold_final(post_call)
        case Persist(item):
            executors.writes.put(item)
