"""OwnerStore over the single-row owner_profile table."""

from __future__ import annotations

from datetime import datetime

import asyncpg

from receptionist.core.models import OwnerMode, OwnerProfile
from receptionist.core.triage.types import ModeSource


def to_owner_profile(row: asyncpg.Record | None) -> OwnerProfile:
    """The owner_profile row as a profile. Raises LookupError when no profile is saved."""
    if row is None:
        raise LookupError("no owner profile saved; complete onboarding or run receptionist-seed")
    return OwnerProfile(
        row["display_name"],
        row["spoken_name"],
        row["pronoun_subject"],
        row["pronoun_object"],
        row["assistant_name"],
        OwnerMode(row["mode"]),
        row["delivery_instructions"],
        row["delivery_faq"],
        ModeSource(row["mode_source"]),
        row["mode_expires_at"],
    )


async def upsert_profile(
    connection: asyncpg.pool.PoolConnectionProxy[asyncpg.Record] | asyncpg.Pool,
    profile: OwnerProfile,
) -> None:
    """Save the one owner profile row (insert or replace every field), on the caller's
    connection or pool (Reset to demo writes it inside its transaction)."""
    await connection.execute(
        """
        INSERT INTO owner_profile (id, display_name, spoken_name, pronoun_subject,
          pronoun_object, assistant_name, mode, delivery_instructions, delivery_faq,
          mode_source, mode_expires_at, updated_at)
        VALUES (1, $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, now())
        ON CONFLICT (id) DO UPDATE SET display_name = EXCLUDED.display_name,
          spoken_name = EXCLUDED.spoken_name, pronoun_subject = EXCLUDED.pronoun_subject,
          pronoun_object = EXCLUDED.pronoun_object, assistant_name = EXCLUDED.assistant_name,
          mode = EXCLUDED.mode, delivery_instructions = EXCLUDED.delivery_instructions,
          delivery_faq = EXCLUDED.delivery_faq, mode_source = EXCLUDED.mode_source,
          mode_expires_at = EXCLUDED.mode_expires_at, updated_at = now()
        """,
        profile.display_name,
        profile.spoken_name,
        profile.pronoun_subject,
        profile.pronoun_object,
        profile.assistant_name,
        profile.mode.value,
        profile.delivery_instructions,
        profile.delivery_faq,
        profile.mode_source.value,
        profile.mode_expires_at,
    )


class PostgresOwnerStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def get_profile(self) -> OwnerProfile:
        return to_owner_profile(
            await self._pool.fetchrow("SELECT * FROM owner_profile WHERE id = 1")
        )

    async def save_answers(self, answers: OwnerProfile) -> OwnerProfile:
        row = await self._pool.fetchrow(
            """
            INSERT INTO owner_profile (id, display_name, spoken_name, pronoun_subject,
              pronoun_object, assistant_name, mode, delivery_instructions, delivery_faq)
            VALUES (1, $1, $2, $3, $4, $5, 'normal', $6, $7)
            ON CONFLICT (id) DO UPDATE SET display_name = EXCLUDED.display_name,
              spoken_name = EXCLUDED.spoken_name, pronoun_subject = EXCLUDED.pronoun_subject,
              pronoun_object = EXCLUDED.pronoun_object, assistant_name = EXCLUDED.assistant_name,
              delivery_instructions = EXCLUDED.delivery_instructions,
              delivery_faq = EXCLUDED.delivery_faq, updated_at = now()
            RETURNING *
            """,
            answers.display_name,
            answers.spoken_name,
            answers.pronoun_subject,
            answers.pronoun_object,
            answers.assistant_name,
            answers.delivery_instructions,
            answers.delivery_faq,
        )
        return to_owner_profile(row)

    async def save_profile(self, profile: OwnerProfile) -> None:
        await upsert_profile(self._pool, profile)

    async def create_if_absent(self, profile: OwnerProfile) -> bool:
        created = await self._pool.fetchval(
            """
            INSERT INTO owner_profile (id, display_name, spoken_name, pronoun_subject,
              pronoun_object, assistant_name, mode, delivery_instructions, delivery_faq,
              mode_source, mode_expires_at, updated_at)
            VALUES (1, $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, now())
            ON CONFLICT (id) DO NOTHING RETURNING id
            """,
            profile.display_name,
            profile.spoken_name,
            profile.pronoun_subject,
            profile.pronoun_object,
            profile.assistant_name,
            profile.mode.value,
            profile.delivery_instructions,
            profile.delivery_faq,
            profile.mode_source.value,
            profile.mode_expires_at,
        )
        return created is not None

    async def set_mode(
        self,
        mode: OwnerMode,
        source: ModeSource,
        expires_at: datetime | None,
        only_if_source: ModeSource | None,
    ) -> bool:
        if source is ModeSource.AUTO and expires_at is None:
            raise ValueError("an automatic owner mode needs mode_expires_at, or it never reverts")
        updated = await self._pool.fetchval(
            "UPDATE owner_profile SET mode = $1, mode_source = $2, mode_expires_at = $3,"
            " updated_at = now() WHERE id = 1 AND ($4::text IS NULL OR mode_source = $4)"
            " RETURNING id",
            mode.value,
            source.value,
            expires_at,
            only_if_source.value if only_if_source else None,
        )
        return updated is not None

    async def setup_completed_at(self) -> datetime | None:
        value: datetime | None = await self._pool.fetchval(
            "SELECT setup_completed_at FROM owner_profile WHERE id = 1"
        )
        return value

    async def mark_setup_complete(self) -> None:
        updated = await self._pool.fetchval(
            "UPDATE owner_profile SET setup_completed_at = now(), updated_at = now()"
            " WHERE id = 1 RETURNING id"
        )
        if updated is None:
            raise LookupError(
                "no owner profile saved; complete onboarding or run receptionist-seed"
            )
