"""Convert open legacy reviews without replaying or changing recorded owner decisions."""

import json
from collections.abc import Mapping

from receptionist.brain.llm_schemas import PostCallAnalysis
from receptionist.brain.ports.storage import CallStore, LearningWriter, ReviewStore, RuleStore
from receptionist.brain.post_call import learning_questions
from receptionist.core.ids import CallId
from receptionist.core.learning_plan import ReviewItem, rule_description, rule_snapshot
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import RuleStatus
from receptionist.core.review_flow import next_review, recorded_answers


def legacy_stage(item: ReviewItem) -> str | None:
    if item.context.get("review_stage"):
        return item.context["review_stage"]
    if item.dedupe_key:
        stage = item.dedupe_key.rsplit(":", 1)[-1]
        if stage in (
            "emergency_check",
            "risk_flagged",
            "identity_check",
            "prior_contact",
            "new_number_personal",
            "rule_conflict",
        ):
            return stage
    options = set(item.options)
    for marker, stage in (
        ("severity_none", "emergency_check"),
        ("emergency_yes", "emergency_check"),
        ("identity_confirmed", "identity_check"),
        ("save_contact", "new_number_personal"),
        ("always_ring_company", "prior_contact"),
        ("add_to_contact", "risk_flagged"),
    ):
        if marker in options:
            return stage
    if item.question.startswith("Flagged"):
        return "risk_flagged"
    if item.context.get("conflicting_rules"):
        return "rule_conflict"
    return None


def preserved_context(items: list[ReviewItem], initial: Mapping[str, str]) -> dict[str, str]:
    context = dict(initial)
    answers: dict[str, str] = {}
    question_keys = {
        "emergency_check": "emergency_question",
        "risk_flagged": "risk_question",
        "identity_check": "identity_question",
        "prior_contact": "prior_contact_question",
    }
    index = -1
    for item in items:
        context.update(
            {
                k: v
                for k, v in item.context.items()
                if k
                not in (
                    "review_stage",
                    "review_answers",
                    "review_step_index",
                    "review_closed_reason",
                )
            }
        )
        index = max(index, int(item.context.get("review_step_index", "-1")))
        answers.update(recorded_answers(item.context))
        stage = legacy_stage(item)
        if stage in question_keys:
            context[question_keys[stage]] = item.question
        if item.answer is None:
            continue
        choice = item.answer.choice
        if "block" in choice.split("+") or choice == "emergency_no_block":
            context["review_blocked"] = "true"
        if stage:
            answers[stage] = choice
        if choice == "emergency_yes":
            answers["emergency_check"] = "severity_claimed"
        elif choice == "emergency_no_block":
            answers["emergency_check"] = "severity_none"
        if stage == "risk_flagged" and choice not in (
            "risk_yes",
            "risk_no",
            "risk_unsure",
            "no_change",
        ):
            answers.pop("risk_flagged", None)
        if stage == "prior_contact" and choice not in (
            "prior_yes",
            "prior_no",
            "prior_unsure",
            "no_change",
        ):
            # A routing choice is not evidence that the owner really contacted the company.
            answers.pop("prior_contact", None)
            for part in choice.split("+"):
                if part.endswith("_company"):
                    answers["company_handling"] = part
                elif part in ("always_ring", "take_message", "decline", "never_ring"):
                    answers["number_handling"] = part
        if choice in ("save_contact", "add_to_contact"):
            answers["new_number_personal"] = choice
    context["review_answers"] = json.dumps(answers)
    context["review_step_index"] = str(index)
    return context


class ReviewSequences:
    def __init__(
        self, calls: CallStore, reviews: ReviewStore, writer: LearningWriter, rules: RuleStore
    ) -> None:
        self._calls, self._reviews, self._writer, self._rules = calls, reviews, writer, rules

    async def convert_open(self) -> int:
        count = 0
        for call_id in await self._reviews.conversion_calls():
            count += await self.convert_call(call_id)
        return count

    async def convert_call(self, call_id: CallId) -> bool:
        for _attempt in range(3):
            items = await self._reviews.for_call(call_id)
            if not items:
                return False
            opens = [i for i in items if i.status is ReviewStatus.OPEN]
            legacy = [
                i for i in opens if i.context.get("review_flow_version") != "2" and legacy_stage(i)
            ]
            if any(i.context.get("review_flow_version") == "2" for i in items) and not legacy:
                return False
            pending = []
            descriptions: dict[str, str] = {}
            snapshots: dict[str, dict[str, str]] = {}
            for item in items:
                for rule_id in item.rule_ids:
                    try:
                        rule = await self._rules.get(rule_id)
                    except KeyError:  # explicitly deleted by the owner
                        continue
                    if rule.status is RuleStatus.PROPOSED:
                        pending.append(rule_id)
                        descriptions[rule_id] = rule_description(rule)
                        snapshots[rule_id] = rule_snapshot(rule)
            if not legacy and not pending:
                return False
            bundle = await self._calls.load_for_post_call(call_id)
            stored = await self._calls.load_analysis(call_id)
            context: dict[str, str] = {}
            if stored is not None:
                questions = learning_questions(
                    bundle, PostCallAnalysis.model_validate(stored.analysis)
                )
                if questions:
                    context.update(questions[0].context)
                    context.pop("review_step_index", None)
            context = preserved_context(items, context)
            if pending:
                context["pending_rule_ids"] = json.dumps(list(dict.fromkeys(pending)))
                context["pending_rule_descriptions"] = json.dumps(descriptions)
                context["pending_rule_snapshots"] = json.dumps(snapshots)
            first = next_review(call_id, context)
            if await self._writer.convert(call_id, tuple(items), first):
                return True
        raise ValueError(f"call {call_id}: reviews kept changing during conversion; retry")
