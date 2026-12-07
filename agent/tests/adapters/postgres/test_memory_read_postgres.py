"""PostgresMemoryReader: the Rules & Memory page's reads (Plan 3c Tasks 4 and 5)."""

from __future__ import annotations

import asyncpg
import pytest

from receptionist.adapters.postgres.memory_read import PostgresMemoryReader
from receptionist.core.identity.keys import name_key
from receptionist.core.orgs import normalise_org_name
from tests.contracts.memory_read_contract import (
    CONTACT_TOKENS,
    CONTRACTS,
    contact_views,
    number_views,
    org_views,
    rule_views,
    token_views,
)

pytestmark = pytest.mark.db


async def seed_rules(pool: asyncpg.Pool) -> None:
    views = rule_views()
    for view in views:  # replacement links point at rules inserted in the loop below
        await pool.execute(
            "INSERT INTO rules (rule_id, scope, target, action, instruction, status, source,"
            " origin_call_id, created_at, updated_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
            view.rule_id,
            view.scope.value,
            view.target,
            view.action.value,
            view.instruction,
            view.status.value,
            view.source,
            view.origin_call_id,
            view.created_at,
            view.updated_at,
        )
    for view in views:
        await pool.execute(
            "UPDATE rules SET replaces = $2, replaced_by = $3, updated_at = $4 WHERE rule_id = $1",
            view.rule_id,
            view.replaces,
            view.replaced_by,
            view.updated_at,
        )


async def seed_memory(pool: asyncpg.Pool) -> None:
    for org in org_views():
        await pool.execute(
            "INSERT INTO orgs (org_id, name, name_key, rejected_aliases, linked_numbers,"
            " alias_questions_enabled) VALUES ($1, $2, $3, $4, $5, $6)",
            org.org_id,
            org.name,
            normalise_org_name(org.name),
            list(org.rejected_aliases),
            list(org.linked_numbers),
            org.alias_questions_enabled,
        )
        for alias in org.aliases:
            await pool.execute(
                "INSERT INTO org_alias_keys (org_id, alias, alias_key) VALUES ($1, $2, $3)",
                org.org_id,
                alias,
                normalise_org_name(alias),
            )
    for number in number_views():
        await pool.execute(
            "INSERT INTO number_memory (number_e164, call_count, first_seen_at, last_seen_at,"
            " identity_claims, org_name, last_resolution, forward_grant_expires_at,"
            " decline_hold_expires_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            number.number_e164,
            number.call_count,
            number.first_seen_at,
            number.last_seen_at,
            list(number.identity_claims),
            number.org_name,
            number.last_resolution.value if number.last_resolution else None,
            number.forward_grant_expires_at,
            number.decline_hold_expires_at,
        )
    for contact in contact_views():
        await pool.execute(
            "INSERT INTO contacts (contact_id, display_name, aliases, relationship, tags,"
            " is_vip, notes, spoken_form_override) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            contact.contact_id,
            contact.display_name,
            list(contact.aliases),
            contact.relationship,
            list(contact.tags),
            contact.is_vip,
            contact.notes,
            contact.spoken_form_override,
        )
        for number in contact.numbers_e164:
            await pool.execute(
                "INSERT INTO contact_phones (number_e164, contact_id, source)"
                " VALUES ($1, $2, 'import')",
                number,
                contact.contact_id,
            )
    for token in token_views():
        await pool.execute(
            "INSERT INTO name_tokens (token, is_name, devanagari, spoken_form, phonetic_key,"
            " source) VALUES ($1, $2, $3, $4, $5, $6)",
            token.token,
            token.is_name,
            token.devanagari,
            token.spoken_form,
            name_key(token.token),
            token.source,
        )
    for contact_id, position, token_text in CONTACT_TOKENS:
        await pool.execute(
            "INSERT INTO contact_name_tokens (contact_id, position, token, phonetic_key)"
            " VALUES ($1, $2, $3, $4)",
            contact_id,
            position,
            token_text,
            name_key(token_text),
        )


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda c: c.__name__)
async def test_postgres_memory_reader_meets_contract(pg_pool, contract):
    """Fails if the SQL orders, filters or loses memory differently from the contract."""
    await seed_rules(pg_pool)
    await seed_memory(pg_pool)
    await contract(PostgresMemoryReader(pg_pool))
