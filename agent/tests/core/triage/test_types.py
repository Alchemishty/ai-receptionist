from receptionist.core.config import PolicyConfig
from receptionist.core.triage.types import EmergencySeverity, Route


def test_owner_agreed_default_score_contributions() -> None:
    """Fails if defaults drift from the numerical draft labelled by the owner."""
    config = PolicyConfig("scoring-2")
    assert (config.vip_start, config.approved_start, config.named_unknown_start) == (
        0.80,
        0.60,
        0.30,
    )
    assert (config.anonymous_reason_start, config.act_now_points) == (0.20, 0.45)
    assert (config.concrete_emergency_points, config.unsolicited_sales_penalty) == (0.95, 0.80)
    assert (config.ring_min_normal, config.ring_min_busy, config.ring_min_dnd) == (0.50, 0.75, 0.90)


def test_severity_and_action_vocabulary_are_explicit() -> None:
    """Fails if severity is confused with confidence or an outcome loses a distinct value."""
    assert list(EmergencySeverity) == [
        EmergencySeverity.NONE,
        EmergencySeverity.CLAIMED,
        EmergencySeverity.CRITICAL,
        EmergencySeverity.EXTREME,
    ]
    assert {Route.RING, Route.MESSAGE, Route.HANDLE, Route.DECLINE} <= set(Route)
