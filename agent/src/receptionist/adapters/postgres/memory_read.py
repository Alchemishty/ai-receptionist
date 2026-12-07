"""MemoryReader over Postgres: the Rules & Memory page's SELECTs (no writes)."""

from __future__ import annotations

import asyncpg

from receptionist.adapters.postgres.contacts import _CONTACT_COLUMNS
from receptionist.adapters.postgres.errors import storage_errors
from receptionist.brain.ports.memory_read import (
    RULE_SCOPE_ORDER,
    ContactView,
    NameTokenView,
    NumberMemoryView,
    OrgView,
    RuleView,
    check_number_limit,
)
from receptionist.core.ids import CallId, ContactId, NumberE164, OrgId, RuleId
from receptionist.core.models import Resolution, RuleAction, RuleScope, RuleStatus


class PostgresMemoryReader:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def rules(self) -> tuple[RuleView, ...]:
        with storage_errors("memory_rules"):
            rows = await self._pool.fetch(
                "SELECT * FROM rules"
                " ORDER BY array_position($1::text[], scope), created_at DESC, rule_id",
                [scope.value for scope in RULE_SCOPE_ORDER],
            )
        return tuple(_to_rule_view(row) for row in rows)

    async def orgs(self) -> tuple[OrgView, ...]:
        with storage_errors("memory_orgs"):
            rows = await self._pool.fetch(
                "SELECT o.*,"
                " coalesce((SELECT array_agg(k.alias ORDER BY k.alias) FROM org_alias_keys k"
                "  WHERE k.org_id = o.org_id), '{}') AS alias_list"
                " FROM orgs o ORDER BY o.name_key"
            )
        return tuple(
            OrgView(
                org_id=OrgId(row["org_id"]),
                name=row["name"],
                aliases=tuple(row["alias_list"]),
                rejected_aliases=tuple(sorted(row["rejected_aliases"])),
                linked_numbers=tuple(row["linked_numbers"]),
                alias_questions_enabled=row["alias_questions_enabled"],
            )
            for row in rows
        )

    async def number_memories(self, limit: int) -> tuple[NumberMemoryView, ...]:
        check_number_limit(limit)
        with storage_errors("memory_numbers"):
            rows = await self._pool.fetch(
                "SELECT *,"
                " CASE WHEN forward_grant_expires_at > now() THEN forward_grant_expires_at END"
                "   AS active_grant,"
                " CASE WHEN decline_hold_expires_at > now() THEN decline_hold_expires_at END"
                "   AS active_hold"
                " FROM number_memory ORDER BY last_seen_at DESC, number_e164 LIMIT $1",
                limit,
            )
        return tuple(
            NumberMemoryView(
                number_e164=NumberE164(row["number_e164"]),
                call_count=row["call_count"],
                first_seen_at=row["first_seen_at"],
                last_seen_at=row["last_seen_at"],
                identity_claims=tuple(row["identity_claims"]),
                org_name=row["org_name"],
                last_resolution=Resolution(row["last_resolution"])
                if row["last_resolution"]
                else None,
                forward_grant_expires_at=row["active_grant"],
                decline_hold_expires_at=row["active_hold"],
            )
            for row in rows
        )

    async def contacts(self) -> tuple[ContactView, ...]:
        with storage_errors("memory_contacts"):
            rows = await self._pool.fetch(
                f"SELECT {_CONTACT_COLUMNS}, c.spoken_form_override,"
                " coalesce((SELECT array_agg(p.number_e164 ORDER BY p.number_e164)"
                "  FROM contact_phones p WHERE p.contact_id = c.contact_id), '{}') AS numbers"
                " FROM contacts c ORDER BY lower(c.display_name), c.contact_id"
            )
        return tuple(
            ContactView(
                contact_id=ContactId(row["contact_id"]),
                display_name=row["display_name"],
                aliases=tuple(row["aliases"]),
                numbers_e164=tuple(row["numbers"]),
                relationship=row["relationship"],
                tags=tuple(row["tags"]),
                is_vip=row["is_vip"],
                notes=row["notes"],
                spoken_form_override=row["spoken_form_override"],
                spoken_name=row["spoken_name"],
            )
            for row in rows
        )

    async def name_tokens(self) -> tuple[NameTokenView, ...]:
        with storage_errors("memory_name_tokens"):
            rows = await self._pool.fetch(
                "SELECT t.*, (SELECT count(DISTINCT cnt.contact_id) FROM contact_name_tokens cnt"
                "  WHERE cnt.token = t.token) AS contact_count"
                " FROM name_tokens t ORDER BY t.token"
            )
        return tuple(
            NameTokenView(
                token=row["token"],
                is_name=row["is_name"],
                devanagari=row["devanagari"],
                spoken_form=row["spoken_form"],
                source=row["source"],
                contact_count=row["contact_count"],
            )
            for row in rows
        )


def _to_rule_view(row: asyncpg.Record) -> RuleView:
    return RuleView(
        rule_id=RuleId(row["rule_id"]),
        scope=RuleScope(row["scope"]),
        target=row["target"],
        action=RuleAction(row["action"]),
        instruction=row["instruction"],
        status=RuleStatus(row["status"]),
        source=row["source"],
        origin_call_id=CallId(row["origin_call_id"]) if row["origin_call_id"] else None,
        replaces=RuleId(row["replaces"]) if row["replaces"] else None,
        replaced_by=RuleId(row["replaced_by"]) if row["replaced_by"] else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
