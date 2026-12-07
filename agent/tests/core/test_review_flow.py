"""Review facts and owner actions must progress in the approved order."""

import json

import pytest

from receptionist.core.ids import CallId
from receptionist.core.review_flow import CreateReview, followup_review, next_review


def start(**extra: str) -> CreateReview:
    result = next_review(
        CallId("c"),
        {
            "number_e164": "+919494645123",
            "caller_name": "Adesh Singh",
            "emergency_question": "Was this a real emergency?",
            "identity_question": "Was this really Adesh Singh?",
            **extra,
        },
    )
    assert result is not None
    return result


def answer(item: CreateReview, choice: str, stage: str) -> CreateReview:
    result = followup_review(item.call_id, item.context, choice)
    assert result is not None and result.context["review_stage"] == stage
    return result


@pytest.mark.parametrize(
    "severity", ["severity_extreme", "severity_critical", "severity_claimed", "no_change"]
)
def test_emergency_feedback_or_skip_continues_to_identity(severity: str) -> None:
    """Fails if skipping one question finishes the review or emergency feedback saves identity."""
    identity = answer(start(), severity, "identity_check")
    save = answer(identity, "identity_confirmed", "new_number_personal")
    handling = answer(save, "no_change", "number_handling")
    assert followup_review(handling.call_id, handling.context, "no_change") is None


def test_risk_and_prior_contact_are_facts_before_actions() -> None:
    """Fails if suspicious/false-prior feedback blocks implicitly or bypasses identity."""
    emergency = start(
        risk_question="Flagged: changed story.",
        prior_contact_question="Did you contact Bank?",
        org_name="Bank",
    )
    false_block = answer(emergency, "severity_none", "block_false_emergency")
    risk = answer(false_block, "keep_unblocked", "risk_flagged")
    risk_block = answer(risk, "risk_yes", "block_suspicious")
    identity = answer(risk_block, "keep_unblocked", "identity_check")
    wrong_block = answer(identity, "identity_incorrect", "block_wrong_identity")
    prior = answer(wrong_block, "keep_unblocked", "prior_contact")
    prior_block = answer(prior, "prior_no", "block_false_prior_contact")
    handling = answer(prior_block, "keep_unblocked", "number_handling")
    company = answer(handling, "no_change", "company_handling")
    assert followup_review(company.call_id, company.context, "no_change") is None


@pytest.mark.parametrize(
    "stage",
    [
        "block_false_emergency",
        "block_suspicious",
        "block_wrong_identity",
        "block_false_prior_contact",
    ],
)
def test_explicit_block_ends_the_sequence(stage: str) -> None:
    """Fails if blocking leaves a future save or handling question in the sequence."""
    assert (
        followup_review(CallId("c"), {"review_flow_version": "2", "review_stage": stage}, "block")
        is None
    )


def test_withheld_number_still_gets_feedback_without_impossible_actions() -> None:
    """Fails if withheld callers can be blocked, linked, saved or assigned number rules."""
    root = next_review(
        CallId("c"),
        {
            "emergency_question": "Emergency?",
            "identity_question": "Really Ravi?",
            "org_name": "Bank",
        },
    )
    assert root is not None
    identity = answer(root, "severity_none", "identity_check")
    company = answer(identity, "identity_confirmed", "company_handling")
    assert set(company.options) == {
        "always_ring_company",
        "take_message_company",
        "decline_company",
        "custom",
        "no_change",
    }


def test_historical_answers_can_skip_completed_steps_without_replaying_effects() -> None:
    """Fails if preserved identity and save answers are requested again during conversion."""
    result = start(
        review_answers=json.dumps(
            {
                "emergency_check": "severity_none",
                "identity_check": "identity_confirmed",
                "new_number_personal": "no_change",
            }
        )
    )
    assert result.context["review_stage"] == "block_false_emergency"
    handling = answer(result, "keep_unblocked", "number_handling")
    assert followup_review(handling.call_id, handling.context, "no_change") is None


@pytest.mark.parametrize("stage", ["", "made_up", "confirm_proposed_rule:"])
def test_invalid_review_stage_fails_loudly(stage: str) -> None:
    """Fails if a corrupt state is silently treated as a valid answered question."""
    with pytest.raises(ValueError, match="review_stage"):
        followup_review(
            CallId("c"), {"review_flow_version": "2", "review_stage": stage}, "no_change"
        )
