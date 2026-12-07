"""Rule lifecycle over the API: owner-only Confirm, Disable, Re-enable, with 404/409."""

from __future__ import annotations

from fastapi import FastAPI

from receptionist.adapters.fakes.storage import InMemoryRuleStore
from receptionist.api.app import create_app
from receptionist.core.ids import RuleId
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from tests.api.conftest import client_for, deps_with

PROPOSED = Rule(
    RuleId("rule-1"),
    RuleScope.WORD,
    "landlord",
    RuleAction.TAKE_MESSAGE,
    "Take messages from the landlord",
    RuleStatus.PROPOSED,
    "owner",
    None,
)


async def _app_with(rule: Rule) -> tuple[FastAPI, InMemoryRuleStore]:
    rules = InMemoryRuleStore()
    await rules.save(rule)
    return create_app(deps_with(rules=rules)), rules


async def test_owner_can_activate_proposed_and_reenable_disabled() -> None:
    """Fails if Confirm doesn't activate a proposed rule, or Disable/Re-enable don't round-trip
    (each is an owner action, A7)."""
    app, rules = await _app_with(PROPOSED)
    async with client_for(app) as http:
        activated = await http.post("/api/rules/rule-1/activate")
        assert activated.status_code == 200
        assert activated.json()["status"] == "active"
        assert (await rules.for_caller(None, None)).word_rules[0].rule_id == "rule-1"
        disabled = await http.post("/api/rules/rule-1/disable")
        assert disabled.json()["status"] == "disabled"
        assert (await rules.for_caller(None, None)).word_rules == ()
        reenabled = await http.post("/api/rules/rule-1/reenable")
    assert reenabled.status_code == 200
    assert reenabled.json() == {
        "rule_id": "rule-1",
        "scope": "word",
        "target": "landlord",
        "action": "take_message",
        "instruction": "Take messages from the landlord",
        "status": "active",
        "source": "owner",
        "origin_call_id": None,
        "replaces": None,
        "replaced_by": None,
    }


async def test_discard_is_disable_of_a_proposed_rule() -> None:
    """Fails if the web's Discard (disable of a proposed rule) is refused or activates it."""
    app, rules = await _app_with(PROPOSED)
    async with client_for(app) as http:
        response = await http.post("/api/rules/rule-1/disable")
    assert response.json()["status"] == "disabled"
    assert (await rules.for_caller(None, None)).word_rules == ()


async def test_activate_active_rule_is_409() -> None:
    """Fails if an illegal transition is a 500, or its detail doesn't name the from-status
    and the action."""
    app, _ = await _app_with(PROPOSED)
    async with client_for(app) as http:
        await http.post("/api/rules/rule-1/activate")
        response = await http.post("/api/rules/rule-1/activate")
    assert response.status_code == 409
    assert response.json() == {
        "error": "rule_transition_invalid",
        "detail": "rule cannot activate from active",
    }


async def test_unknown_rule_is_404_and_unknown_action_is_422() -> None:
    """Fails if a missing rule isn't 404, or an action outside the lifecycle is accepted."""
    app, _ = await _app_with(PROPOSED)
    async with client_for(app) as http:
        missing = await http.post("/api/rules/rule-ghost/activate")
        bad = await http.post("/api/rules/rule-1/propose")
    assert missing.status_code == 404
    assert missing.json() == {"error": "rule_not_found", "detail": "no rule with id rule-ghost"}
    assert bad.status_code == 422
