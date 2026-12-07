"""Attention changes are recomputed before the ring gate, with explicit contributions."""

from dataclasses import replace

import pytest

from receptionist.core.models import OwnerMode
from receptionist.core.policy import decide
from tests.core.factories import CONFIG
from tests.core.test_scored_routing import input_for


def test_score_replaces_previous_importance_before_gate() -> None:
    """Fails if the old monotonic-importance policy keeps a corrected emergency at 100."""
    emergency = input_for("saved", "critical", OwnerMode.DND)
    high = decide(emergency, CONFIG).importance
    routine = input_for("saved", "routine", OwnerMode.DND)
    result = decide(replace(routine, importance=high), CONFIG)
    assert result.importance is not None and result.importance.score == 0.60


@pytest.mark.parametrize("context", ["saved", "vip", "unknown"])
def test_non_concrete_requests_cannot_ring_dnd(context: str) -> None:
    """Fails if enough ordinary contributions accidentally pass DND's emergency gate."""
    result = decide(input_for(context, "now", OwnerMode.DND), CONFIG)
    assert result.importance is not None and result.importance.score <= 0.89
