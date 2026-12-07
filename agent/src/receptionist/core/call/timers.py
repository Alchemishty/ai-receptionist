"""The call's timer registry, shared by floor and phase: active timer → current generation.

A fire is acted on only if its generation is the registry's current one, so a fire from a
cancelled or restarted timer is a no-op.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from receptionist.core.call.commands import CancelTimer, StartTimer
from receptionist.core.call.events import TimerFired, TimerName
from receptionist.core.call.state import IdCounters

type TimerRegistry = Mapping[TimerName, int]


def start_timer(
    registry: TimerRegistry, ids: IdCounters, timer: TimerName, seconds: float
) -> tuple[TimerRegistry, IdCounters, StartTimer]:
    """Start (or restart) a timer under a new generation."""
    generation = ids.timer_generation + 1
    return (
        {**registry, timer: generation},
        replace(ids, timer_generation=generation),
        StartTimer(timer, seconds, generation),
    )


def cancel_timer(
    registry: TimerRegistry, timer: TimerName
) -> tuple[TimerRegistry, tuple[CancelTimer, ...]]:
    """Cancel a timer if it's active; cancelling an inactive timer emits nothing."""
    if timer not in registry:
        return registry, ()
    return {name: g for name, g in registry.items() if name is not timer}, (CancelTimer(timer),)


def is_current(registry: TimerRegistry, fired: TimerFired) -> bool:
    return registry.get(fired.timer) == fired.generation


def clear_fired(registry: TimerRegistry, fired: TimerFired) -> TimerRegistry:
    """Drop a timer that has fired (and was current); it is no longer active."""
    return {name: g for name, g in registry.items() if name is not fired.timer}
