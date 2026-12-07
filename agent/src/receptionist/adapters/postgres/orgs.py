"""OrgStore over Postgres: companies keyed by `normalise_org_name` (`orgs.name_key`), their
confirmed aliases (`org_alias_keys`), rejected variants and linked numbers (spec §7.8)."""

from __future__ import annotations

import uuid

import asyncpg

from receptionist.core.ids import NumberE164, OrgId
from receptionist.core.orgs import AliasRejectedError, AliasRejection, Org, normalise_org_name

type Connection = asyncpg.pool.PoolConnectionProxy[asyncpg.Record]

_SELECT_ORGS = """
    SELECT o.org_id, o.name, o.name_key, o.rejected_aliases, o.alias_questions_enabled,
           COALESCE(array_agg(a.alias ORDER BY a.alias_key)
                    FILTER (WHERE a.alias IS NOT NULL), '{}') AS aliases
    FROM orgs o LEFT JOIN org_alias_keys a ON a.org_id = o.org_id
"""


def to_org(row: asyncpg.Record) -> Org:
    return Org(
        OrgId(row["org_id"]),
        row["name"],
        tuple(row["aliases"]),
        tuple(row["rejected_aliases"]),
        row["alias_questions_enabled"],
    )


async def all_orgs(
    connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record] | asyncpg.Pool,
) -> tuple[Org, ...]:
    """Every company with its confirmed aliases, by name key (the snapshot reads this too)."""
    rows = await connection.fetch(f"{_SELECT_ORGS} GROUP BY o.org_id ORDER BY o.name_key")
    return tuple(to_org(r) for r in rows)


async def lock_key(connection: Connection, key: str) -> None:
    """Serialise every name or alias write for one key until the transaction ends: the two
    unique constraints are per table, so a company name and an alias could otherwise take
    the same key at once."""
    await connection.execute("SELECT pg_advisory_xact_lock(hashtext('org_key:' || $1))", key)


async def require_org(connection: Connection, org_id: OrgId) -> str:
    """The company's name key, locking its row; KeyError if it doesn't exist."""
    key = await connection.fetchval(
        "SELECT name_key FROM orgs WHERE org_id = $1 FOR UPDATE", org_id
    )
    if key is None:
        raise KeyError(f"no company with id {org_id}")
    return str(key)


async def add_alias_on(connection: Connection, org_id: OrgId, alias: str) -> None:
    """Confirm an alias inside the caller's transaction. Raises `AliasRejectedError(TAKEN)`
    when its key is another company's name or alias."""
    alias_key = normalise_org_name(alias)
    if not alias_key:
        raise AliasRejectedError(alias, AliasRejection.TOO_SHORT)
    await lock_key(connection, alias_key)
    own_key = await require_org(connection, org_id)
    if alias_key == own_key:
        return
    named = await connection.fetchval("SELECT org_id FROM orgs WHERE name_key = $1", alias_key)
    if named is not None:
        raise AliasRejectedError(alias, AliasRejection.TAKEN)
    await connection.execute(
        "INSERT INTO org_alias_keys (org_id, alias, alias_key) VALUES ($1, $2, $3)"
        " ON CONFLICT (alias_key) DO NOTHING",
        org_id,
        alias,
        alias_key,
    )
    holder = await connection.fetchval(
        "SELECT org_id FROM org_alias_keys WHERE alias_key = $1", alias_key
    )
    if holder != org_id:
        raise AliasRejectedError(alias, AliasRejection.TAKEN)


async def reject_alias_on(connection: Connection, org_id: OrgId, alias: str) -> None:
    key = normalise_org_name(alias)
    await require_org(connection, org_id)
    await connection.execute(
        "UPDATE orgs SET rejected_aliases = rejected_aliases || $2::text"
        " WHERE org_id = $1 AND NOT ($2 = ANY(rejected_aliases))",
        org_id,
        key,
    )


async def disable_alias_questions_on(connection: Connection, org_id: OrgId) -> None:
    await require_org(connection, org_id)
    await connection.execute(
        "UPDATE orgs SET alias_questions_enabled = false WHERE org_id = $1", org_id
    )


class PostgresOrgStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def get_or_create(self, name: str) -> Org:
        key = normalise_org_name(name)
        if not key:
            raise ValueError(f"company name {name!r} has no key once normalised")
        async with self._pool.acquire() as connection, connection.transaction():
            await lock_key(connection, key)
            org_id = await connection.fetchval(
                "SELECT org_id FROM org_alias_keys WHERE alias_key = $1", key
            )  # a confirmed alias names its holder (spec §7.8: aliases are unique)
            if org_id is None:
                await connection.execute(
                    "INSERT INTO orgs (org_id, name, name_key) VALUES ($1, $2, $3)"
                    " ON CONFLICT (name_key) DO NOTHING",
                    uuid.uuid4().hex,
                    name,
                    key,
                )
                org_id = await connection.fetchval(
                    "SELECT org_id FROM orgs WHERE name_key = $1", key
                )
            row = await connection.fetchrow(
                f"{_SELECT_ORGS} WHERE o.org_id = $1 GROUP BY o.org_id", org_id
            )
        if row is None:
            raise LookupError(f"company {name!r} was removed while it was being looked up")
        return to_org(row)

    async def add_alias(self, org_id: OrgId, alias: str) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await add_alias_on(connection, org_id, alias)

    async def reject_alias(self, org_id: OrgId, alias: str) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await reject_alias_on(connection, org_id, alias)

    async def disable_alias_questions(self, org_id: OrgId) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await disable_alias_questions_on(connection, org_id)

    async def link_number(self, org_id: OrgId, number_e164: NumberE164) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await require_org(connection, org_id)
            await connection.execute(
                "UPDATE orgs SET linked_numbers = linked_numbers || $2::text"
                " WHERE org_id = $1 AND NOT ($2 = ANY(linked_numbers))",
                org_id,
                number_e164,
            )

    async def all(self) -> tuple[Org, ...]:
        return await all_orgs(self._pool)
