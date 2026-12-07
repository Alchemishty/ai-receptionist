"""Rules over the API (web design §5.7): list, plain-text rules, edit as a proposed
replacement, confirm, and delete with a trace span."""

from __future__ import annotations

from fastapi import FastAPI

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.api.app import create_app
from receptionist.brain.llm_schemas import ParsedRule
from receptionist.brain.ports.models import ModelRole, ModelTimeout
from receptionist.core.ids import CallId, RuleId
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from tests.api.conftest import client_for, deps_with
from tests.api.memory_read_double import StaticMemoryReader
from tests.brain.test_learning import service
from tests.contracts.memory_read_contract import rule_views

OLD = Rule(
    RuleId("old"),
    RuleScope.WORD,
    "loan offer",
    RuleAction.DECLINE,
    "Decline loan offers",
    RuleStatus.ACTIVE,
    "owner",
    CallId("call-a"),
)


def _parsed(
    summary: str = "Take messages about loan offers",
    scope: RuleScope = RuleScope.WORD,
    target: str = "loan offer",
) -> FakeChatModel:
    return FakeChatModel(
        {
            ModelRole.RULE_PARSER: [
                ParsedRule(
                    scope=scope,
                    target=target,
                    action=RuleAction.TAKE_MESSAGE,
                    summary=summary,
                    unsupported=None,
                )
            ]
        }
    )


def _app(
    stores: InMemoryStores,
    model: FakeChatModel | None = None,
    tracer: RecordingTracer | None = None,
) -> FastAPI:
    return create_app(
        deps_with(
            learning=service(stores, model),
            rules=stores.rules,
            tracer=tracer or RecordingTracer(),
        )
    )


async def test_list_rules_includes_replacement_links() -> None:
    """Fails if the page can't see every status, the origin call, or which rule a pending
    replacement would replace."""
    app = create_app(deps_with(memory=StaticMemoryReader(rule_views())))
    async with client_for(app) as http:
        response = await http.get("/api/rules")
    assert response.status_code == 200
    rules = response.json()["rules"]
    assert [r["rule_id"] for r in rules] == [
        "contact-1",
        "num-draft",
        "num-new",
        "num-old",
        "word-2",
        "word-1",
    ]
    by_id = {r["rule_id"]: r for r in rules}
    assert by_id["num-draft"]["replaces"] == "num-new"
    assert by_id["num-old"]["replaced_by"] == "num-new"
    assert by_id["num-new"]["origin_call_id"] == "call-a"
    assert (by_id["word-1"]["scope"], by_id["word-1"]["target"]) == ("word", "hdfc bank")


async def test_plain_text_rule_is_proposed() -> None:
    """Fails if a rule typed in plain words is saved active: only Confirm activates it (A7)."""
    stores = in_memory_stores()
    async with client_for(_app(stores, _parsed())) as http:
        response = await http.post("/api/rules", json={"instruction": "take messages from sales"})
    assert response.status_code == 201
    body = response.json()
    assert (body["status"], body["instruction"], body["replaces"]) == (
        "proposed",
        "Take messages about loan offers",
        None,
    )
    assert (await stores.rules.for_caller(None, None)).word_rules == ()


async def test_plain_text_rule_errors() -> None:
    """Fails if a blank instruction, an unresolvable target or a parser timeout is a 500 or
    saves something, instead of 422/503 naming the problem."""
    stores = in_memory_stores()
    unclear = _parsed(scope=RuleScope.NUMBER, target="my cousin")
    async with client_for(_app(stores, unclear)) as http:
        blank = await http.post("/api/rules", json={"instruction": "   "})
        bad_target = await http.post("/api/rules", json={"instruction": "block my cousin"})
    timeout = FakeChatModel({ModelRole.RULE_PARSER: [ModelTimeout("slow")]})
    async with client_for(_app(stores, timeout)) as http:
        timed_out = await http.post("/api/rules", json={"instruction": "block sales"})
    assert blank.status_code == 422
    assert bad_target.status_code == 422
    assert bad_target.json() == {
        "error": "invalid_rule",
        "detail": "'my cousin' isn't a phone number; please rephrase",
    }
    assert timed_out.status_code == 503
    assert timed_out.json()["error"] == "rule_parser_failed"
    assert stores.rules.all_rules() == ()


async def test_edit_returns_proposed_replacement_and_leaves_old_active() -> None:
    """Fails if an edit reaches the lifecycle route (shadowed: 422), changes the active rule,
    or comes back without the rule it would replace."""
    stores = in_memory_stores()
    await stores.rules.save(OLD)
    async with client_for(_app(stores, _parsed())) as http:
        response = await http.post("/api/rules/old/edit", json={"instruction": "take messages"})
    assert response.status_code == 201
    body = response.json()
    assert (body["status"], body["replaces"], body["origin_call_id"]) == (
        "proposed",
        "old",
        "call-a",
    )
    assert (await stores.rules.for_caller(None, None)).word_rules == (OLD,)


async def test_edit_unknown_rule_is_404() -> None:
    """Fails if editing a deleted rule is a 500 or saves an orphan replacement."""
    stores = in_memory_stores()
    async with client_for(_app(stores, _parsed())) as http:
        response = await http.post("/api/rules/ghost/edit", json={"instruction": "x"})
    assert response.status_code == 404
    assert response.json() == {"error": "rule_not_found", "detail": "no rule with id ghost"}


async def test_confirm_replacement_swaps_and_refuses_repeats() -> None:
    """Fails if Confirm doesn't return the new active rule and the disabled old one, or a
    second click or a non-replacement isn't refused (409/404)."""
    stores = in_memory_stores()
    await stores.rules.save(OLD)
    async with client_for(_app(stores, _parsed())) as http:
        draft = (await http.post("/api/rules/old/edit", json={"instruction": "x"})).json()
        confirmed = await http.post(f"/api/rules/{draft['rule_id']}/confirm-replacement")
        again = await http.post(f"/api/rules/{draft['rule_id']}/confirm-replacement")
        not_a_draft = await http.post("/api/rules/old/confirm-replacement")
        missing = await http.post("/api/rules/ghost/confirm-replacement")
    assert confirmed.status_code == 200
    body = confirmed.json()
    assert (body["rule"]["rule_id"], body["rule"]["status"]) == (draft["rule_id"], "active")
    assert (body["replaced"]["rule_id"], body["replaced"]["status"]) == ("old", "disabled")
    assert body["replaced"]["replaced_by"] == draft["rule_id"]
    assert again.status_code == 409
    assert again.json()["error"] == "rule_transition_invalid"
    assert not_a_draft.status_code == 409  # the old rule is disabled: activating it is illegal
    assert missing.status_code == 404
    assert missing.json()["error"] == "replacement_not_found"


async def test_confirm_of_a_proposed_rule_that_replaces_nothing_is_404() -> None:
    """Fails if Confirm replacement on an ordinary proposed rule activates it through the
    wrong route."""
    stores = in_memory_stores()
    await stores.rules.save(
        Rule(
            RuleId("plain"),
            RuleScope.WORD,
            "loan offer",
            RuleAction.DECLINE,
            "",
            RuleStatus.PROPOSED,
            "owner",
            None,
        )
    )
    async with client_for(_app(stores)) as http:
        response = await http.post("/api/rules/plain/confirm-replacement")
    assert response.status_code == 404
    assert response.json() == {
        "error": "replacement_not_found",
        "detail": "rule plain isn't a pending replacement",
    }


async def test_delete_writes_trace_span_with_snapshot() -> None:
    """Fails if a deleted rule leaves no trace of what it was (spec: delete recorded in a
    span), or a missing rule isn't 404."""
    stores = in_memory_stores()
    await stores.rules.save(OLD)
    tracer = RecordingTracer()
    async with client_for(_app(stores, tracer=tracer)) as http:
        deleted = await http.delete("/api/rules/old")
        missing = await http.delete("/api/rules/old")
    assert deleted.status_code == 204
    assert missing.status_code == 404
    assert missing.json() == {"error": "rule_not_found", "detail": "no rule with id old"}
    [span, failed] = tracer.named("rules.delete")
    assert span.attributes == {
        "rule_id": "old",
        "scope": "word",
        "target": "loan offer",
        "action": "decline",
        "instruction": "Decline loan offers",
        "status": "active",
        "origin_call_id": "call-a",
    }
    assert (failed.attributes, failed.errors) == ({"rule_id": "old"}, ["no rule with id old"])
    assert stores.rules.all_rules() == ()


async def test_edit_of_replaced_rule_returns_409() -> None:
    """Fails if a stale tab can edit an already superseded rule, or the conflict is a500."""
    stores = in_memory_stores()
    await stores.rules.save(OLD)
    proposed = Rule(
        RuleId("successor"),
        OLD.scope,
        OLD.target,
        OLD.action,
        "replacement",
        RuleStatus.PROPOSED,
        "owner",
        None,
    )
    await stores.rules.save_replacement(proposed, OLD.rule_id)
    await stores.rules.confirm_replacement(proposed.rule_id)
    async with client_for(_app(stores, _parsed())) as http:
        response = await http.post(
            "/api/rules/old/edit", json={"instruction": "Take messages from sales calls"}
        )
    assert response.status_code == 409
    assert response.json()["error"] == "rule_transition_invalid"
    assert "old" in response.json()["detail"] and "replaced" in response.json()["detail"]
