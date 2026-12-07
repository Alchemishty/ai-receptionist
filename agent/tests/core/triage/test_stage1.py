"""Explicit caller blocks are the only decision before scoring."""

from dataclasses import replace

import pytest

from receptionist.core.call import events as ev
from receptionist.core.call.commands import RingOwner, Speak
from receptionist.core.call.state import Phase
from receptionist.core.models import OwnerMode, RuleAction, RuleScope
from receptionist.core.policy import decide
from receptionist.core.triage.types import Route
from tests.core.call.driver import Call, of_type
from tests.core.factories import CONFIG, caller_file, rule
from tests.core.test_scored_routing import input_for


def test_explicit_number_block_never_answers() -> None:
    """Fails if an explicit blocked number starts speech or a paid screening call."""
    call = Call()
    commands = call.send(ev.CallerFileReady(replace(caller_file(), is_blocked=True)))
    assert call.phase is Phase.ENDED
    assert not of_type(commands, Speak) and not of_type(commands, RingOwner)


@pytest.mark.parametrize("context", ["saved", "unknown"])
def test_explicit_decline_rule_overrides_concrete_emergency(context: str) -> None:
    """Fails if 'do not pick up this number' is ignored for a concrete emergency, or is
    applied as a hidden score deduction instead of a recorded permission (owner,
    2026-11-18: rules override scores and emergency claims)."""
    inp = input_for(context, "critical", OwnerMode.NORMAL)
    inp = replace(
        inp,
        caller_file=replace(
            inp.caller_file, number_rules=(rule(RuleScope.NUMBER, RuleAction.DECLINE),)
        ),
    )
    decision = decide(inp, CONFIG)
    assert decision.route is Route.DECLINE
    assert decision.importance is not None and decision.importance.score >= 0.89
    assert "rule:decline:r1" in decision.importance.reasons
    assert not any(r.startswith("owner_decline") for r in decision.importance.reasons)
