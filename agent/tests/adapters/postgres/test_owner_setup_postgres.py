"""The setup marker and VIP starring over Postgres (redesign spec §6, §8.3)."""

from __future__ import annotations

import asyncpg
import pytest

from receptionist.adapters.postgres.contacts import PostgresContactBook
from receptionist.adapters.postgres.owner import PostgresOwnerStore
from receptionist.brain.ports.storage import ContactImportRow
from receptionist.core.ids import ContactId, NumberE164
from tests.core.factories import OWNER


async def test_setup_marker_needs_a_profile_and_is_read_back(pg_pool: asyncpg.Pool) -> None:
    """Fails if setup can be marked complete with no owner, or the mark isn't stored, so Try
    it would show onboarding again after a reload (or the call screen for no owner)."""
    store = PostgresOwnerStore(pg_pool)
    assert await store.setup_completed_at() is None
    with pytest.raises(LookupError):
        await store.mark_setup_complete()
    await store.save_profile(OWNER)
    assert await store.setup_completed_at() is None
    await store.mark_setup_complete()
    assert await store.setup_completed_at() is not None


async def test_set_vip_changes_only_the_star(pg_pool: asyncpg.Pool) -> None:
    """Fails if starring a contact rewrites its other fields (a spoken-name fix would be lost)
    or an unknown contact is starred silently."""
    book = PostgresContactBook(pg_pool)
    await book.upsert_contacts(
        [ContactImportRow("Aai ❤️", (NumberE164("+919822041736"),), None, (), False, "note")]
    )
    contact = await book.find_by_number(NumberE164("+919822041736"))
    assert contact is not None
    await pg_pool.execute(
        "UPDATE contacts SET spoken_form_override = 'Aayi' WHERE contact_id = $1",
        contact.contact_id,
    )
    await book.set_vip(contact.contact_id, True)
    row = await pg_pool.fetchrow(
        "SELECT is_vip, notes, spoken_form_override FROM contacts WHERE contact_id = $1",
        contact.contact_id,
    )
    assert (row["is_vip"], row["notes"], row["spoken_form_override"]) == (True, "note", "Aayi")
    with pytest.raises(KeyError, match="nobody"):
        await book.set_vip(ContactId("nobody"), True)
