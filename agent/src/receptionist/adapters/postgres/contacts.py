"""ContactDirectory + ContactWriter + NameTokenStore over Postgres."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

import asyncpg

from receptionist.brain.ports.storage import (
    ContactEdit,
    ContactImportRow,
    ContactWriteResult,
    NameTokenEntry,
)
from receptionist.core.identity.keys import name_key
from receptionist.core.ids import ContactId, NumberE164
from receptionist.core.models import Contact
from receptionist.core.names import tokenize_name

TRIGRAM_MIN_SIMILARITY = 0.4

type Connection = asyncpg.pool.PoolConnectionProxy[asyncpg.Record]

_CONTACT_COLUMNS = """
  c.contact_id, c.display_name, c.aliases, c.relationship, c.tags, c.is_vip, c.notes,
  coalesce(
    c.spoken_form_override,
    (SELECT string_agg(coalesce(nt.spoken_form, initcap(cnt.token)), ' ' ORDER BY cnt.position)
       FROM contact_name_tokens cnt
       LEFT JOIN name_tokens nt ON nt.token = cnt.token AND nt.is_name
      WHERE cnt.contact_id = c.contact_id AND NOT cnt.is_alias),
    c.display_name
  ) AS spoken_name
"""


def _to_contact(row: asyncpg.Record) -> Contact:
    return Contact(
        ContactId(row["contact_id"]),
        row["display_name"],
        tuple(row["aliases"]),
        row["spoken_name"],
        row["relationship"],
        tuple(row["tags"]),
        row["is_vip"],
        row["notes"],
    )


async def upsert_contact_rows(
    connection: Connection, rows: Sequence[ContactImportRow], *, new_only: bool = False
) -> ContactWriteResult:
    """Insert new contacts; a row whose number is already saved updates that contact. Runs on
    the caller's connection and transaction (the import's own, or Reset to demo's)."""
    duplicates: list[NumberE164] = []
    imported = updated = 0
    claimed_this_batch: set[NumberE164] = set()
    for row in rows:
        reusable = [n for n in row.numbers_e164 if n not in claimed_this_batch]
        existing_id = await connection.fetchval(
            "SELECT contact_id FROM contact_phones WHERE number_e164 = ANY($1::text[]) LIMIT 1",
            reusable,
        )
        if new_only and existing_id is not None:
            raise ValueError("save_contact: calling number already belongs to a contact")
        if existing_id is None:
            contact_id = uuid.uuid4().hex
            await connection.execute(
                "INSERT INTO contacts (contact_id, display_name, relationship, tags,"
                " is_vip, notes) VALUES ($1, $2, $3, $4, $5, $6)",
                contact_id,
                row.display_name,
                row.relationship,
                list(row.tags),
                row.is_vip,
                row.notes,
            )
            imported += 1
        else:
            contact_id = existing_id
            await connection.execute(
                "UPDATE contacts SET display_name = $2, relationship = $3, tags = $4,"
                " is_vip = $5, notes = $6 WHERE contact_id = $1",
                contact_id,
                row.display_name,
                row.relationship,
                list(row.tags),
                row.is_vip,
                row.notes,
            )
            await connection.execute(
                "DELETE FROM contact_name_tokens WHERE contact_id = $1", contact_id
            )
            updated += 1
        tokens = tokenize_name(row.display_name).name_tokens
        await connection.executemany(
            "INSERT INTO contact_name_tokens (contact_id, position, token, phonetic_key)"
            " VALUES ($1, $2, $3, $4)",
            [(contact_id, i, token, name_key(token)) for i, token in enumerate(tokens)],
        )
        for number in row.numbers_e164:
            owner = await connection.fetchval(
                "INSERT INTO contact_phones (number_e164, contact_id, source)"
                " VALUES ($1, $2, 'import') ON CONFLICT (number_e164)"
                " DO UPDATE SET number_e164 = EXCLUDED.number_e164 RETURNING contact_id",
                number,
                contact_id,
            )
            if owner != contact_id:
                duplicates.append(number)
            else:
                claimed_this_batch.add(number)
    return ContactWriteResult(imported, updated, tuple(duplicates))


class PostgresContactBook:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def upsert_contacts(self, rows: Sequence[ContactImportRow]) -> ContactWriteResult:
        """Insert new contacts; a row whose number is already saved updates that contact."""
        async with self._pool.acquire() as connection, connection.transaction():
            return await upsert_contact_rows(connection, rows)

    async def set_vip(self, contact_id: ContactId, is_vip: bool) -> None:
        updated = await self._pool.fetchval(
            "UPDATE contacts SET is_vip = $2 WHERE contact_id = $1 RETURNING contact_id",
            contact_id,
            is_vip,
        )
        if updated is None:
            raise KeyError(f"no contact with id {contact_id}")

    async def update_contact(self, contact_id: ContactId, edit: ContactEdit) -> None:
        if not edit.display_name.strip():
            raise ValueError("display_name: a contact needs a name")
        display_name = edit.display_name.strip()
        override = (edit.spoken_form_override or "").strip() or None
        async with self._pool.acquire() as connection, connection.transaction():
            old_name = await connection.fetchval(
                "SELECT display_name FROM contacts WHERE contact_id = $1 FOR UPDATE", contact_id
            )
            if old_name is None:
                raise KeyError(f"no contact with id {contact_id}")
            await connection.execute(
                "UPDATE contacts SET display_name = $2, relationship = $3, tags = $4,"
                " is_vip = $5, notes = $6, spoken_form_override = $7 WHERE contact_id = $1",
                contact_id,
                display_name,
                edit.relationship,
                list(edit.tags),
                edit.is_vip,
                edit.notes,
                override,
            )
            if old_name != display_name:  # the name's tokens, rewritten as an import does
                await connection.execute(
                    "DELETE FROM contact_name_tokens WHERE contact_id = $1", contact_id
                )
                tokens = tokenize_name(display_name).name_tokens
                await connection.executemany(
                    "INSERT INTO contact_name_tokens (contact_id, position, token, phonetic_key)"
                    " VALUES ($1, $2, $3, $4)",
                    [(contact_id, i, token, name_key(token)) for i, token in enumerate(tokens)],
                )

    async def attach_number(self, contact_id: ContactId, number_e164: NumberE164) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            exists = await connection.fetchval(
                "SELECT 1 FROM contacts WHERE contact_id = $1", contact_id
            )
            if exists is None:
                raise KeyError(f"no contact with id {contact_id}")
            owner = await connection.fetchval(
                "SELECT contact_id FROM contact_phones WHERE number_e164 = $1", number_e164
            )
            if owner is not None and owner != contact_id:
                raise ValueError(f"number {number_e164} already belongs to another contact")
            await connection.execute(
                "INSERT INTO contact_phones (number_e164, contact_id, source)"
                " VALUES ($1, $2, 'learned') ON CONFLICT (number_e164) DO NOTHING",
                number_e164,
                contact_id,
            )

    async def find_by_number(self, number_e164: NumberE164) -> Contact | None:
        row = await self._pool.fetchrow(
            f"SELECT {_CONTACT_COLUMNS} FROM contacts c"
            " JOIN contact_phones p ON p.contact_id = c.contact_id WHERE p.number_e164 = $1",
            number_e164,
        )
        return _to_contact(row) if row else None

    async def find_by_name(self, name: str, limit: int = 10) -> list[Contact]:
        tokens = list(tokenize_name(name).name_tokens)
        if not tokens:  # Label-only names ("Mom"): exact display-name match.
            rows = await self._pool.fetch(
                f"SELECT {_CONTACT_COLUMNS} FROM contacts c"
                " WHERE lower(c.display_name) = $1 ORDER BY c.display_name LIMIT $2",
                " ".join(name.casefold().split()),
                limit,
            )
            return [_to_contact(r) for r in rows]
        keys = [name_key(t) for t in tokens]
        rows = await self._pool.fetch(
            f"""
            WITH claim AS (SELECT * FROM unnest($1::text[], $2::text[]) AS t(token, key)),
            devanagari AS (
              SELECT nt.phonetic_key AS key
                FROM name_tokens nt JOIN claim ON nt.devanagari = claim.token
            ),
            matches AS (
              SELECT cnt.contact_id, cnt.position,
                     max(similarity(cnt.token, claim.token)) AS best_similarity
                FROM contact_name_tokens cnt
                JOIN claim ON cnt.phonetic_key = claim.key
                          OR similarity(cnt.token, claim.token) > {TRIGRAM_MIN_SIMILARITY}
                          OR cnt.phonetic_key IN (SELECT key FROM devanagari)
               GROUP BY cnt.contact_id, cnt.position
            )
            SELECT {_CONTACT_COLUMNS}
              FROM contacts c
              JOIN (SELECT contact_id, count(*) AS matched, max(best_similarity) AS similarity
                      FROM matches GROUP BY contact_id) m ON m.contact_id = c.contact_id
             ORDER BY m.matched DESC, m.similarity DESC, c.display_name
             LIMIT $3
            """,
            tokens,
            keys,
            limit,
        )
        return [_to_contact(r) for r in rows]

    async def keyterms(self, limit: int) -> list[str]:
        rows = await self._pool.fetch(
            "SELECT display_name FROM contacts"
            " ORDER BY is_vip DESC, call_frequency DESC, display_name LIMIT $1",
            limit,
        )
        return [r["display_name"] for r in rows]

    async def known(self, tokens: Sequence[str]) -> set[str]:
        rows = await self._pool.fetch(
            "SELECT token FROM name_tokens WHERE token = ANY($1::text[])", list(tokens)
        )
        return {r["token"] for r in rows}

    async def devanagari_for(self, tokens: Sequence[str]) -> Mapping[str, str]:
        rows = await self._pool.fetch(
            "SELECT token, devanagari FROM name_tokens WHERE token = ANY($1::text[])"
            " AND devanagari IS NOT NULL AND devanagari <> ''",
            list(tokens),
        )
        return {r["token"]: r["devanagari"] for r in rows}

    async def save(self, entries: Sequence[NameTokenEntry]) -> None:
        await self._pool.executemany(
            """
            INSERT INTO name_tokens (token, is_name, devanagari, spoken_form, phonetic_key, source)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (token) DO UPDATE SET is_name = EXCLUDED.is_name,
              devanagari = EXCLUDED.devanagari, spoken_form = EXCLUDED.spoken_form,
              phonetic_key = EXCLUDED.phonetic_key, source = EXCLUDED.source
            """,
            [
                (e.token, e.is_name, e.devanagari, e.spoken_form, e.phonetic_key, e.source)
                for e in entries
            ],
        )

    async def update_forms(self, token: str, devanagari: str | None, spoken_form: str) -> None:
        if not spoken_form.strip():
            raise ValueError("spoken_form: a name token needs a spoken form")
        updated = await self._pool.fetchval(
            "UPDATE name_tokens SET devanagari = $2, spoken_form = $3, source = 'owner'"
            " WHERE token = $1 RETURNING token",
            token,
            (devanagari or "").strip() or None,
            spoken_form.strip(),
        )
        if updated is None:
            raise KeyError(f"no name token {token!r}")
