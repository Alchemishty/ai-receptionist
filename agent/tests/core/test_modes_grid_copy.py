"""Validate the actual onboarding numbers against scored representative calls."""

import json
import re
from dataclasses import replace
from pathlib import Path

from receptionist.core.models import OwnerMode
from receptionist.core.policy import decide
from receptionist.core.triage.types import Urgency
from tests.core.factories import CONFIG
from tests.core.test_scored_routing import input_for


def web_value(name: str) -> object:
    text = (Path(__file__).resolve().parents[3] / "web/src/app/onboarding/modesGrid.ts").read_text()
    match = re.search(rf"export const {name}[^=]*= (\{{.*?\}});", text, re.S)
    assert match is not None, name
    return json.loads(re.sub(r",\s*}", "}", match.group(1)))


def test_onboarding_mode_numbers_match_scoring_engine() -> None:
    """Fails if onboarding promises rings/messages that the live score model won't produce."""
    scores = {}
    for row, context in [("vip", "vip"), ("contact", "saved"), ("other", "unknown")]:
        values = []
        for reason in ("now", "today", "routine"):
            inp = input_for(context, "routine" if reason == "today" else reason, OwnerMode.NORMAL)
            if reason == "today":
                assert inp.claims is not None
                inp = replace(
                    inp,
                    claims=replace(
                        inp.claims, intent=replace(inp.claims.intent, urgency=Urgency.TODAY)
                    ),
                )
            decision = decide(inp, CONFIG)
            assert decision.importance is not None
            values.append(decision.importance.score)
        scores[row] = values
    assert web_value("ROW_SCORES") == scores
    assert web_value("MODE_THRESHOLDS") == {
        "normal": [CONFIG.ring_min_normal, CONFIG.message_min],
        "busy": [CONFIG.ring_min_busy, CONFIG.message_min],
        "dnd": [CONFIG.ring_min_dnd, CONFIG.message_min],
    }
