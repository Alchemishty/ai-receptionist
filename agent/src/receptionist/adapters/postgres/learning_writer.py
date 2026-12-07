"""LearningWriter over Postgres: a review answer's plan in one transaction (small fixes Task 1).

The review row is locked first, so two answers to one review are serialised: the second
sees `applied` and gets the stored result. Preconditions are checked under lock before any
write; statuses change only through the lifecycle functions."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

import asyncpg

from receptionist.adapters.postgres.contacts import upsert_contact_rows
from receptionist.adapters.postgres.orgs import Connection
from receptionist.adapters.postgres.rules import _to_rule, save_rule
from receptionist.brain.ports.storage import ContactImportRow
from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.learning_plan import (
    ApplyResult,
    AttachNumber,
    BlockNumber,
    ChangeRuleStatus,
    CloseCallReviews,
    CreateRule,
    DisableRule,
    Effect,
    LearningPlan,
    MarkApplied,
    NumberOwnedBy,
    NumberUnowned,
    Precondition,
    PreconditionFailed,
    ReviewItem,
    ReviewOpen,
    RuleActive,
    RuleUnchanged,
    SaveContact,
)
from receptionist.core.lifecycles import (
    Actor,
    ReviewAction,
    ReviewStatus,
    RuleLifecycleAction,
    review_transition,
    rule_transition,
)
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus
from receptionist.core.review_flow import CreateReview


def _rule_json(rule: Rule) -> dict[str, str | None]:
    return {
        "rule_id": rule.rule_id,
        "scope": rule.scope.value,
        "target": rule.target,
        "action": rule.action.value,
        "instruction": rule.instruction,
        "status": rule.status.value,
        "source": rule.source,
        "origin_call_id": rule.origin_call_id,
    }


def _rule_of(raw: Mapping[str, str | None]) -> Rule:
    def text(name: str) -> str:
        value = raw[name]
        if value is None:
            raise ValueError(f"stored review result: rule field {name!r} is null")
        return value

    origin = raw["origin_call_id"]
    return Rule(
        RuleId(text("rule_id")),
        RuleScope(text("scope")),
        text("target"),
        RuleAction(text("action")),
        text("instruction"),
        RuleStatus(text("status")),
        text("source"),
        CallId(origin) if origin else None,
    )


def _result_of(review_id: str, raw: object) -> ApplyResult:
    """The stored result of an applied review; a malformed one raises, naming the review."""
    rules = raw.get("rules") if isinstance(raw, Mapping) else None
    replaced = raw.get("replaced") if isinstance(raw, Mapping) else None
    if (
        not isinstance(rules, list)
        or not isinstance(replaced, list)
        or not all(isinstance(r, Mapping) for r in rules)
        or not all(isinstance(r, str) for r in replaced)
    ):
        raise ValueError(f"review {review_id}: stored result has the wrong shape")
    return ApplyResult(
        tuple(_rule_of(r) for r in rules),
        tuple(RuleId(r) for r in replaced),
        already_applied=True,
    )


async def _number_holder(connection: Connection, number: NumberE164) -> asyncpg.Record | None:
    return await connection.fetchrow(
        "SELECT p.contact_id, c.display_name FROM contact_phones p"
        " JOIN contacts c ON c.contact_id = p.contact_id WHERE p.number_e164 = $1"
        " FOR UPDATE OF p",
        number,
    )


class PostgresLearningWriter:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def convert(
        self,
        call_id: CallId,
        expected: tuple[ReviewItem, ...],
        first: CreateReview | None,
    ) -> bool:
        from receptionist.adapters.postgres.reviews import _to_item

        async with self._pool.acquire() as connection, connection.transaction():
            await connection.fetchval(
                "SELECT call_id FROM calls WHERE call_id = $1 FOR UPDATE", call_id
            )
            rows = await connection.fetch(
                "SELECT * FROM review_items WHERE call_id = $1 "
                "ORDER BY created_at, review_id FOR UPDATE",
                call_id,
            )
            if tuple(_to_item(row) for row in rows) != expected:
                return False
            for row in rows:
                if ReviewStatus(row["status"]) is ReviewStatus.OPEN:
                    status = review_transition(ReviewStatus.OPEN, ReviewAction.DISMISS)
                    await connection.execute(
                        "UPDATE review_items SET status = $2, context = context || $3::jsonb "
                        "WHERE review_id = $1",
                        row["review_id"],
                        status.value,
                        {"review_closed_reason": "converted"},
                    )
            if first is not None:
                await self._apply(connection, first, [], [])
        return True

    async def apply(self, plan: LearningPlan) -> ApplyResult:
        async with self._pool.acquire() as connection, connection.transaction():
            call_id = await connection.fetchval(
                "SELECT call_id FROM review_items WHERE review_id = $1", plan.review_id
            )
            await connection.fetchval(
                "SELECT call_id FROM calls WHERE call_id = $1 FOR UPDATE", call_id
            )
            review = await connection.fetchrow(
                "SELECT status, result FROM review_items WHERE review_id = $1 FOR UPDATE",
                plan.review_id,
            )
            if review is None:
                raise KeyError(f"no review item with id {plan.review_id}")
            status = ReviewStatus(review["status"])
            if status is ReviewStatus.APPLIED and review["result"] is not None:
                return _result_of(plan.review_id, review["result"])
            for precondition in plan.preconditions:
                await self._check(connection, precondition, status)
            rules: list[Rule] = []
            replaced: list[RuleId] = []
            for effect in plan.effects:
                await self._apply(connection, effect, rules, replaced)
        return ApplyResult(tuple(rules), tuple(replaced), already_applied=False)

    async def _check(
        self, connection: Connection, precondition: Precondition, review_status: ReviewStatus
    ) -> None:
        match precondition:
            case RuleUnchanged(rule):
                row = await connection.fetchrow(
                    "SELECT * FROM rules WHERE rule_id = $1 FOR UPDATE", rule.rule_id
                )
                if row is None or _to_rule(row) != rule:
                    raise PreconditionFailed(
                        precondition, f"rule {rule.rule_id} changed since the reviewed decision"
                    )
            case ReviewOpen(review_id):
                if review_status is not ReviewStatus.OPEN:
                    raise PreconditionFailed(precondition, f"review {review_id} is {review_status}")
            case NumberUnowned(number):
                holder = await _number_holder(connection, number)
                if holder is not None:
                    raise PreconditionFailed(
                        precondition, f"number {number} now belongs to {holder['display_name']}"
                    )
            case NumberOwnedBy(number, contact_id):
                holder = await _number_holder(connection, number)
                if holder is None or holder["contact_id"] != contact_id:
                    raise PreconditionFailed(
                        precondition, f"number {number} no longer belongs to contact {contact_id}"
                    )
            case RuleActive(rule_id):
                rule_status = await connection.fetchval(
                    "SELECT status FROM rules WHERE rule_id = $1 FOR UPDATE", rule_id
                )
                if rule_status != RuleStatus.ACTIVE.value:
                    raise PreconditionFailed(precondition, f"rule {rule_id} is no longer active")

    async def _apply(
        self, connection: Connection, effect: Effect, rules: list[Rule], replaced: list[RuleId]
    ) -> None:
        match effect:
            case ChangeRuleStatus(rule_id, action):
                current = await connection.fetchval(
                    "SELECT status FROM rules WHERE rule_id = $1 FOR UPDATE", rule_id
                )
                target = rule_transition(RuleStatus(current), action, Actor.OWNER)
                await connection.execute(
                    "UPDATE rules SET status = $2, updated_at = now() WHERE rule_id = $1",
                    rule_id,
                    target.value,
                )
            case CloseCallReviews(call_id, except_review_id):
                rows = await connection.fetch(
                    "SELECT review_id FROM review_items WHERE call_id = $1 "
                    "AND status = 'open' AND review_id <> $2 FOR UPDATE",
                    call_id,
                    except_review_id,
                )
                status = review_transition(ReviewStatus.OPEN, ReviewAction.DISMISS)
                for row in rows:
                    await connection.execute(
                        "UPDATE review_items SET status = $2, context = context || $3::jsonb "
                        "WHERE review_id = $1",
                        row["review_id"],
                        status.value,
                        {"review_closed_reason": "blocked"},
                    )
            case CreateReview(call_id, question, options, context, dedupe_key):
                await connection.execute(
                    "INSERT INTO review_items (review_id, call_id, question, options, context,"
                    " status, dedupe_key) VALUES ($1, $2, $3, $4, $5, 'open', $6)"
                    " ON CONFLICT (dedupe_key) DO NOTHING",
                    uuid.uuid4().hex,
                    call_id,
                    question,
                    list(options),
                    dict(context),
                    dedupe_key,
                )
            case CreateRule(rule):
                await save_rule(connection, rule)
                rules.append(rule)
            case DisableRule(rule_id, replaced_by):
                await self._disable(connection, rule_id, replaced_by)
                replaced.append(rule_id)
            case SaveContact(name, number):
                try:
                    result = await upsert_contact_rows(
                        connection,
                        [ContactImportRow(name, (number,), None, (), False, None)],
                        new_only=True,
                    )
                except ValueError as error:
                    raise PreconditionFailed(NumberUnowned(number), str(error)) from error
                if result.duplicate_numbers:
                    raise PreconditionFailed(
                        NumberUnowned(number), f"number {number} was saved concurrently"
                    )
            case AttachNumber(contact_id, number):
                await self._attach(connection, contact_id, number)
            case BlockNumber(number, origin_call_id):
                await connection.execute(
                    "INSERT INTO blocked_numbers (number_e164, origin_call_id) VALUES ($1, $2)"
                    " ON CONFLICT (number_e164) DO NOTHING",
                    number,
                    origin_call_id,
                )
            case MarkApplied(review_id, answer):
                current = ReviewStatus(
                    await connection.fetchval(
                        "SELECT status FROM review_items WHERE review_id = $1", review_id
                    )
                )
                applied = review_transition(
                    review_transition(current, ReviewAction.ANSWER), ReviewAction.APPLY
                )
                await connection.execute(
                    "UPDATE review_items SET status = $2, answer = $3, answered_at = now(),"
                    " result = $4 WHERE review_id = $1",
                    review_id,
                    applied.value,
                    {
                        "choice": answer.choice,
                        "free_text": answer.free_text,
                        "contact_id": answer.contact_id,
                    },
                    {"rules": [_rule_json(r) for r in rules], "replaced": list(replaced)},
                )

    async def _disable(self, connection: Connection, rule_id: RuleId, replaced_by: RuleId) -> None:
        current = await connection.fetchval(
            "SELECT status FROM rules WHERE rule_id = $1 FOR UPDATE", rule_id
        )
        if current is None:
            raise KeyError(f"no rule with id {rule_id}")
        status = rule_transition(RuleStatus(current), RuleLifecycleAction.DISABLE, Actor.OWNER)
        await connection.execute(
            "UPDATE rules SET status = $2, replaced_by = $3, updated_at = now() WHERE rule_id = $1",
            rule_id,
            status.value,
            replaced_by,
        )

    async def _attach(
        self, connection: Connection, contact_id: ContactId, number: NumberE164
    ) -> None:
        exists = await connection.fetchval(
            "SELECT 1 FROM contacts WHERE contact_id = $1", contact_id
        )
        if exists is None:
            raise KeyError(f"no contact with id {contact_id}")
        await connection.execute(
            "INSERT INTO contact_phones (number_e164, contact_id, source)"
            " VALUES ($1, $2, 'learned') ON CONFLICT (number_e164) DO NOTHING",
            number,
            contact_id,
        )
        holder = await _number_holder(connection, number)
        if holder is not None and holder["contact_id"] != contact_id:
            raise PreconditionFailed(
                NumberUnowned(number), f"number {number} now belongs to {holder['display_name']}"
            )
