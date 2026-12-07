"""The owner's effective mode and the automatic mode step after declines (spec §7.5). Pure."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from receptionist.core.config import PolicyConfig
from receptionist.core.models import OwnerMode, OwnerProfile
from receptionist.core.triage.types import ModeSource


def effective_mode(owner: OwnerProfile, at: datetime) -> OwnerMode:
    """An automatic mode past its expiry reads as Normal, mid-call too (Decision 7)."""
    expires_at = owner.mode_expires_at
    if owner.mode_source is ModeSource.AUTO and expires_at is not None and at >= expires_at:
        return OwnerMode.NORMAL
    return owner.mode


@dataclass(frozen=True)
class StepToBusy:
    expires_at: datetime


@dataclass(frozen=True)
class SuggestDnd:
    """Busy already: suggest DND to the owner; never step to it automatically."""


@dataclass(frozen=True)
class NoStep:
    pass


type ModeStep = StepToBusy | SuggestDnd | NoStep


def mode_step(
    owner: OwnerProfile, decline_times: Sequence[datetime], at: datetime, config: PolicyConfig
) -> ModeStep:
    """`decline_times` include this decline; only those within the window before `at`
    count. Handoff timeouts are never declines."""
    window = timedelta(minutes=config.decline_window_minutes)
    recent = [t for t in decline_times if at - window <= t <= at]
    if len(recent) < config.declines_to_step_mode:
        return NoStep()
    match effective_mode(owner, at):
        case OwnerMode.NORMAL:
            return StepToBusy(at + timedelta(hours=config.auto_mode_hours))
        case OwnerMode.BUSY:
            return SuggestDnd()
        case OwnerMode.DND:
            return NoStep()
