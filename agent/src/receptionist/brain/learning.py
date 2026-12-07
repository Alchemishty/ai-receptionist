"""The learning loop: owner answers become rules. Only owner actions activate rules (A7)."""

from __future__ import annotations

import uuid

from receptionist.brain.llm_schemas import ParsedRule
from receptionist.brain.ports.models import ChatModel, ModelRole, StructuredRequest
from receptionist.brain.ports.storage import (
    ContactDirectory,
    LearningWriter,
    ReviewAnswer,
    ReviewItem,
    ReviewStore,
    RuleStore,
)
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.prompts import load_prompt
from receptionist.brain.review_sequences import ReviewSequences
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, NumberE164, RuleId
from receptionist.core.learning_plan import (
    COMPANY_CHOICES,
    ApplyResult,
    LearningFacts,
    LearningPlan,
    PreconditionFailed,
    ReviewChoice,
    ReviewOpen,
    checked_choices,
    plan_answer,
    validate_offered_answer,
)
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import Rule, RuleScope, RuleStatus
from receptionist.core.phone import Parsed, normalize_number
from receptionist.core.rule_words import word_text

_PROMPT = load_prompt("parse_rule_v5")


class LearningService:
    def __init__(
        self,
        reviews: ReviewStore,
        rules: RuleStore,
        directory: ContactDirectory,
        writer: LearningWriter,
        model: ChatModel,
        timeouts: TimeoutConfig,
        tracer: Tracer,
        sequences: ReviewSequences | None = None,
    ) -> None:
        self._reviews = reviews
        self._rules = rules
        self._directory = directory
        self._writer = writer
        self._model = model
        self._timeouts = timeouts
        self._tracer = tracer
        self._sequences = sequences

    async def prepare_reviews(self) -> int:
        return await self._sequences.convert_open() if self._sequences is not None else 0

    async def apply_answer(self, review_id: str, answer: ReviewAnswer) -> ApplyResult:
        """Parse, read the facts, plan (pure), then apply in one transaction. A retry or a
        second answer to an applied review returns the stored result, `already_applied`."""
        choices = checked_choices(review_id, answer)
        item = await self._reviews.get(review_id)
        if self._sequences is not None:
            await self._sequences.convert_call(item.call_id)
            item = await self._reviews.get(review_id)
        if item.status is ReviewStatus.APPLIED:
            # Already answered: the writer returns the stored result (or, with none stored,
            # refuses the review as not open). Never plan against facts the answer changed.
            return await self._writer.apply(LearningPlan(review_id, (ReviewOpen(review_id),), ()))
        if item.status is not ReviewStatus.OPEN:
            raise PreconditionFailed(ReviewOpen(review_id), f"review {review_id} is {item.status}")
        choices = validate_offered_answer(item, answer)
        parsed_rule = None
        if ReviewChoice.CUSTOM in choices and answer.free_text:
            parsed_rule = await self._parse_rule(answer.free_text, item.call_id)
        facts = await self._read_facts(item, choices)
        plan = plan_answer(item, answer, facts, parsed_rule, lambda: RuleId(uuid.uuid4().hex))
        return await self._writer.apply(plan)

    async def _read_facts(self, item: ReviewItem, choices: list[ReviewChoice]) -> LearningFacts:
        number = item.context.get("number_e164")
        company = (item.context.get("org_name") or "").strip()
        owner = await self._directory.find_by_number(NumberE164(number)) if number else None
        number_rules = await self._rules.for_target(RuleScope.NUMBER, number) if number else ()
        company_rules = (
            await self._rules.for_target(RuleScope.WORD, word_text(company))
            if word_text(company) and any(c in COMPANY_CHOICES for c in choices)
            else ()
        )
        review_ids = tuple(
            dict.fromkeys(
                part for part in item.context.get("conflicting_rules", "").split(",") if part
            )
        )
        if item.context.get("review_stage", "").startswith("confirm_proposed_rule:"):
            review_ids = (item.context["pending_rule_id"],)
        review_rules_list: list[Rule] = []
        for rule_id in review_ids:
            try:
                review_rules_list.append(await self._rules.get(RuleId(rule_id)))
            except KeyError:
                continue  # deleted by the owner; confirmation still checks the preview
        review_rules = tuple(review_rules_list)
        return LearningFacts(
            owner.contact_id if owner else None, (*number_rules, *company_rules), review_rules
        )

    async def propose_from_text(self, instruction: str, origin: CallId | None = None) -> Rule:
        rule = await self._parse_rule(instruction, origin)
        return await self._rules.save_proposal(rule)

    async def propose_replacement(self, rule_id: RuleId, instruction: str) -> Rule:
        """An owner's edit (web design §5.7): the new text is parsed into a proposed rule that
        would replace `rule_id`. The old rule is untouched until the owner confirms (A7).
        Raises KeyError naming an unknown rule before any model call."""
        old = await self._rules.get(rule_id)
        replacement = await self._parse_rule(instruction, old.origin_call_id)
        await self._rules.save_replacement(replacement, rule_id)
        return replacement

    async def _parse_rule(self, instruction: str, origin: CallId | None) -> Rule:
        async with self._tracer.span("learning.parse_rule"):
            parsed = await self._model.structured(
                StructuredRequest(
                    ModelRole.RULE_PARSER,
                    _PROMPT.text,
                    instruction,
                    ParsedRule,
                    self._timeouts.rule_parser_seconds,
                    _PROMPT.version,
                )
            )
        if parsed.unsupported:
            raise ValueError(f"{parsed.unsupported} ({parsed.summary})")
        target = await self._resolve_target(parsed)
        return Rule(
            RuleId(uuid.uuid4().hex),
            parsed.scope,
            target,
            parsed.action,
            parsed.summary,
            RuleStatus.PROPOSED,
            "owner",
            origin,
        )

    async def _resolve_target(self, parsed: ParsedRule) -> str:
        """Turn the parser's target into the exact key rule lookups match on. Raises
        `ValueError`, addressed to the owner, when there is no single target."""
        target = parsed.target.strip()
        match parsed.scope:
            case RuleScope.NUMBER:
                normalized = normalize_number(target)
                if not isinstance(normalized, Parsed):
                    raise ValueError(f"'{target}' isn't a phone number; please rephrase")
                return normalized.number_e164
            case RuleScope.CONTACT:
                matches = await self._directory.find_by_name(target, limit=5)
                exact = [c for c in matches if c.display_name.casefold() == target.casefold()]
                chosen = exact or matches
                if len(chosen) != 1:
                    raise ValueError(f"can't tell which contact '{target}' is; please rephrase")
                return chosen[0].contact_id
            case RuleScope.WORD:
                if not word_text(target):
                    raise ValueError("a word rule needs a word or phrase; please rephrase")
                return target
