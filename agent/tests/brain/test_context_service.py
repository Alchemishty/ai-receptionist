import asyncio
import time
from dataclasses import replace

from receptionist.adapters.fakes.call_runtime import FakeClock
from receptionist.adapters.fakes.directory import InMemoryDirectorySource
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.system_notices import RecordingSystemNotices
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.context_service import BRAND_KEYTERMS, ContextService
from receptionist.brain.directory import Directory
from receptionist.brain.ports.storage import (
    ContactImportRow,
    EntryPoint,
    NameTokenEntry,
)
from receptionist.core.config import TimeoutConfig
from receptionist.core.greeting import greeting
from receptionist.core.ids import CallId, NumberE164, RuleId
from receptionist.core.models import (
    NumberMemory,
    Resolution,
    Rule,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.triage.grant import CallbackGreeting
from tests.core.factories import OWNER

RAHUL_NUMBER = NumberE164("+919990000101")
UNKNOWN_NUMBER = NumberE164("+919990000777")


async def _stores() -> InMemoryStores:
    stores = in_memory_stores()
    await stores.owner.save_profile(OWNER)
    await stores.contacts.upsert_contacts(
        [
            ContactImportRow("Rahul Sharma", (RAHUL_NUMBER,), "friend", (), False, None),
            ContactImportRow("Priya Nair", (NumberE164("+919990000104"),), None, (), True, None),
        ]
    )
    return stores


async def _service(stores: InMemoryStores, timeouts: TimeoutConfig | None = None) -> ContextService:
    """A service over a directory loaded once from the stores as they are now."""
    timeouts = timeouts or TimeoutConfig()
    directory = Directory(
        InMemoryDirectorySource(stores), FakeClock(), timeouts, RecordingSystemNotices()
    )
    assert await directory.refresh_once()
    return ContextService(directory, stores.memory, timeouts, RecordingTracer())


def _rule(rule_id: str, scope: RuleScope, target: str, action: RuleAction) -> Rule:
    return Rule(RuleId(rule_id), scope, target, action, "", RuleStatus.ACTIVE, "owner", None)


async def _hang_memory(number: NumberE164) -> NumberMemory | None:
    await asyncio.Event().wait()
    return None


async def test_saved_number_resolves_contact() -> None:
    """Fails if a saved contact's number isn't recognised at ring time."""
    stores = await _stores()
    caller_file = await (await _service(stores)).build_caller_file("099900 00101")
    assert caller_file.contact is not None and caller_file.contact.display_name == "Rahul Sharma"
    assert caller_file.number_e164 == RAHUL_NUMBER
    assert caller_file.missing == frozenset() and not caller_file.is_degraded


async def test_caller_file_records_snapshot_version() -> None:
    """Fails if a call's caller file doesn't say which directory snapshot it came from, so a
    decision made on a stale directory can't be traced."""
    caller_file = await (await _service(await _stores())).build_caller_file("+919990000101")
    assert caller_file.snapshot_version == "fake-1"


async def test_manual_block_sets_is_blocked() -> None:
    """Fails if a number on the owner's manual block list is answered at ring time."""
    stores = await _stores()
    await stores.blocks.block(RAHUL_NUMBER, None)
    assert (await (await _service(stores)).build_caller_file("+919990000101")).is_blocked


async def test_decline_rule_is_not_a_ring_time_block() -> None:
    """Fails if a Decline rule stops the call before it's answered: only the manual block is
    never answered; a declined caller hears the polite closing line."""
    stores = await _stores()
    rahul = await stores.contacts.find_by_number(RAHUL_NUMBER)
    assert rahul is not None
    await stores.rules.save(_rule("c1", RuleScope.CONTACT, rahul.contact_id, RuleAction.DECLINE))
    caller_file = await (await _service(stores)).build_caller_file("+919990000101")
    assert not caller_file.is_blocked
    assert [r.rule_id for r in caller_file.contact_rules] == ["c1"]


async def test_number_block_survives_database_down() -> None:
    """M4. Fails if a blocked number is answered while the database is down (a reload and the
    number-memory read both hang), or if the hung read delays the decision past its budget:
    the block comes from the snapshot in memory."""
    stores = await _stores()
    await stores.blocks.block(UNKNOWN_NUMBER, None)
    timeouts = TimeoutConfig()
    source = InMemoryDirectorySource(stores)
    directory = Directory(source, FakeClock(), timeouts, RecordingSystemNotices())
    await directory.start()
    try:
        source.mode = "hang"
        source.notify()  # a reload now hangs on the source
        stores.memory.get = _hang_memory  # type: ignore[method-assign]  # test swaps a store method to inject a hang
        service = ContextService(directory, stores.memory, timeouts, RecordingTracer())
        began = time.monotonic()
        async with asyncio.timeout(1):  # a regression fails instead of hanging the suite
            caller_file = await service.build_caller_file("+919990000777")
        elapsed_ms = (time.monotonic() - began) * 1000
    finally:
        await directory.close()
    assert caller_file.is_blocked
    assert caller_file.missing == frozenset({"memory"})
    assert elapsed_ms < timeouts.number_facts_ms + 50


async def test_contact_recognised_when_number_facts_time_out() -> None:
    """Fails if a slow number-memory read throws away what the snapshot knows: the saved
    contact must still be recognised, with only the memory marked missing."""
    stores = await _stores()
    stores.memory.get = _hang_memory  # type: ignore[method-assign]  # test swaps a store method to inject a hang
    service = await _service(stores)
    async with asyncio.timeout(1):  # a regression fails instead of hanging the suite
        caller_file = await service.build_caller_file("+919990000101")
    assert caller_file.missing == frozenset({"memory"})
    assert caller_file.contact is not None and caller_file.contact.display_name == "Rahul Sharma"
    assert caller_file.memory is None and caller_file.is_degraded


async def test_number_facts_error_marks_memory_missing() -> None:
    """Fails if a failing number-memory read stops the call before the greeting instead of
    marking the memory missing (C2)."""
    stores = await _stores()

    async def broken(number: NumberE164) -> NumberMemory | None:
        raise ConnectionError("db down")

    stores.memory.get = broken  # type: ignore[method-assign]  # test swaps a store method to inject a failure
    caller_file = await (await _service(stores)).build_caller_file("+919990000101")
    assert caller_file.missing == frozenset({"memory"}) and caller_file.contact is not None


async def test_unparseable_number_is_unknown_caller() -> None:
    """Fails if a bad caller ID aborts the call instead of continuing as unknown."""
    caller_file = await (await _service(await _stores())).build_caller_file("private")
    assert caller_file.number_e164 is None and caller_file.contact is None
    assert caller_file.raw_number == "private" and caller_file.missing == frozenset()


async def test_pending_message_sets_repeat_caller_flag() -> None:
    """Fails if a repeat caller's unseen message notice isn't visible to the policy as a
    pending message (Decision 5: pending comes from notices)."""
    from receptionist.brain.ports.storage import NewCall
    from receptionist.core.call.commands import CallEnded
    from receptionist.core.models import EndedBy
    from receptionist.core.triage.notices import NoticeOutcome, OwnerNotice
    from receptionist.core.triage.types import NoticeKind, PendingKind
    from tests.contracts.storage_contract import T0

    stores = await _stores()
    call_id = CallId("c-earlier")
    await stores.calls.create(
        NewCall(call_id, UNKNOWN_NUMBER, "x", None, "v1", T0, entry_point=EntryPoint.TEXT)
    )
    notice = OwnerNotice(
        "c-earlier:call",
        NoticeKind.MESSAGE,
        "m",
        UNKNOWN_NUMBER,
        (),
        None,
        (),
    )
    ended = CallEnded(
        Resolution.MESSAGE_SAVED,
        EndedBy.AGENT,
        T0,
        notices=NoticeOutcome((notice,), None),
        number_e164=UNKNOWN_NUMBER,
    )
    await stores.calls.finish_call(call_id, ended)
    caller_file = await (await _service(stores)).build_caller_file("+919990000777")
    assert caller_file.memory is not None and caller_file.memory.pending is PendingKind.MESSAGE


async def test_word_rules_reach_every_caller_file() -> None:
    """Fails if an active word rule is missing from a caller file (any caller may say the
    word), or a company link learned by post-call blocks the number."""
    stores = await _stores()
    org = await stores.orgs.get_or_create("Acme Loans")
    await stores.orgs.link_number(org.org_id, UNKNOWN_NUMBER)
    await stores.rules.save(_rule("w1", RuleScope.WORD, "acme loans", RuleAction.DECLINE))
    caller_file = await (await _service(stores)).build_caller_file("+919990000777")
    assert [r.rule_id for r in caller_file.word_rules] == ["w1"]
    assert not caller_file.is_blocked


async def test_keyterms_capped_at_100_and_include_owner_and_brands() -> None:
    """Fails if the STT keyterm list overflows or misses the owner, contact or brand names."""
    stores = await _stores()
    await stores.contacts.upsert_contacts(
        [
            ContactImportRow(
                f"Person {i}", (NumberE164(f"+91999001{i:04d}"),), None, (), False, None
            )
            for i in range(150)
        ]
    )
    keyterms = (await (await _service(stores)).build_caller_file("+919990000101")).keyterms
    assert len(keyterms) == 100
    assert keyterms[:2] == (OWNER.spoken_name, "Rahul Sharma")
    assert set(BRAND_KEYTERMS) <= set(keyterms)
    assert len(set(keyterms)) == len(keyterms)


def test_greeting_contains_ai_disclosure_and_owner_name() -> None:
    """Fails if the first utterance doesn't say it's an AI assistant (A5)."""
    from tests.core.factories import caller_file

    text = greeting(caller_file(), callback=CallbackGreeting.NONE, language="en")
    assert "AI assistant" in text and "Asha" in text


def test_greeting_omits_caller_name() -> None:
    """Fails if the greeting says the caller's name (names are no longer spoken in TTS)."""
    from tests.core.factories import RAHUL_SHARMA, caller_file

    text = greeting(caller_file(RAHUL_SHARMA), CallbackGreeting.NONE, "en")
    assert "Rahul" not in text
    assert text.startswith("This is Asha's AI assistant")


def test_greeting_uses_owner_pronoun() -> None:
    """Fails if the owner's pronouns are hard-coded in the greeting's disclosure."""
    from tests.core.factories import caller_file

    they_owner = replace(OWNER, pronoun_subject="they", pronoun_object="them")
    assert "answering for them" in greeting(
        caller_file(owner=they_owner), CallbackGreeting.NONE, "en"
    )


async def test_missing_facts_logged() -> None:
    """Decision 12. Fails if a hung number-facts read doesn't mark the memory missing, or
    isn't logged once as `number_facts_missing` with how long it waited, so how often a grant
    can't be seen goes unwatched."""
    import structlog

    stores = await _stores()
    stores.memory.get = _hang_memory  # type: ignore[method-assign]  # a hung read
    timeouts = TimeoutConfig(number_facts_ms=20)
    with structlog.testing.capture_logs() as logs:
        caller_file = await (await _service(stores, timeouts)).build_caller_file("+919990000777")
    assert caller_file.missing == frozenset({"memory"})
    missing = [r for r in logs if r["event"] == "number_facts_missing"]
    assert len(missing) == 1 and missing[0]["elapsed_ms"] == 20


async def test_devanagari_contact_keyterm_sent_in_its_romanised_form() -> None:
    """Fails if a contact saved only in Devanagari ("अंजलि शर्मा") reaches the caller file's
    keyterms in Devanagari, which the voice side must drop (vfix), instead of the romanised
    spoken form the name index holds (vfix review M1)."""
    stores = await _stores()
    await stores.contacts.upsert_contacts(
        [ContactImportRow("अंजलि शर्मा", (NumberE164("+919990000107"),), None, (), False, None)]
    )
    await stores.contacts.save(
        [
            NameTokenEntry("अंजलि", True, "अंजलि", "Anjali", "anjali", "llm"),
            NameTokenEntry("शर्मा", True, "शर्मा", "Sharma", "sharma", "llm"),
        ]
    )
    keyterms = (await (await _service(stores)).build_caller_file("+919990000107")).keyterms
    assert "Anjali Sharma" in keyterms
    assert "अंजलि शर्मा" not in keyterms


async def test_caller_file_lists_family_contacts_for_the_screener() -> None:
    """Fails if family-tagged contacts don't reach the caller file, so the screener can't
    tell a call for the owner's son from a call for a stranger; or if non-family contacts
    are listed as people callers may ask for."""
    stores = await _stores()
    await stores.contacts.upsert_contacts(
        [
            ContactImportRow(
                "Aarav Rao", (NumberE164("+919990000105"),), "son", ("Family",), False, None
            ),
            ContactImportRow(
                "Neha Rao", (NumberE164("+919990000106"),), None, ("family",), False, None
            ),
        ]
    )
    caller_file = await (await _service(stores)).build_caller_file(str(UNKNOWN_NUMBER))
    assert caller_file.family_names == ("Aarav Rao (son)", "Neha Rao")
