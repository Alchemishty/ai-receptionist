from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.brain.contact_import import import_contacts, parse_contacts_csv, parse_vcards
from receptionist.brain.ports.storage import JobKind, NameTokenEntry
from receptionist.core.ids import NumberE164

CSV = """name,phones,relationship,tags,is_vip,notes
Rahul Sharma,+91 99900 00101;099900 00111,friend,college;IIT batch,true,
Priya Nair,9990000104,,,,likes calls after 6
Bad Number,12,,,,
,9990000105,,,,
Amit Shah,9990000101,,,false,
"""


def test_import_reports_bad_numbers_and_missing_names() -> None:
    """Fails if malformed numbers or rows with no name are silently dropped."""
    parsed = parse_contacts_csv(CSV)
    assert [r.display_name for r in parsed.rows] == ["Rahul Sharma", "Priya Nair", "Amit Shah"]
    assert parsed.rows[0].numbers_e164 == (NumberE164("+919990000101"), NumberE164("+919990000111"))
    assert parsed.rows[0].is_vip and parsed.rows[0].tags == ("college", "IIT batch")
    messages = {e.row_number: e.message for e in parsed.errors}
    assert "12" in messages[4] and "name" in messages[5]


async def test_duplicate_number_across_contacts_reported() -> None:
    """Fails if a number shared by two contacts isn't surfaced to the owner."""
    stores = in_memory_stores()
    report = await import_contacts(
        parse_contacts_csv(CSV), stores.contacts, stores.contacts, stores.jobs
    )
    assert report.imported == 3
    assert report.duplicate_numbers == (NumberE164("+919990000101"),)
    assert len(report.errors) == 2
    amit = await stores.contacts.find_by_name("Amit Shah")
    assert [c.display_name for c in amit] == ["Amit Shah"]
    owner = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert owner is not None and owner.display_name == "Rahul Sharma"


async def test_only_unseen_tokens_queued_for_transliteration() -> None:
    """Fails if shared first or last names are sent to the LLM more than once."""
    stores = in_memory_stores()
    await stores.contacts.save(
        [
            NameTokenEntry("rahul", True, "राहुल", "Rahul", "rahul", "llm"),
            NameTokenEntry("sharma", True, "शर्मा", "Sharma", "sarm", "llm"),
        ]
    )
    csv = "name,phones\nRahul Sharma,9990000201\nRahul Verma,9990000202\nPriya Sharma,9990000203\n"
    report = await import_contacts(
        parse_contacts_csv(csv), stores.contacts, stores.contacts, stores.jobs
    )
    assert report.new_tokens == ("priya", "verma")
    job = await stores.jobs.claim_next()
    assert job is not None and job.kind is JobKind.TRANSLITERATE
    assert job.payload == {"tokens": "priya\nverma"}


async def test_label_tokens_never_queued() -> None:
    """Fails if 'Bhaiya' or 'Office' is transliterated as if it were a name."""
    stores = in_memory_stores()
    csv = "name,phones\nRahul Bhaiya,9990000301\nOffice Ramesh,9990000302\n"
    report = await import_contacts(
        parse_contacts_csv(csv), stores.contacts, stores.contacts, stores.jobs
    )
    assert set(report.new_tokens) == {"rahul", "ramesh"}


async def test_large_import_split_into_jobs_of_200_tokens() -> None:
    """Fails if one transliteration job carries more than one LLM batch of tokens."""
    stores = in_memory_stores()
    names = [f"Name{chr(97 + i // 26)}{chr(97 + i % 26)} Kumar" for i in range(450)]
    csv = "name,phones\n" + "\n".join(f"{n},99901{i:05d}" for i, n in enumerate(names))
    await import_contacts(parse_contacts_csv(csv), stores.contacts, stores.contacts, stores.jobs)
    sizes = []
    while (job := await stores.jobs.claim_next()) is not None:
        sizes.append(len(job.payload["tokens"].split("\n")))
    assert sizes == [200, 200, 51]


def test_vcard_parsed() -> None:
    """Fails if a phone export in vCard format can't be imported."""
    vcard = (
        "BEGIN:VCARD\nVERSION:3.0\nFN:Kavya Iyer\nTEL;TYPE=CELL:+91 99900 00401\n"
        "TEL;TYPE=WORK:099900 00402\nCATEGORIES:family,VIP\nNOTE:Cousin\nEND:VCARD\n"
        "BEGIN:VCARD\nVERSION:3.0\nFN:No Phone\nEND:VCARD\n"
    )
    parsed = parse_vcards(vcard)
    assert [r.display_name for r in parsed.rows] == ["Kavya Iyer"]
    assert parsed.rows[0].numbers_e164 == (NumberE164("+919990000401"), NumberE164("+919990000402"))
    assert parsed.rows[0].is_vip and parsed.rows[0].tags == ("family",)
    assert parsed.errors and "No Phone" in parsed.errors[0].message


def test_mock_contacts_seed_parses_cleanly() -> None:
    """Fails if the seed contacts file used by evals and the demo has bad rows."""
    from pathlib import Path

    seed = Path(__file__).resolve().parents[3] / "db" / "seed" / "mock_contacts.csv"
    parsed = parse_contacts_csv(seed.read_text(encoding="utf-8"))
    assert parsed.errors == ()
    assert len(parsed.rows) == 50
    assert sum(r.display_name.startswith("Rahul") for r in parsed.rows) == 4  # plus "Raahul School"
    assert sum(r.is_vip for r in parsed.rows) == 0  # VIPs are picked in onboarding


async def test_renamed_contact_queues_only_its_new_tokens() -> None:
    """Fails if renaming a contact leaves its new name untransliterated until the next import
    (it would be said in its romanised form), or re-sends tokens already stored."""
    from receptionist.brain.contact_import import edit_contact
    from receptionist.brain.ports.storage import ContactEdit

    stores = in_memory_stores()
    await stores.contacts.save([NameTokenEntry("rahul", True, "राहुल", "Rahul", "rahul", "llm")])
    csv = "name,phones\nRahul,9990000201\n"
    await import_contacts(parse_contacts_csv(csv), stores.contacts, stores.contacts, stores.jobs)
    contact = await stores.contacts.find_by_number(NumberE164("+919990000201"))
    assert contact is not None
    new_tokens = await edit_contact(
        contact.contact_id,
        ContactEdit("Rahul Khanna", None, (), False, None, None),
        stores.contacts,
        stores.contacts,
        stores.jobs,
    )
    assert new_tokens == ("khanna",)
    job = await stores.jobs.claim_next()
    assert job is not None and job.payload == {"tokens": "khanna"}
    renamed = await stores.contacts.find_by_number(NumberE164("+919990000201"))
    assert renamed is not None and renamed.display_name == "Rahul Khanna"
