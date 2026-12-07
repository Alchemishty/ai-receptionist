"""Review answers over the API (web design §5.6): one-tap answers, custom text, and errors."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from fastapi import FastAPI

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.api.app import create_app
from receptionist.api.learning import LearningUnavailable
from receptionist.brain.llm_schemas import ParsedRule
from receptionist.brain.ports.models import ModelRole, ModelTimeout
from receptionist.brain.ports.read_model import ReviewCaller
from receptionist.brain.ports.storage import NewReviewItem, ReviewAnswer
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.learning_plan import ApplyResult
from receptionist.core.lifecycles import ReviewAction, ReviewStatus, review_transition
from receptionist.core.models import Resolution, Rule, RuleAction, RuleScope
from tests.api.conftest import client_for, deps_with
from tests.api.read_model_double import StaticCallReadModel
from tests.brain.test_learning import NUMBER, rahul_and_asha, review, service


def _app(stores: InMemoryStores, model: FakeChatModel | None = None) -> FastAPI:
    return create_app(
        deps_with(
            learning=service(stores, model),
            reviews=stores.reviews,
            rules=stores.rules,
        )
    )


async def test_one_tap_answer_applies_and_returns_rules() -> None:
    """Fails if a one-tap answer doesn't reach LearningService or its rules aren't returned."""
    stores = in_memory_stores()
    review_id = await review(stores, ("always_ring", "decline"))
    async with client_for(_app(stores)) as http:
        response = await http.post(f"/api/reviews/{review_id}/answer", json={"choice": "decline"})
    assert response.status_code == 200
    body = response.json()
    assert body["already_applied"] is False
    assert body["replaced"] == []
    [rule] = body["rules"]
    assert (rule["scope"], rule["target"], rule["action"], rule["status"]) == (
        "number",
        NUMBER,
        "decline",
        "active",
    )
    assert (rule["origin_call_id"], rule["replaces"], rule["replaced_by"]) == ("call-a", None, None)
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.APPLIED


async def test_second_answer_returns_the_stored_result() -> None:
    """Fails if a second tab's answer to an applied review writes again or errors instead of
    returning the first result with `already_applied: true`."""
    stores = in_memory_stores()
    review_id = await review(stores, ("decline", "take_message"))
    async with client_for(_app(stores)) as http:
        first = (
            await http.post(f"/api/reviews/{review_id}/answer", json={"choice": "decline"})
        ).json()
        second = await http.post(
            f"/api/reviews/{review_id}/answer", json={"choice": "take_message"}
        )
    assert second.status_code == 200
    assert second.json()["already_applied"] is True
    assert [r["rule_id"] for r in second.json()["rules"]] == [r["rule_id"] for r in first["rules"]]


async def test_custom_answer_returns_proposed_rule_not_active() -> None:
    """Fails if a custom instruction's parsed rule comes back active: only an owner click on
    Confirm may activate it (A7)."""
    stores = in_memory_stores()
    model = FakeChatModel(
        {
            ModelRole.RULE_PARSER: [
                ParsedRule(
                    scope=RuleScope.WORD,
                    target="landlord",
                    action=RuleAction.TAKE_MESSAGE,
                    summary="Take a message from the landlord",
                    unsupported=None,
                )
            ]
        }
    )
    review_id = await review(stores, ("custom",))
    async with client_for(_app(stores, model)) as http:
        response = await http.post(
            f"/api/reviews/{review_id}/answer",
            json={"choice": "custom", "free_text": "take messages from the landlord"},
        )
    assert response.status_code == 200
    [rule] = response.json()["rules"]
    assert rule["status"] == "proposed"
    assert rule["instruction"] == "Take a message from the landlord"
    assert (await stores.rules.for_caller(None, None)).word_rules == ()


async def test_add_to_contact_without_contact_is_422() -> None:
    """Fails if "add to contact" with no contact picked is accepted or crashes."""
    stores = in_memory_stores()
    review_id = await review(stores, ("add_to_contact",))
    async with client_for(_app(stores)) as http:
        response = await http.post(
            f"/api/reviews/{review_id}/answer", json={"choice": "add_to_contact"}
        )
    assert response.status_code == 422
    assert response.json() == {
        "error": "invalid_answer",
        "detail": "add_to_contact needs the contact_id the owner picked",
    }


async def test_add_to_unknown_contact_is_422_naming_it() -> None:
    """Fails if a contact id that doesn't exist is reported as a missing review (404)."""
    stores = in_memory_stores()
    review_id = await review(stores, ("add_to_contact",))
    async with client_for(_app(stores)) as http:
        response = await http.post(
            f"/api/reviews/{review_id}/answer",
            json={"choice": "add_to_contact", "contact_id": "contact-ghost"},
        )
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_answer"
    assert "contact-ghost" in response.json()["detail"]


async def test_precondition_failure_is_409_with_detail() -> None:
    """Fails if a fact that changed under the answer (the number now belongs to Asha) is a
    500 or a 422, instead of 409 naming what changed."""
    stores = in_memory_stores()
    rahul, asha = await rahul_and_asha(stores)
    await stores.contacts.attach_number(asha, NUMBER)
    review_id = await review(stores, ("block+add_to_contact",))
    async with client_for(_app(stores)) as http:
        response = await http.post(
            f"/api/reviews/{review_id}/answer",
            json={"choice": "block+add_to_contact", "contact_id": rahul},
        )
    assert response.status_code == 409
    assert response.json() == {
        "error": "precondition_failed",
        "detail": f"number {NUMBER} now belongs to Asha Rao",
    }


async def test_unknown_review_is_404_and_unknown_choice_is_422() -> None:
    """Fails if a missing review or a choice outside the review's vocabulary isn't refused."""
    stores = in_memory_stores()
    review_id = await review(stores, ("block",))
    async with client_for(_app(stores)) as http:
        missing = await http.post("/api/reviews/review-ghost/answer", json={"choice": "block"})
        unknown = await http.post(f"/api/reviews/{review_id}/answer", json={"choice": "shout"})
    assert missing.status_code == 404
    assert missing.json() == {
        "error": "review_not_found",
        "detail": "no review item with id review-ghost",
    }
    assert unknown.status_code == 422
    assert unknown.json()["error"] == "invalid_answer"


async def test_dismissed_review_is_409_not_open() -> None:
    """Fails if answering a dismissed review is a 500 instead of 409 review_not_open."""
    stores = in_memory_stores()
    review_id = await review(stores, ("block",))
    item = await stores.reviews.get(review_id)
    # No store method dismisses yet (planned); set the state the lifecycle allows directly.
    stores.reviews._items[review_id] = replace(
        item, status=review_transition(item.status, ReviewAction.DISMISS)
    )
    async with client_for(_app(stores)) as http:
        response = await http.post(f"/api/reviews/{review_id}/answer", json={"choice": "block"})
    assert response.status_code == 409
    assert response.json()["error"] == "review_not_open"


async def test_parser_timeout_is_503_and_saves_nothing() -> None:
    """Fails if a rule-parser timeout is a 500 or half-applies the answer."""
    stores = in_memory_stores()
    model = FakeChatModel({ModelRole.RULE_PARSER: [ModelTimeout("rule parser timed out")]})
    review_id = await review(stores, ("custom",))
    async with client_for(_app(stores, model)) as http:
        response = await http.post(
            f"/api/reviews/{review_id}/answer", json={"choice": "custom", "free_text": "x y"}
        )
    assert response.status_code == 503
    assert response.json()["error"] == "rule_parser_failed"
    assert "please rephrase" in response.json()["detail"]
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.OPEN


class _NoModel:
    async def apply_answer(self, review_id: str, answer: ReviewAnswer) -> ApplyResult:
        raise LearningUnavailable("the learning service needs a chat model: no ANTHROPIC_API_KEY")

    async def propose_from_text(self, instruction: str, origin: CallId | None = None) -> Rule:
        raise LearningUnavailable("the learning service needs a chat model: no ANTHROPIC_API_KEY")


async def test_learning_unavailable_is_503_naming_the_cause() -> None:
    """Fails if a missing chat model is a 500 instead of 503 naming what is missing."""
    stores = in_memory_stores()
    review_id = await review(stores, ("block",))
    app = create_app(deps_with(learning=_NoModel(), reviews=stores.reviews))
    async with client_for(app) as http:
        response = await http.post(f"/api/reviews/{review_id}/answer", json={"choice": "block"})
    assert response.status_code == 503
    assert response.json()["error"] == "learning_unavailable"
    assert "ANTHROPIC_API_KEY" in response.json()["detail"]


async def test_list_shows_open_reviews_newest_first() -> None:
    """Fails if answered reviews are listed or the newest open review isn't first."""
    stores = in_memory_stores()
    older = await review(stores, ("block",))
    newer = await stores.reviews.create(
        NewReviewItem(CallId("call-a"), "Block this number?", ("block", "no_change"), {"n": "1"})
    )
    answered = await stores.reviews.create(
        NewReviewItem(CallId("call-a"), "Answered already?", ("no_change",), {})
    )
    assert answered is not None
    await stores.reviews.answer(answered, ReviewAnswer("no_change", None, None))
    async with client_for(_app(stores)) as http:
        response = await http.get("/api/reviews")
    assert response.status_code == 200
    assert [r["review_id"] for r in response.json()["reviews"]] == [newer, older]
    assert response.json()["reviews"][0] == {
        "review_id": newer,
        "call_id": "call-a",
        "question": "Block this number?",
        "options": ["block", "no_change"],
        "context": {"n": "1"},
        "status": "open",
        "answer_choice": None,
        "caller": None,  # the call isn't in the read model
    }


async def test_open_reviews_include_caller_number_words_and_outcome() -> None:
    """Fails if a receptionist question reaches the dashboard without what the owner needs to
    answer it (redesign spec §8.1): the name they gave, their number, their own words, what
    the receptionist did and how often they've called."""
    stores = in_memory_stores()
    await stores.reviews.create(
        NewReviewItem(
            CallId("call-7"),
            "Was it really an emergency?",
            ("yes", "no_block", "no_change"),
            {"caller_name": "Vikram", "number_e164": "+919811120430"},
            "k1",
        )
    )
    called_at = datetime(2026, 11, 17, 10, 42, tzinfo=UTC)
    caller = ReviewCaller(
        CallId("call-7"),
        NumberE164("+919811120430"),
        "My car's blocking yours and water is leaking, it's an emergency.",
        Resolution.MESSAGE_SAVED,
        2,
        called_at,
    )
    read_model = StaticCallReadModel(review_callers=(caller,))
    async with client_for(
        create_app(deps_with(reviews=stores.reviews, read_model=read_model))
    ) as http:
        body = (await http.get("/api/reviews")).json()
    assert body["reviews"][0]["caller"] == {
        "number_e164": "+919811120430",
        "name_given": "Vikram",
        "said": "My car's blocking yours and water is leaking, it's an emergency.",
        "outcome": "message_saved",
        "call_count": 2,
        "called_at": "2026-11-17T10:42:00Z",
    }


async def test_review_without_a_stored_call_has_no_caller() -> None:
    """Fails if a review whose call can't be read invents caller details instead of
    leaving them out."""
    stores = in_memory_stores()
    await stores.reviews.create(NewReviewItem(CallId("gone"), "Q?", ("yes",), {}, "k2"))
    async with client_for(create_app(deps_with(reviews=stores.reviews))) as http:
        body = (await http.get("/api/reviews")).json()
    assert body["reviews"][0]["caller"] is None


async def test_reads_convert_legacy_reviews_and_stale_tab_cannot_answer() -> None:
    """Fails if existing reviews stay parallel, or a stale old card can bypass conversion."""
    from receptionist.brain.review_sequences import ReviewSequences

    stores = in_memory_stores()
    old_id = await review(stores, ("always_ring_company", "block+decline_company"))
    app = create_app(
        deps_with(
            learning=service(stores),
            reviews=stores.reviews,
            rules=stores.rules,
            review_sequences=ReviewSequences(
                stores.calls, stores.reviews, stores.learning, stores.rules
            ),
        )
    )
    async with client_for(app) as http:
        listing = await http.get("/api/reviews")
        [current] = listing.json()["reviews"]
        assert current["options"] == ["prior_yes", "prior_no", "prior_unsure"]
        assert current["review_id"] != old_id
        stale = await http.post(
            f"/api/reviews/{old_id}/answer", json={"choice": "block+decline_company"}
        )
        assert stale.status_code == 409
        factual = await http.post(
            f"/api/reviews/{current['review_id']}/answer", json={"choice": "prior_no"}
        )
        assert factual.status_code == 200
        assert await stores.blocks.all() == ()
        [next_question] = (await http.get("/api/reviews")).json()["reviews"]
        assert next_question["context"]["review_stage"] == "block_false_prior_contact"


async def test_unoffered_custom_answer_is_rejected_before_any_model_call() -> None:
    """Fails if an unoffered action spends a model call before validation rejects it."""
    stores = in_memory_stores()
    review_id = await review(stores, ("no_change",))
    model = FakeChatModel()
    async with client_for(_app(stores, model)) as http:
        response = await http.post(
            f"/api/reviews/{review_id}/answer", json={"choice": "custom", "free_text": "Ring me"}
        )
    assert response.status_code == 422
    assert model.structured_calls == []
