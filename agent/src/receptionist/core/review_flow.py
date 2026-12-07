"""One durable question at a time, with facts separate from owner-authorised actions."""

import json
from collections.abc import Mapping
from dataclasses import dataclass

from receptionist.core.ids import CallId

FLOW_VERSION = "2"


@dataclass(frozen=True)
class CreateReview:
    call_id: CallId
    question: str
    options: tuple[str, ...]
    context: Mapping[str, str]
    dedupe_key: str


def recorded_answers(context: Mapping[str, str]) -> dict[str, str]:
    raw = json.loads(context.get("review_answers", "{}"))
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise ValueError("review_answers must map question stages to recorded choices")
    return dict(raw)


def review_step(
    call_id: CallId, context: Mapping[str, str], stage: str, question: str, options: tuple[str, ...]
) -> CreateReview:
    index = int(context.get("review_step_index", "-1")) + 1
    return CreateReview(
        call_id,
        question,
        options,
        {
            **context,
            "review_flow_version": FLOW_VERSION,
            "review_stage": stage,
            "review_step_index": str(index),
        },
        f"{call_id}:review-v{FLOW_VERSION}:{index}",
    )


def next_review(call_id: CallId, context: Mapping[str, str]) -> CreateReview | None:
    answers = recorded_answers(context)
    if context.get("review_blocked") == "true":
        return None
    pending = json.loads(context.get("pending_rule_ids", "[]"))
    descriptions = json.loads(context.get("pending_rule_descriptions", "{}"))
    if not isinstance(pending, list) or not all(isinstance(i, str) for i in pending):
        raise ValueError("pending_rule_ids must be a list of rule ids")
    if not isinstance(descriptions, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in descriptions.items()
    ):
        raise ValueError("pending_rule_descriptions must map ids to descriptions")
    for rule_id in pending:
        stage = f"confirm_proposed_rule:{rule_id}"
        if stage not in answers:
            return review_step(
                call_id,
                {**context, "pending_rule_id": rule_id},
                stage,
                f"Proposed rule: {descriptions.get(rule_id, rule_id)}. "
                "Confirm to activate it, or discard it.",
                ("confirm_rule", "discard_rule"),
            )
    number = context.get("number_e164")
    name = context.get("caller_name")
    company = context.get("org_name")

    def ask(stage: str, question: str, options: tuple[str, ...]) -> CreateReview | None:
        if stage in answers:
            return None
        return review_step(call_id, context, stage, question, options)

    stages: list[tuple[str, str, tuple[str, ...]]] = []
    if context.get("emergency_question"):
        stages.append(
            (
                "emergency_check",
                context["emergency_question"],
                (
                    "severity_extreme",
                    "severity_critical",
                    "severity_claimed",
                    "severity_none",
                    "no_change",
                ),
            )
        )
        if answers.get("emergency_check") == "severity_none" and number:
            stages.append(
                (
                    "block_false_emergency",
                    "This was not a real emergency. Block this number?",
                    ("block", "keep_unblocked"),
                )
            )
    if context.get("risk_question"):
        stages.append(
            (
                "risk_flagged",
                context["risk_question"] + " Do you consider this call suspicious?",
                ("risk_yes", "risk_no", "risk_unsure"),
            )
        )
        if answers.get("risk_flagged") == "risk_yes" and number:
            stages.append(
                (
                    "block_suspicious",
                    "You considered this call suspicious. Block this number?",
                    ("block", "keep_unblocked"),
                )
            )
    if context.get("identity_question"):
        stages.append(
            (
                "identity_check",
                context["identity_question"],
                ("identity_confirmed", "identity_incorrect", "no_change"),
            )
        )
        if answers.get("identity_check") == "identity_incorrect" and number:
            stages.append(
                (
                    "block_wrong_identity",
                    "This caller claimed the wrong identity. Block this number?",
                    ("block", "keep_unblocked"),
                )
            )
    if context.get("prior_contact_question"):
        stages.append(
            (
                "prior_contact",
                context["prior_contact_question"],
                ("prior_yes", "prior_no", "prior_unsure"),
            )
        )
        if answers.get("prior_contact") == "prior_no" and number:
            stages.append(
                (
                    "block_false_prior_contact",
                    "You did not contact this caller. Block this number?",
                    ("block", "keep_unblocked"),
                )
            )
    if number and name and answers.get("identity_check") == "identity_confirmed":
        stages.append(
            (
                "new_number_personal",
                f"Would you like to save {name}'s calling number as a new contact, "
                "or link it to an existing contact?",
                ("save_contact", "add_to_contact", "no_change"),
            )
        )
    # Only explicit handling choices create rules; factual feedback never does.
    if number:
        stages.append(
            (
                "number_handling",
                "How should I handle future calls from this number?",
                ("always_ring", "take_message", "decline", "custom", "no_change"),
            )
        )
    if company:
        stages.append(
            (
                "company_handling",
                f"How should I handle {company} from any number? "
                "This company-wide choice also affects other callers claiming this company.",
                (
                    "always_ring_company",
                    "take_message_company",
                    "decline_company",
                    "custom",
                    "no_change",
                ),
            )
        )
    conflicts = context.get("conflicting_rules", "")
    if conflicts:
        ids = tuple(dict.fromkeys(i for i in conflicts.split(",") if i))
        stages.append(
            (
                "rule_conflict",
                "Which of the conflicting rules should remain active? "
                "Selecting one will show the effects before you confirm.",
                (*(f"prefer_rule:{i}" for i in ids), "custom", "no_change"),
            )
        )
    for stage, question, options in stages:
        result = ask(stage, question, options)
        if result is not None:
            return result
    return None


def checked_stage(context: Mapping[str, str]) -> str:
    stage = context.get("review_stage", "")
    known = {
        "emergency_check",
        "block_false_emergency",
        "risk_flagged",
        "block_suspicious",
        "identity_check",
        "block_wrong_identity",
        "prior_contact",
        "block_false_prior_contact",
        "new_number_personal",
        "number_handling",
        "company_handling",
        "rule_conflict",
        "confirm_rule_conflict",
    }
    if stage not in known and not (
        stage.startswith("confirm_proposed_rule:") and stage.removeprefix("confirm_proposed_rule:")
    ):
        raise ValueError(f"review_stage {stage!r} is missing or unknown")
    return stage


def followup_review(
    call_id: CallId, context: Mapping[str, str], choice: str
) -> CreateReview | None:
    if context.get("review_flow_version") != FLOW_VERSION:
        return None
    stage = checked_stage(context)
    answers = recorded_answers(context)
    answers[stage] = choice
    updated = {**context, "review_answers": json.dumps(answers)}
    if choice in ("block", "emergency_no_block"):
        return None
    return next_review(call_id, updated)
