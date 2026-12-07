"""RuleStore over Postgres. Status changes go through the rule lifecycle."""

from __future__ import annotations

import asyncpg

from receptionist.brain.ports.storage import RuleSet
from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.lifecycles import (
    Actor,
    IllegalLifecycleTransition,
    RuleLifecycleAction,
    rule_transition,
)
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus


def _to_rule(row: asyncpg.Record) -> Rule:
    origin = row["origin_call_id"]
    return Rule(
        RuleId(row["rule_id"]),
        RuleScope(row["scope"]),
        row["target"],
        RuleAction(row["action"]),
        row["instruction"],
        RuleStatus(row["status"]),
        row["source"],
        CallId(origin) if origin else None,
    )


_UPSERT_RULE = """
    INSERT INTO rules (rule_id, scope, target, action, instruction, status, source,
                       origin_call_id)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
    ON CONFLICT (rule_id) DO UPDATE SET scope = EXCLUDED.scope, target = EXCLUDED.target,
      action = EXCLUDED.action, instruction = EXCLUDED.instruction,
      source = EXCLUDED.source,
      version = rules.version + 1, updated_at = now()
"""


async def save_rule(
    connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record] | asyncpg.Pool, rule: Rule
) -> None:
    """Insert a rule, or update its fields (never its status) if the id exists."""
    await connection.execute(
        _UPSERT_RULE,
        rule.rule_id,
        rule.scope.value,
        rule.target,
        rule.action.value,
        rule.instruction,
        rule.status.value,
        rule.source,
        rule.origin_call_id,
    )


def refuse_replacement_activation(
    rule_id: RuleId, replaces: str | None, replaced_by: str | None, action: RuleLifecycleAction
) -> None:
    """A replacement becomes active only through `confirm_replacement`, which disables the
    rule it replaces in the same transaction; activating it directly would leave both active."""
    if replaces is not None and action in (
        RuleLifecycleAction.ACTIVATE,
        RuleLifecycleAction.REENABLE,
    ):
        raise IllegalLifecycleTransition(
            f"rule {rule_id} replaces rule {replaces}: confirm it as a replacement instead"
        )

    if action in (RuleLifecycleAction.ACTIVATE, RuleLifecycleAction.REENABLE):
        refuse_superseded_rule(rule_id, replaced_by)


def refuse_superseded_rule(rule_id: RuleId, replaced_by: str | None) -> None:
    if replaced_by is not None:
        raise IllegalLifecycleTransition(
            f"rule {rule_id} was replaced by rule {replaced_by}; edit the current rule instead"
        )


def refuse_invalid_edit_target(
    rule_id: RuleId, replaces: str | None, replaced_by: str | None
) -> None:
    refuse_superseded_rule(rule_id, replaced_by)
    if replaces is not None:
        raise IllegalLifecycleTransition(
            f"rule {rule_id} is a replacement for rule {replaces}; edit the original rule instead"
        )


class PostgresRuleStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def _active(self, scope: RuleScope, where: str = "", *args: object) -> tuple[Rule, ...]:
        rows = await self._pool.fetch(
            f"SELECT * FROM rules WHERE status = 'active' AND scope = $1 {where}"
            " ORDER BY created_at, rule_id",
            scope.value,
            *args,
        )
        return tuple(_to_rule(r) for r in rows)

    async def for_caller(
        self, number_e164: NumberE164 | None, contact_id: ContactId | None
    ) -> RuleSet:
        return RuleSet(
            await self._active(RuleScope.NUMBER, "AND target = $2", number_e164)
            if number_e164
            else (),
            await self._active(RuleScope.CONTACT, "AND target = $2", contact_id)
            if contact_id
            else (),
            await self._active(RuleScope.WORD),
        )

    async def for_target(self, scope: RuleScope, target: str) -> tuple[Rule, ...]:
        return await self._active(scope, "AND target = $2", target)

    async def save(self, rule: Rule) -> None:
        await save_rule(self._pool, rule)

    async def save_proposal(self, rule: Rule) -> Rule:
        if rule.status is not RuleStatus.PROPOSED:
            raise ValueError(f"rule {rule.rule_id} must be proposed, got {rule.status}")
        async with self._pool.acquire() as connection, connection.transaction():
            key = f"rule-proposal:{rule.scope.value}:{rule.action.value}:{rule.target}"
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)
            existing = await connection.fetchrow(
                """SELECT * FROM rules WHERE scope = $1 AND target = $2 AND action = $3
                   AND status IN ('active', 'proposed') AND replaces IS NULL
                   AND replaced_by IS NULL
                   ORDER BY (status = 'active') DESC, created_at, rule_id LIMIT 1""",
                rule.scope.value,
                rule.target,
                rule.action.value,
            )
            if existing is not None:
                return _to_rule(existing)
            await save_rule(connection, rule)
        return rule

    async def change_status(
        self, rule_id: RuleId, action: RuleLifecycleAction, actor: Actor
    ) -> Rule:
        async with self._pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM rules WHERE rule_id = $1 FOR UPDATE", rule_id
            )
            if row is None:
                raise KeyError(f"no rule with id {rule_id}")
            refuse_replacement_activation(rule_id, row["replaces"], row["replaced_by"], action)
            status = rule_transition(RuleStatus(row["status"]), action, actor)
            updated = await connection.fetchrow(
                "UPDATE rules SET status = $2, updated_at = now() WHERE rule_id = $1 RETURNING *",
                rule_id,
                status.value,
            )
        assert updated is not None
        return _to_rule(updated)

    async def get(self, rule_id: RuleId) -> Rule:
        row = await self._pool.fetchrow("SELECT * FROM rules WHERE rule_id = $1", rule_id)
        if row is None:
            raise KeyError(f"no rule with id {rule_id}")
        return _to_rule(row)

    async def save_replacement(self, replacement: Rule, replaces: RuleId) -> None:
        if replacement.status is not RuleStatus.PROPOSED:
            raise ValueError(
                f"replacement {replacement.rule_id} must be proposed, got {replacement.status}"
            )
        async with self._pool.acquire() as connection, connection.transaction():
            target = await connection.fetchrow(
                "SELECT * FROM rules WHERE rule_id = $1 FOR UPDATE", replaces
            )
            if target is None:
                raise KeyError(f"no rule with id {replaces}")
            refuse_invalid_edit_target(replaces, target["replaces"], target["replaced_by"])
            pending = await connection.fetch(
                "SELECT rule_id, status FROM rules WHERE replaces = $1 AND status = 'proposed'"
                " FOR UPDATE",
                replaces,
            )
            for row in pending:  # an earlier edit, discarded by this one (the owner's)
                status = rule_transition(
                    RuleStatus(row["status"]), RuleLifecycleAction.DISABLE, Actor.OWNER
                )
                await connection.execute(
                    "UPDATE rules SET status = $2, updated_at = now() WHERE rule_id = $1",
                    row["rule_id"],
                    status.value,
                )
            await save_rule(connection, replacement)
            await connection.execute(
                "UPDATE rules SET replaces = $2 WHERE rule_id = $1", replacement.rule_id, replaces
            )

    async def confirm_replacement(self, replacement_id: RuleId) -> tuple[Rule, Rule]:
        async with self._pool.acquire() as connection, connection.transaction():
            # Read the link first, then use the same parent→child lock order as edits.
            # Every value is revalidated after locking: another owner action may win meanwhile.
            pointer = await connection.fetchrow(
                "SELECT replaces, status FROM rules WHERE rule_id = $1", replacement_id
            )
            if pointer is None:
                raise KeyError(f"no rule with id {replacement_id}")
            if pointer["replaces"] is None:
                rule_transition(
                    RuleStatus(pointer["status"]), RuleLifecycleAction.ACTIVATE, Actor.OWNER
                )
                raise KeyError(f"rule {replacement_id} isn't a pending replacement")
            old_id = RuleId(pointer["replaces"])
            old_row = await connection.fetchrow(
                "SELECT * FROM rules WHERE rule_id = $1 FOR UPDATE", old_id
            )
            if old_row is None:
                raise KeyError(f"no rule with id {old_id}")
            row = await connection.fetchrow(
                "SELECT * FROM rules WHERE rule_id = $1 FOR UPDATE", replacement_id
            )
            if row is None:
                raise KeyError(f"no rule with id {replacement_id}")
            new_status = rule_transition(
                RuleStatus(row["status"]), RuleLifecycleAction.ACTIVATE, Actor.OWNER
            )
            if row["replaces"] != old_id:
                raise IllegalLifecycleTransition(
                    f"replacement {replacement_id} changed target; reload the current rule"
                )
            refuse_invalid_edit_target(old_id, old_row["replaces"], old_row["replaced_by"])
            refuse_superseded_rule(replacement_id, row["replaced_by"])
            old_status = RuleStatus(old_row["status"])
            if old_status is not RuleStatus.DISABLED:
                old_status = rule_transition(old_status, RuleLifecycleAction.DISABLE, Actor.OWNER)
            old = await connection.fetchrow(
                "UPDATE rules SET status = $2, replaced_by = $3, updated_at = now()"
                " WHERE rule_id = $1 RETURNING *",
                old_id,
                old_status.value,
                replacement_id,
            )
            new = await connection.fetchrow(
                "UPDATE rules SET status = $2, replaces = NULL, updated_at = now()"
                " WHERE rule_id = $1 RETURNING *",
                replacement_id,
                new_status.value,
            )
        assert new is not None and old is not None
        return _to_rule(new), _to_rule(old)

    async def delete(self, rule_id: RuleId) -> Rule:
        row = await self._pool.fetchrow("DELETE FROM rules WHERE rule_id = $1 RETURNING *", rule_id)
        if row is None:
            raise KeyError(f"no rule with id {rule_id}")
        return _to_rule(row)
