import asyncpg
import pytest

from receptionist.adapters.fakes.directory import InMemoryDirectorySource
from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.adapters.postgres.contacts import PostgresContactBook
from receptionist.adapters.postgres.owner import PostgresOwnerStore
from receptionist.brain.ports.storage import ContactImportRow
from receptionist.core.ids import NumberE164
from tests.contracts import storage_contract as contracts
from tests.contracts.stores import Stores

pytestmark = pytest.mark.db

CONTACT_CONTRACTS = [
    contracts.contract_unknown_number_returns_none,
    contracts.contract_number_lookup_finds_contact,
    contracts.contract_duplicate_number_reported,
    contracts.contract_name_search_tolerates_spelling,
    contracts.contract_name_search_returns_all_same_first_names,
    contracts.contract_name_search_matches_devanagari,
    contracts.contract_keyterms_put_vips_first,
    contracts.contract_label_only_name_found_by_exact_display_name,
    contracts.contract_token_store_reports_known,
    contracts.contract_attach_number_links_new_number,
    contracts.contract_reimport_updates_instead_of_duplicating,
    contracts.contract_attach_number_rejects_number_owned_by_other,
    contracts.contract_owner_profile_roundtrip,
    contracts.contract_onboarding_answers_preserve_latest_owner_settings,
    contracts.contract_missing_owner_profile_raises,
]


@pytest.mark.parametrize("contract", CONTACT_CONTRACTS, ids=lambda c: c.__name__)
async def test_postgres_contact_stores_meet_contract(contract, pg_pool: asyncpg.Pool) -> None:  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
    """Fails if the Postgres contact, token or owner store drifts from the fakes' behaviour."""

    async def make() -> Stores:
        book = PostgresContactBook(pg_pool)
        await pg_pool.execute("TRUNCATE contacts, name_tokens, owner_profile CASCADE")
        fakes = in_memory_stores()
        return Stores(
            book,
            book,
            book,
            PostgresOwnerStore(pg_pool),
            fakes.rules,
            fakes.memory,
            fakes.calls,
            fakes.reviews,
            fakes.jobs,
            fakes.labels,
            fakes.orgs,
            fakes.notices,
            InMemoryDirectorySource(fakes),  # unused by these contracts
            fakes.learning,
            fakes.blocks,
        )

    await contract(make)


async def test_spoken_name_built_from_tokens(pg_pool: asyncpg.Pool) -> None:
    """Fails if a contact's spoken name ignores the verified pronunciation of its tokens."""
    from receptionist.brain.ports.storage import NameTokenEntry

    book = PostgresContactBook(pg_pool)
    await book.upsert_contacts(
        [ContactImportRow("Rahul Bhaiya", (NumberE164("+919990000501"),), None, (), False, None)]
    )
    await book.save([NameTokenEntry("rahul", True, "राहुल", "Raahul", "rahul", "owner")])
    contact = await book.find_by_number(NumberE164("+919990000501"))
    assert contact is not None and contact.spoken_name == "Raahul"


async def test_token_fix_reaches_every_contact_sharing_it(pg_pool: asyncpg.Pool) -> None:
    """Fails if the owner's fix of how "Rahul" is said changes one contact only, or doesn't
    reach the spoken name the call uses (spec §7.9: one fix, every contact sharing it); a
    contact's own spoken-form override still wins."""
    from receptionist.brain.ports.storage import ContactEdit, NameTokenEntry

    book = PostgresContactBook(pg_pool)
    await book.upsert_contacts(
        [
            ContactImportRow("Rahul Sharma", (NumberE164("+919990000101"),), None, (), False, None),
            ContactImportRow("Rahul Verma", (NumberE164("+919990000102"),), None, (), False, None),
            ContactImportRow("Rahul Gupta", (NumberE164("+919990000103"),), None, (), False, None),
        ]
    )
    await book.save([NameTokenEntry("rahul", True, "राहुल", "Rahul", "RL", "llm")])
    gupta = await book.find_by_number(NumberE164("+919990000103"))
    assert gupta is not None
    await book.update_contact(
        gupta.contact_id, ContactEdit("Rahul Gupta", None, (), False, None, "Rahool Gupta")
    )
    await book.update_forms("rahul", "राहूल", "Raahul")
    spoken = []
    for number in ("+919990000101", "+919990000102", "+919990000103"):
        contact = await book.find_by_number(NumberE164(number))
        assert contact is not None
        spoken.append(contact.spoken_name)
    assert spoken == ["Raahul Sharma", "Raahul Verma", "Rahool Gupta"]
