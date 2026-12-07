import pytest

from receptionist.core.models import OwnerMode
from receptionist.core.triage.routing import route
from receptionist.core.triage.types import Route
from tests.core.factories import CONFIG


@pytest.mark.parametrize(
    "mode,threshold", [(OwnerMode.NORMAL, 0.50), (OwnerMode.BUSY, 0.75), (OwnerMode.DND, 0.90)]
)
def test_ring_and_message_boundaries(mode: OwnerMode, threshold: float) -> None:
    """Fails if a boundary rings below its mode threshold or declines a useful message."""
    assert route(threshold, mode, False, False, CONFIG) is Route.RING
    assert route(threshold - 0.00001, mode, False, False, CONFIG) is Route.MESSAGE
    assert route(0.20, mode, False, False, CONFIG) is Route.MESSAGE
    assert route(0.19999, mode, False, False, CONFIG) is Route.DECLINE
    assert route(0, mode, False, False, CONFIG) is Route.DECLINE


def test_owner_decline_hold_caps_ring_unless_concrete_emergency() -> None:
    """Fails if a declined caller rings immediately again without a concrete emergency."""
    assert route(0.95, OwnerMode.NORMAL, True, False, CONFIG) is Route.MESSAGE
    assert route(0.95, OwnerMode.NORMAL, True, True, CONFIG) is Route.RING
