"""Tests for the eval seed: contacts, owner, and the seeding function."""

from __future__ import annotations

from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.core.config import PolicyConfig
from receptionist.core.ids import NumberE164
from receptionist.core.models import OwnerMode
from receptionist.evals.seed import eval_seed, seed_eval_data


class TestEvalSeed:
    def test_contact_count_at_least_40(self) -> None:
        """Fails if the seed has too few contacts for golden-case coverage."""
        seed = eval_seed()
        assert len(seed.contacts) >= 40

    def test_duplicate_family_names(self) -> None:
        """Fails if no family-name duplicates exist (needed for duplicate screening cases)."""
        seed = eval_seed()
        surnames: dict[str, int] = {}
        for contact in seed.contacts:
            parts = contact.display_name.split()
            if len(parts) >= 2:
                surname = parts[-1]
                surnames[surname] = surnames.get(surname, 0) + 1
        shared = [name for name, count in surnames.items() if count >= 2]
        assert len(shared) >= 1, f"no shared surnames among {len(seed.contacts)} contacts"

    def test_vips_present(self) -> None:
        """Fails if fewer than 2 VIPs are designated."""
        seed = eval_seed()
        assert len(seed.vip_names) >= 2
        names = {c.display_name for c in seed.contacts}
        for vip in seed.vip_names:
            assert vip in names, f"VIP {vip!r} not in contacts"

    def test_devanagari_names(self) -> None:
        """Fails if fewer than 3 contacts have Devanagari name characters."""
        seed = eval_seed()
        devanagari_count = sum(
            1 for c in seed.contacts if any("ऀ" <= ch <= "ॿ" for ch in c.display_name)
        )
        assert devanagari_count >= 3

    def test_multi_number_contacts(self) -> None:
        """Fails if no contact has multiple phone numbers (new-number test cases)."""
        seed = eval_seed()
        multi = [c for c in seed.contacts if len(c.numbers_e164) >= 2]
        assert len(multi) >= 2

    def test_owner_is_not_demo(self) -> None:
        """Fails if the eval owner is the same as the demo owner (Aditya)."""
        seed = eval_seed()
        assert seed.owner.display_name != "Aditya"
        assert "aditya" not in seed.owner.display_name.lower()

    def test_owner_mode_is_normal(self) -> None:
        """Fails if the eval owner isn't in normal mode (eval baseline)."""
        seed = eval_seed()
        assert seed.owner.mode is OwnerMode.NORMAL

    def test_all_numbers_unique(self) -> None:
        """Fails if two contacts share a phone number (import would reject duplicates)."""
        seed = eval_seed()
        seen: set[str] = set()
        for contact in seed.contacts:
            for number in contact.numbers_e164:
                assert number not in seen, f"duplicate number {number}"
                seen.add(number)


async def test_seed_eval_data_populates_stores() -> None:
    """Fails if seed_eval_data doesn't write the eval owner and contacts to stores."""
    stores = in_memory_stores(policy=PolicyConfig("test"), job_lease_seconds=60)
    report = await seed_eval_data(
        stores.owner, stores.contacts, stores.contacts, stores.jobs, stores.blocks
    )
    assert report.imported >= 40
    owner = await stores.owner.get_profile()
    assert owner.display_name == "Meera Iyer"
    keyterms = await stores.contacts.keyterms(limit=100)
    assert len(keyterms) > 0


async def test_seed_blocks_the_blocked_case_number() -> None:
    """Fails if the golden blocked-caller case (+919800200002) is answered because the seed
    never blocked its number (the review: the case could never pass)."""
    stores = in_memory_stores(policy=PolicyConfig("test"), job_lease_seconds=60)
    await seed_eval_data(stores.owner, stores.contacts, stores.contacts, stores.jobs, stores.blocks)
    assert [b.number_e164 for b in await stores.blocks.all()] == [NumberE164("+919800200002")]
    assert stores.rules.all_rules() == ()
