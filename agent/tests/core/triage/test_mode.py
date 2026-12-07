from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from receptionist.core.models import OwnerMode
from receptionist.core.triage.mode import NoStep, StepToBusy, SuggestDnd, effective_mode, mode_step
from receptionist.core.triage.types import ModeSource
from tests.core.factories import CONFIG, OWNER

AT = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)


def test_two_declines_in_ten_minutes_step_to_busy() -> None:
    """Fails if two explicit declines within 10 minutes don't step Normal to Busy for 2 hours
    (spec §7.5 owner declines)."""
    step = mode_step(OWNER, [AT - timedelta(minutes=9), AT], AT, CONFIG)
    assert step == StepToBusy(AT + timedelta(hours=2))


def test_declines_eleven_minutes_apart_dont_step() -> None:
    """Fails if declines outside the window count toward the step."""
    assert mode_step(OWNER, [AT - timedelta(minutes=11), AT], AT, CONFIG) == NoStep()
    assert mode_step(OWNER, [AT], AT, CONFIG) == NoStep()


def test_busy_suggests_dnd_never_steps() -> None:
    """Fails if the automatic step goes beyond Busy (spec: Busy to DND is only suggested)."""
    busy = replace(OWNER, mode=OwnerMode.BUSY)
    assert mode_step(busy, [AT - timedelta(minutes=1), AT], AT, CONFIG) == SuggestDnd()


def test_dnd_no_step() -> None:
    """Fails if declines in DND step or suggest anything."""
    dnd = replace(OWNER, mode=OwnerMode.DND)
    assert mode_step(dnd, [AT - timedelta(minutes=1), AT], AT, CONFIG) == NoStep()


def test_auto_busy_reverts_after_two_hours() -> None:
    """Fails if an automatic Busy doesn't read as Normal once it expires, mid-call too (no job
    is needed, Decision 7)."""
    auto = replace(
        OWNER,
        mode=OwnerMode.BUSY,
        mode_source=ModeSource.AUTO,
        mode_expires_at=AT + timedelta(hours=2),
    )
    assert effective_mode(auto, AT + timedelta(hours=1, minutes=59)) is OwnerMode.BUSY
    assert effective_mode(auto, AT + timedelta(hours=2)) is OwnerMode.NORMAL


def test_owner_busy_never_reverts() -> None:
    """Fails if a Busy the owner chose expires."""
    busy = replace(OWNER, mode=OwnerMode.BUSY)
    assert effective_mode(busy, AT + timedelta(days=3)) is OwnerMode.BUSY


def test_expired_auto_busy_counts_as_normal_for_step() -> None:
    """Fails if an expired automatic Busy suggests DND instead of stepping to Busy again."""
    expired = replace(OWNER, mode=OwnerMode.BUSY, mode_source=ModeSource.AUTO, mode_expires_at=AT)
    step = mode_step(expired, [AT - timedelta(minutes=2), AT], AT, CONFIG)
    assert step == StepToBusy(AT + timedelta(hours=2))


def test_auto_mode_needs_expiry() -> None:
    """Fails if an automatic mode can exist without an expiry, so it never reverts."""
    with pytest.raises(ValueError, match="mode_expires_at"):
        replace(OWNER, mode=OwnerMode.BUSY, mode_source=ModeSource.AUTO)
