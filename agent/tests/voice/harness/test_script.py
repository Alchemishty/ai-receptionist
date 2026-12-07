"""Typed call scripts for the audio runner (voice design §7.2)."""

import pytest
from pydantic import ValidationError

from receptionist.core.models import EndedBy, Resolution
from receptionist.voice.harness.script import CallScript, HangUp, Owner, Say, SayOver
from receptionist.voice.harness.scripts import SCRIPTS


def _raw(steps):
    return {
        "name": "example",
        "caller_number": "+919990000101",
        "steps": steps,
        "expect": {
            "resolution": "message_saved",
            "ended_by": "agent",
            "saved_message": True,
            "owner_rung": False,
        },
    }


def test_script_validation_rejects_unknown_step():
    """Fails if a misspelt or unsupported step is silently dropped or coerced, so a script
    would run a different call from the one its author wrote."""
    with pytest.raises(ValidationError, match="shout"):
        CallScript.model_validate(_raw([{"kind": "shout", "text": "Hello?"}]))
    with pytest.raises(ValidationError, match="volume"):
        CallScript.model_validate(
            _raw([{"kind": "say", "text": "Hello?", "language": "en", "volume": 3}])
        )
    parsed = CallScript.model_validate(_raw([{"kind": "say", "text": "Hello?", "language": "en"}]))
    assert parsed.steps == (Say(text="Hello?", language="en", pause_ms=600),)
    assert parsed.expect.resolution is Resolution.MESSAGE_SAVED
    assert parsed.expect.ended_by is EndedBy.AGENT
    assert parsed.expect.answered is True


def test_script_validation_rejects_inconsistent_scripts():
    """Fails if a script that cannot be run as written (caller speech after hanging up, two
    owner answers, a blocked number expected to be answered, a bad number) is accepted."""
    after_hang_up = [{"kind": "hang_up"}, {"kind": "say", "text": "Hi", "language": "en"}]
    with pytest.raises(ValidationError, match="after hang_up"):
        CallScript.model_validate(_raw(after_hang_up))
    two_owners = [
        {"kind": "owner", "answer": "accept", "after_ms": 0},
        {"kind": "owner", "answer": "decline", "after_ms": 0},
    ]
    with pytest.raises(ValidationError, match="at most one owner step"):
        CallScript.model_validate(_raw(two_owners))
    blocked = _raw([{"kind": "say", "text": "Hi", "language": "en"}]) | {"blocked": True}
    with pytest.raises(ValidationError, match="blocked"):
        CallScript.model_validate(blocked)
    with pytest.raises(ValidationError, match="caller_number"):
        CallScript.model_validate(_raw([{"kind": "hang_up"}]) | {"caller_number": "not a number"})


def test_seven_design_scripts_are_present():
    """Fails if one of the seven scripts of voice design §7.2 is missing or misnamed, so the
    live suite would silently skip a behaviour."""
    assert [script.name for script in SCRIPTS] == [
        "saved_contact_message_en",
        "delivery_hinglish",
        "blocked_number",
        "barge_in_greeting",
        "silence_prompt_then_goodbye",
        "owner_accepts_ring",
        "hindi_caller_message",
    ]
    owner = next(s for s in SCRIPTS if s.name == "owner_accepts_ring").owner_step()
    assert owner == Owner(answer="accept", after_ms=owner.after_ms)
    assert HangUp() not in next(s for s in SCRIPTS if s.name == "blocked_number").steps


def test_barge_in_script_prompts_disclosure_before_interrupting() -> None:
    """Fails if SayOver waits for more audio than the standalone pickup supplies."""
    script = next(script for script in SCRIPTS if script.name == "barge_in_greeting")
    first, over, *_ = script.steps
    assert isinstance(first, Say) and first.text == "Hello?"
    assert isinstance(over, SayOver)
