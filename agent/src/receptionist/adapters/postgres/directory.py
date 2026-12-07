"""DirectorySource over Postgres (runtime design §8).

`load` reads the whole directory in one REPEATABLE READ transaction, so contacts, name
tokens, rules and companies come from one moment. `changes` holds a dedicated LISTEN
connection (not from the pool) on the `directory_changed` channel that the triggers of
migrations 007 and 007a notify, and reconnects once when the connection drops.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import asyncpg

from receptionist.adapters.postgres.contacts import _CONTACT_COLUMNS, _to_contact
from receptionist.adapters.postgres.orgs import all_orgs
from receptionist.adapters.postgres.owner import to_owner_profile
from receptionist.adapters.postgres.pool import PostgresTarget, connect_listener
from receptionist.adapters.postgres.rules import _to_rule
from receptionist.brain.ports.directory import (
    SNAPSHOT_KEYTERM_LIMIT,
    DirectorySnapshot,
    RuleIndex,
)
from receptionist.core.identity.name_index import (
    ContactTokenRow,
    NameTokenRow,
    TokenId,
    build_name_index,
)
from receptionist.core.ids import ContactId, NumberE164
from receptionist.core.orgs import build_org_index

CHANNEL = "directory_changed"
LISTENER_APPLICATION_NAME = "receptionist-directory-listener"
_CLOSE_TIMEOUT_SECONDS = 2.0


class PostgresDirectorySource:
    def __init__(self, pool: asyncpg.Pool, target: PostgresTarget) -> None:
        self._pool = pool
        self._target = target

    async def load(self) -> DirectorySnapshot:
        async with (
            self._pool.acquire() as connection,
            connection.transaction(isolation="repeatable_read", readonly=True),
        ):
            owner = to_owner_profile(
                await connection.fetchrow("SELECT * FROM owner_profile WHERE id = 1")
            )
            contact_rows = await connection.fetch(
                f"SELECT p.number_e164, {_CONTACT_COLUMNS} FROM contacts c"
                " JOIN contact_phones p ON p.contact_id = c.contact_id"
            )
            rule_rows = await connection.fetch(
                "SELECT * FROM rules WHERE status = 'active' ORDER BY created_at, rule_id"
            )
            orgs = await all_orgs(connection)
            blocked_rows = await connection.fetch("SELECT number_e164 FROM blocked_numbers")
            all_contact_rows = await connection.fetch(
                f"SELECT {_CONTACT_COLUMNS} FROM contacts c ORDER BY c.contact_id"
            )
            token_rows = await connection.fetch(
                "SELECT token, devanagari, spoken_form FROM name_tokens ORDER BY token"
            )
            contact_token_rows = await connection.fetch(
                "SELECT contact_id, position, token FROM contact_name_tokens"
                " WHERE NOT is_alias ORDER BY contact_id, position"
            )
            keyterm_rows = await connection.fetch(
                "SELECT display_name FROM contacts"
                " ORDER BY is_vip DESC, call_frequency DESC, display_name LIMIT $1",
                SNAPSHOT_KEYTERM_LIMIT,
            )
            version = await connection.fetchval("SELECT pg_current_snapshot()::text")
            loaded_at = await connection.fetchval("SELECT now()")
        org_index = build_org_index(orgs)
        contacts = [_to_contact(r) for r in all_contact_rows]
        names = build_name_index(
            (
                NameTokenRow(TokenId(r["token"]), r["devanagari"], r["spoken_form"])
                for r in token_rows
            ),
            (
                ContactTokenRow(ContactId(r["contact_id"]), r["position"], TokenId(r["token"]))
                for r in contact_token_rows
            ),
            contacts,
        )
        return DirectorySnapshot(
            owner=owner,
            contacts_by_number={NumberE164(r["number_e164"]): _to_contact(r) for r in contact_rows},
            rules=RuleIndex.of(_to_rule(r) for r in rule_rows),
            blocked_numbers=frozenset(NumberE164(r["number_e164"]) for r in blocked_rows),
            keyterms=tuple(r["display_name"] for r in keyterm_rows),
            version=version,
            loaded_at=loaded_at,
            names=names,
            contacts_by_id={c.contact_id: c for c in contacts},
            org_index=org_index,
        )

    async def changes(self) -> AsyncIterator[None]:
        """Yields on connecting (changes may have been missed), then once per batch of
        notifications. A dropped connection is reopened at once; if that fails, the error
        is raised for the directory to retry later."""
        while True:
            feed: asyncio.Queue[bool] = asyncio.Queue()  # True: a change; False: connection lost
            connection = await connect_listener(self._target, LISTENER_APPLICATION_NAME)
            try:
                await _listen(connection, feed)
                yield
                while await take_batch(feed):
                    yield
            finally:
                if not connection.is_closed():
                    try:
                        await connection.close(timeout=_CLOSE_TIMEOUT_SECONDS)
                    except (OSError, asyncpg.PostgresError, TimeoutError):
                        connection.terminate()


async def _listen(connection: asyncpg.Connection, feed: asyncio.Queue[bool]) -> None:
    """Feed True per notification, and False once if the connection drops."""
    connection.add_termination_listener(lambda _: feed.put_nowait(False))
    await connection.add_listener(CHANNEL, lambda *_: feed.put_nowait(True))


async def take_batch(feed: asyncio.Queue[bool]) -> bool:
    """Wait for the next item, then take every queued one: True if they were all changes
    (one yield for the batch), False if the connection dropped anywhere in it."""
    is_connected = await feed.get()
    while not feed.empty():
        is_connected = feed.get_nowait() and is_connected
    return is_connected
