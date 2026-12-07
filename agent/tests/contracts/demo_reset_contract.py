"""DemoReset scenarios shared by its in-memory fake and Postgres adapter."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Protocol

import pytest

from receptionist.brain.onboarding import demo_seed
from receptionist.brain.ports.call_admission import CallAdmission
from receptionist.brain.ports.demo_reset import CallLive, DemoReset
from receptionist.brain.ports.storage import (
    CallStore,
    ContactDirectory,
    ContactImportRow,
    ContactWriter,
    DeadJob,
    EntryPoint,
    JobKind,
    JobQueue,
    NameTokenEntry,
    NameTokenStore,
    NewCall,
    OwnerStore,
)
from receptionist.core.call_admission import CallTransport, SlotPhase
from receptionist.core.ids import CallId, NumberE164


class ResetStores(Protocol):
    owner: OwnerStore
    contacts: ContactDirectory
    calls: CallStore
    jobs: JobQueue


async def contract_reset_replaces_contacts_and_clears_owner(
    reset: DemoReset, stores: ResetStores, writer: ContactWriter, tokens: NameTokenStore
) -> None:
    """Fails if reset upserts over old contacts, keeps the owner profile (it must return to
    onboarding, redesign spec §8.3), or discards pronunciation and other jobs."""
    await stores.owner.save_profile(demo_seed().owner)
    await stores.owner.mark_setup_complete()
    old_number = NumberE164("+919990000777")
    await writer.upsert_contacts(
        [ContactImportRow("Old Friend", (old_number,), None, (), False, None)]
    )
    await tokens.save([NameTokenEntry("zorawar", True, None, "Zorawar", "SRWR", "owner")])
    await stores.jobs.enqueue(JobKind.POST_CALL, {"call_id": "old-call"})
    kept_job = await stores.jobs.enqueue(JobKind.TRANSLITERATE, {"tokens": "zorawar"})
    contacts = demo_seed().contacts
    result = await reset.reset(contacts.rows)
    assert result.imported == len(contacts.rows)
    with pytest.raises(LookupError):
        await stores.owner.get_profile()
    assert await stores.owner.setup_completed_at() is None
    assert await stores.contacts.find_by_number(old_number) is None
    first_number = contacts.rows[0].numbers_e164[0]
    contact = await stores.contacts.find_by_number(first_number)
    assert contact is not None and contact.display_name == contacts.rows[0].display_name
    assert await tokens.known(["zorawar"]) == {"zorawar"}
    job = await stores.jobs.claim_next()
    assert job is not None and not isinstance(job, DeadJob) and job.job_id == kept_job
    assert await stores.jobs.claim_next() is None


async def contract_reset_refuses_live_call(
    reset: DemoReset, stores: ResetStores, writer: ContactWriter, tokens: NameTokenStore
) -> None:
    """Fails if a live call can be erased, or a refusal changes the owner's profile."""
    owner, contacts = demo_seed().owner, demo_seed().contacts
    await stores.owner.save_profile(owner)
    await stores.calls.create(
        NewCall(CallId("live"), None, "anon", None, "v1", datetime.now(UTC), EntryPoint.TEXT)
    )
    with pytest.raises(CallLive, match="live"):
        await reset.reset(contacts.rows)
    assert await stores.owner.get_profile() == owner
    assert (await stores.calls.load_for_post_call(CallId("live"))).call.call_id == "live"


async def contract_reset_clears_crashed_call(
    reset: DemoReset, stores: ResetStores, writer: ContactWriter, tokens: NameTokenStore
) -> None:
    """Fails if an unfinished crashed call blocks reset forever or survives it."""
    await stores.calls.create(
        NewCall(
            CallId("crashed"),
            None,
            "anon",
            None,
            "v1",
            datetime.now(UTC) - timedelta(minutes=31),
            EntryPoint.TEXT,
        )
    )
    contacts = demo_seed().contacts
    await reset.reset(contacts.rows)
    with pytest.raises(KeyError, match="crashed"):
        await stores.calls.load_for_post_call(CallId("crashed"))


CONTRACTS = [
    contract_reset_replaces_contacts_and_clears_owner,
    contract_reset_refuses_live_call,
    contract_reset_clears_crashed_call,
]


# Reset and call capacity (Plan 3d Task 2). Each runner builds the reset over the same
# capacity store the calls use; admission configs here allow two slots and a short TTL.
ADMISSION_TTL_SECONDS = 0.3


async def _owner_and_kept_contact(stores: ResetStores, writer: ContactWriter) -> NumberE164:
    """A contact and an old (crashed, so not live) call a successful reset would clear."""
    owner = demo_seed().owner
    await stores.owner.save_profile(owner)
    kept = NumberE164("+919990000778")
    await writer.upsert_contacts([ContactImportRow("Still Here", (kept,), None, (), False, None)])
    started = datetime.now(UTC) - timedelta(minutes=31)
    await stores.calls.create(
        NewCall(CallId("old-call"), None, "anon", None, "v1", started, EntryPoint.TEXT)
    )
    return kept


async def _assert_nothing_cleared(stores: ResetStores, kept: NumberE164) -> None:
    assert await stores.contacts.find_by_number(kept) is not None
    assert (await stores.calls.load_for_post_call(CallId("old-call"))).call.call_id == "old-call"


async def contract_reset_refuses_pending_voice_ticket(
    reset: DemoReset, admission: CallAdmission, stores: ResetStores, writer: ContactWriter
) -> None:
    """Fails if Reset to demo runs while a voice ticket is pending (its call hasn't created
    a calls row yet, so the live-call check alone can't see it), or clears anything first."""
    kept = await _owner_and_kept_contact(stores, writer)
    await admission.reserve(CallTransport.VOICE_ROOM)
    contacts = demo_seed().contacts
    with pytest.raises(CallLive, match="slot 1"):
        await reset.reset(contacts.rows)
    await _assert_nothing_cleared(stores, kept)


async def contract_reset_refuses_active_slot(
    reset: DemoReset, admission: CallAdmission, stores: ResetStores, writer: ContactWriter
) -> None:
    """Fails if a claimed call's slot doesn't block the reset (the call's rows would be
    erased under it)."""
    kept = await _owner_and_kept_contact(stores, writer)
    permit = await admission.reserve(CallTransport.TEXT_WEB)
    await admission.claim(permit.permit_id, "session-1")
    contacts = demo_seed().contacts
    with pytest.raises(CallLive, match="slot 1"):
        await reset.reset(contacts.rows)
    await _assert_nothing_cleared(stores, kept)


async def contract_reset_ignores_lapsed_ticket_and_keeps_capacity(
    reset: DemoReset, admission: CallAdmission, stores: ResetStores, writer: ContactWriter
) -> None:
    """Fails if a lapsed, never-claimed ticket blocks the reset, or the reset clears the
    capacity slots themselves (resetting a cap counter, or deleting the rows)."""
    await admission.reserve(CallTransport.VOICE_ROOM)
    await asyncio.sleep(ADMISSION_TTL_SECONDS + 0.2)
    contacts = demo_seed().contacts
    await reset.reset(contacts.rows)
    first = await admission.reserve(CallTransport.TEXT_WEB)
    await admission.claim(first.permit_id, "session-after-reset")
    await admission.reserve(CallTransport.VOICE_ROOM)
    assert [s.phase for s in await admission.slots()] == [SlotPhase.ACTIVE, SlotPhase.RESERVED]


ADMISSION_CONTRACTS = [
    contract_reset_refuses_pending_voice_ticket,
    contract_reset_refuses_active_slot,
    contract_reset_ignores_lapsed_ticket_and_keeps_capacity,
]
