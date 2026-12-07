"""Eval seed: a distinct owner and ~40 Indian contacts for deterministic eval runs.

The eval owner (Meera Iyer) is separate from the demo owner (Aditya) so eval and
demo data never interfere.  Contacts cover the dimensions golden cases need:
duplicates, VIPs, Devanagari names, multi-number entries, org tags.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from receptionist.brain.contact_import import ImportReport, ParsedContacts, import_contacts
from receptionist.brain.ports.storage import (
    BlockStore,
    ContactImportRow,
    ContactWriter,
    JobQueue,
    NameTokenStore,
    OwnerStore,
)
from receptionist.core.ids import NumberE164
from receptionist.core.models import (
    OwnerMode,
    OwnerProfile,
)


@dataclass(frozen=True)
class EvalSeed:
    owner: OwnerProfile
    contacts: tuple[ContactImportRow, ...]
    vip_names: tuple[str, ...]
    blocked_numbers: tuple[NumberE164, ...]


def eval_seed() -> EvalSeed:
    owner = OwnerProfile(
        display_name="Meera Iyer",
        spoken_name="Meera Iyer",
        pronoun_subject="she",
        pronoun_object="her",
        assistant_name="",
        mode=OwnerMode.NORMAL,
        delivery_instructions="Ask the caller to leave the package at the front desk.",
        delivery_faq="Office is on the 4th floor, Tower B. Parking in basement level 2.",
    )

    contacts: list[ContactImportRow] = [
        # --- Sharma family (duplicates) ---
        ContactImportRow(
            "Amit Sharma", (NumberE164("+919800100001"),), "husband", ("family",), True, None
        ),
        ContactImportRow(
            "Priya Sharma",
            (NumberE164("+919800100002"),),
            "mother-in-law",
            ("family",),
            False,
            None,
        ),
        ContactImportRow(
            "Rohan Sharma",
            (NumberE164("+919800100003"),),
            "brother-in-law",
            ("family",),
            False,
            None,
        ),
        # --- VIPs ---
        ContactImportRow(
            "Sunita Reddy",
            (NumberE164("+919800100004"),),
            "boss",
            ("work",),
            True,
            "Direct manager at TechCorp",
        ),
        ContactImportRow(
            "Dr. Ananya Bhat",
            (NumberE164("+919800100005"),),
            "doctor",
            ("health",),
            True,
            "Family physician",
        ),
        # --- Devanagari name variants ---
        ContactImportRow(
            "राहुल कुमार", (NumberE164("+919800100006"),), "colleague", ("work",), False, None
        ),
        ContactImportRow("प्रिया गुप्ता", (NumberE164("+919800100007"),), "friend", (), False, None),
        ContactImportRow(
            "अर्जुन सिंह", (NumberE164("+919800100008"),), "colleague", ("work",), False, None
        ),
        ContactImportRow("नीता पटेल", (NumberE164("+919800100009"),), None, (), False, None),
        # --- Multi-number contacts ---
        ContactImportRow(
            "Vikram Mehta",
            (NumberE164("+919800100010"), NumberE164("+919800100011")),
            "colleague",
            ("work",),
            False,
            None,
        ),
        ContactImportRow(
            "Kavita Joshi",
            (NumberE164("+919800100012"), NumberE164("+919800100013")),
            "friend",
            (),
            False,
            None,
        ),
        # --- Known callers for screening scenarios ---
        ContactImportRow(
            "Rajesh Nair",
            (NumberE164("+919800100014"),),
            "accountant",
            ("professional",),
            False,
            None,
        ),
        ContactImportRow(
            "Deepa Menon", (NumberE164("+919800100015"),), "lawyer", ("professional",), False, None
        ),
        ContactImportRow(
            "Sanjay Kapoor", (NumberE164("+919800100016"),), "neighbour", (), False, None
        ),
        ContactImportRow(
            "Lakshmi Venkatesh", (NumberE164("+919800100017"),), "aunt", ("family",), False, None
        ),
        ContactImportRow(
            "Karthik Rajan", (NumberE164("+919800100018"),), "college friend", (), False, None
        ),
        # --- Org-tagged contacts ---
        ContactImportRow(
            "Ravi Deshmukh",
            (NumberE164("+919800100019"),),
            None,
            ("TechCorp",),
            False,
            "Works in the same team",
        ),
        ContactImportRow(
            "Meghna Pillai", (NumberE164("+919800100020"),), None, ("TechCorp",), False, None
        ),
        ContactImportRow(
            "Arun Chatterjee", (NumberE164("+919800100021"),), None, ("Infosys",), False, None
        ),
        # --- Delivery / courier contacts ---
        ContactImportRow(
            "Swiggy Delivery", (NumberE164("+919800100022"),), None, ("delivery",), False, None
        ),
        ContactImportRow(
            "Amazon Delivery", (NumberE164("+919800100023"),), None, ("delivery",), False, None
        ),
        # --- More general contacts ---
        ContactImportRow(
            "Pooja Saxena", (NumberE164("+919800100024"),), "school friend", (), False, None
        ),
        ContactImportRow(
            "Nikhil Verma", (NumberE164("+919800100025"),), "gym trainer", (), False, None
        ),
        ContactImportRow(
            "Sneha Rao", (NumberE164("+919800100026"),), "colleague", ("work",), False, None
        ),
        ContactImportRow(
            "Manish Tiwari", (NumberE164("+919800100027"),), "cousin", ("family",), False, None
        ),
        ContactImportRow(
            "Anita Desai", (NumberE164("+919800100028"),), "neighbour", (), False, None
        ),
        ContactImportRow(
            "Suresh Kulkarni", (NumberE164("+919800100029"),), "plumber", ("services",), False, None
        ),
        ContactImportRow(
            "Geeta Mishra", (NumberE164("+919800100030"),), "sister", ("family",), False, None
        ),
        ContactImportRow("Harish Gupta", (NumberE164("+919800100031"),), None, (), False, None),
        ContactImportRow(
            "Divya Krishnan", (NumberE164("+919800100032"),), "dentist", ("health",), False, None
        ),
        ContactImportRow(
            "Ramesh Babu", (NumberE164("+919800100033"),), "electrician", ("services",), False, None
        ),
        ContactImportRow(
            "Pallavi Deshpande", (NumberE164("+919800100034"),), "yoga teacher", (), False, None
        ),
        ContactImportRow(
            "Vishal Agarwal", (NumberE164("+919800100035"),), None, ("vendor",), False, None
        ),
        ContactImportRow(
            "Swati Bhatt", (NumberE164("+919800100036"),), "colleague", ("work",), False, None
        ),
        ContactImportRow(
            "Mohan Das", (NumberE164("+919800100037"),), "driver", ("services",), False, None
        ),
        ContactImportRow(
            "Rekha Srinivasan", (NumberE164("+919800100038"),), "mother", ("family",), False, None
        ),
        ContactImportRow(
            "Ajay Pandey",
            (NumberE164("+919800100039"),),
            "insurance agent",
            ("professional",),
            False,
            None,
        ),
        ContactImportRow(
            "Nandini Iyer", (NumberE164("+919800100040"),), "cousin", ("family",), False, None
        ),
        ContactImportRow(
            "Prakash Jain", (NumberE164("+919800100041"),), None, ("vendor",), False, None
        ),
        ContactImportRow(
            "Bhavna Shah", (NumberE164("+919800100042"),), "neighbour", (), False, None
        ),
    ]

    vip_names = ("Amit Sharma", "Sunita Reddy", "Dr. Ananya Bhat")

    return EvalSeed(
        owner=owner,
        contacts=tuple(contacts),
        vip_names=vip_names,
        blocked_numbers=(NumberE164("+919800200002"),),  # golden case cap-blocked-reject
    )


async def seed_eval_data(
    owner_store: OwnerStore,
    writer: ContactWriter,
    tokens: NameTokenStore,
    jobs: JobQueue,
    blocks: BlockStore,
) -> ImportReport:
    """Reset the owner profile, block the seed's blocked numbers and import eval contacts.
    Returns the import report."""
    seed = eval_seed()
    await owner_store.save_profile(seed.owner)
    for number in seed.blocked_numbers:
        await blocks.block(number, None)
    rows_with_vips = tuple(
        replace(row, is_vip=True) if row.display_name in seed.vip_names else row
        for row in seed.contacts
    )
    parsed = ParsedContacts(rows_with_vips, ())
    return await import_contacts(parsed, writer, tokens, jobs)
