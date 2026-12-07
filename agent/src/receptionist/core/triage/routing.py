"""Triage stage 3: route by importance and mode (spec §7.5). Pure."""

from __future__ import annotations

from receptionist.core.config import PolicyConfig
from receptionist.core.models import OwnerMode
from receptionist.core.triage.types import Route


def _thresholds(mode: OwnerMode, config: PolicyConfig) -> float:
    match mode:
        case OwnerMode.NORMAL:
            return config.ring_min_normal
        case OwnerMode.BUSY:
            return config.ring_min_busy
        case OwnerMode.DND:
            return config.ring_min_dnd


def route(
    score: float,
    mode: OwnerMode,
    decline_hold_active: bool,
    emergency: bool,
    config: PolicyConfig,
) -> Route:
    """Select Ring, Message or Decline from attention and the owner's mode.

    An explicit decline hold caps Ring at Message except for concrete danger.
    """
    ring_min = _thresholds(mode, config)
    if score >= ring_min:
        return Route.MESSAGE if decline_hold_active and not emergency else Route.RING
    return Route.MESSAGE if score >= config.message_min else Route.DECLINE
