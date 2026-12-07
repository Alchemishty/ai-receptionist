"""Migration 010's Python data step: company keys come from `normalise_org_name` only (no SQL
normaliser exists), so the backfill runs here, inside the migration's transaction."""

from __future__ import annotations

import uuid

import asyncpg
import structlog

from receptionist.core.orgs import normalise_org_name

_log = structlog.get_logger()


def _key(name: str, what: str) -> str:
    key = normalise_org_name(name)
    if not key:
        raise ValueError(f"migration 010: {what} {name!r} has no company key once normalised")
    return key


async def backfill_org_keys(connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record]) -> None:
    """Merge companies that share a key, create a company for every org rule's target, point
    those rules at it by org_id, and move aliases into `org_alias_keys`."""
    orgs = await connection.fetch(
        "SELECT org_id, name, aliases, linked_numbers FROM orgs ORDER BY org_id"
    )
    survivors: dict[str, str] = {}  # key → org_id (the smallest org_id with that key)
    aliases: dict[str, list[str]] = {}
    for org in orgs:
        key = _key(org["name"], f"company {org['org_id']}")
        survivor = survivors.setdefault(key, org["org_id"])
        aliases.setdefault(survivor, []).extend(org["aliases"])
        if survivor == org["org_id"]:
            await connection.execute(
                "UPDATE orgs SET name_key = $2 WHERE org_id = $1", survivor, key
            )
            continue
        await connection.execute(
            "UPDATE orgs SET linked_numbers = ARRAY(SELECT DISTINCT n FROM"
            " unnest(orgs.linked_numbers || $2::text[]) AS n ORDER BY n) WHERE org_id = $1",
            survivor,
            org["linked_numbers"],
        )
        await connection.execute("DELETE FROM orgs WHERE org_id = $1", org["org_id"])
    rules = await connection.fetch(
        "SELECT rule_id, target FROM rules WHERE scope = 'org' ORDER BY created_at, rule_id"
    )
    for rule in rules:
        key = _key(rule["target"] or "", f"org rule {rule['rule_id']} target")
        org_id = survivors.get(key)
        if org_id is None:
            org_id = uuid.uuid4().hex
            survivors[key] = org_id
            await connection.execute(
                "INSERT INTO orgs (org_id, name, name_key) VALUES ($1, $2, $3)",
                org_id,
                rule["target"],
                key,
            )
        await connection.execute(
            "UPDATE rules SET target = $2 WHERE rule_id = $1", rule["rule_id"], org_id
        )
    key_of = {org_id: key for key, org_id in survivors.items()}
    taken = dict(survivors)  # key → the company holding it, as a name or an alias
    for org_id, names in aliases.items():
        for alias in names:
            alias_key = normalise_org_name(alias)
            if not alias_key or alias_key == key_of[org_id]:
                continue  # nothing to move: the name itself already matches
            holder = taken.get(alias_key)
            if holder == org_id:
                continue  # the same alias twice (two merged spellings both had it)
            if holder is not None:  # company names, not contact details: safe to log
                _log.warning("org_alias_skipped", org_id=org_id, alias=alias, held_by=holder)
                continue
            taken[alias_key] = org_id
            await connection.execute(
                "INSERT INTO org_alias_keys (org_id, alias, alias_key) VALUES ($1, $2, $3)",
                org_id,
                alias,
                alias_key,
            )
