"""Owner notices, grants, holds and the mode step, written by `finish_call` (triage Task 9).
Every contract runs on the fakes and Postgres: `storage_contract.ALL_CONTRACTS` includes them."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from receptionist.brain.notices import NoticeService
from receptionist.brain.ports.storage import EntryPoint, MemoryUpdate, PermanentStorageError
from receptionist.core.call.commands import CallEnded
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import EndedBy, OwnerMode, OwnerProfile, Resolution
from receptionist.core.triage.grant import ClearGrant, KeepGrant, SetGrant
from receptionist.core.triage.notices import NoticeOutcome, OwnerNotice
from receptionist.core.triage.types import (
    DeclineHold,
    ForwardGrant,
    Importance,
    MessageBrief,
    ModeSource,
    Need,
    NoticeChoice,
    NoticeKind,
    PendingKind,
    Relationship,
)
from tests.contracts.stores import MakeStores, Stores

AT = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
NUMBER = "+919990000501"
RUNG = Importance(0.8, Relationship.SAVED_CONTACT, Need.ROUTINE, ("saved_contact",))
OWNER = OwnerProfile("Asha Rao", "Asha Rao", "she", "her", "Asha's assistant", OwnerMode.NORMAL, "")


def _notice(call_id: str, kind: NoticeKind) -> OwnerNotice:
    brief = MessageBrief("Ravi", "the invoice", NUMBER) if kind is NoticeKind.MESSAGE else None
    return OwnerNotice(f"{call_id}:call", kind, "text", NUMBER, (), brief, ())


async def _open(stores: Stores, call_id: str) -> CallId:
    from receptionist.brain.ports.storage import NewCall

    await stores.calls.create(
        NewCall(
            CallId(call_id), NumberE164(NUMBER), NUMBER, None, "v1", AT, entry_point=EntryPoint.TEXT
        )
    )
    return CallId(call_id)


def _ended(call_id: str, **overrides: object) -> CallEnded:
    base = CallEnded(Resolution.MESSAGE_SAVED, EndedBy.CALLER_HUNG_UP, AT, number_e164=NUMBER)
    del call_id
    return replace(base, **overrides)  # type: ignore[arg-type]  # CallEnded fields as kwargs


async def contract_finish_is_atomic(make: MakeStores) -> None:
    """Fails if a finish whose grant write fails (it names an unknown call) still writes its
    notice or call row, so a retry finds half a finish (spec §7.5: one transaction)."""
    stores = await make()
    call_id = await _open(stores, "c-atomic")
    bad = SetGrant(ForwardGrant(AT + timedelta(minutes=30), RUNG, CallId("no-such-call")))
    ended = _ended(
        "c-atomic",
        notices=NoticeOutcome((_notice("c-atomic", NoticeKind.MESSAGE),), None),
        grant_write=bad,
    )
    with pytest.raises(PermanentStorageError):
        await stores.calls.finish_call(call_id, ended)
    assert await stores.notices.list_unseen() == ()
    assert (await stores.calls.load_for_post_call(call_id)).call.resolution is None


async def contract_finish_twice_leaves_one_set_of_rows(make: MakeStores) -> None:
    """T5. Fails if a retried finish (the first committed, its reply lost) writes a second
    notice, or returns its mode notices again (they'd be pushed twice)."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    first, second = await _open(stores, "c-1"), await _open(stores, "c-2")
    declined = _ended("c-1", owner_declined_at=AT - timedelta(minutes=1))
    await stores.calls.finish_call(first, declined)
    ended = _ended(
        "c-2",
        notices=NoticeOutcome((_notice("c-2", NoticeKind.MESSAGE),), None),
        owner_declined_at=AT,
    )
    once = await stores.calls.finish_call(second, ended)
    twice = await stores.calls.finish_call(second, ended)
    assert [n.kind for n in once.mode_notices] == [NoticeKind.MODE_CHANGED]
    assert twice.mode_notices == ()
    kinds = sorted(n.kind.value for n in await stores.notices.list_unseen())
    assert kinds == ["message", "mode_changed"]


async def contract_missing_facts_leave_grant_untouched(make: MakeStores) -> None:
    """Review Focus 3. Fails if a finish with `KeepGrant` (the facts read timed out) changes
    the stored grant (Decision 12)."""
    stores = await make()
    granting, callback = await _open(stores, "c-g"), await _open(stores, "c-cb")
    grant = ForwardGrant(AT + timedelta(minutes=30), RUNG, granting)
    await stores.calls.finish_call(granting, _ended("c-g", grant_write=SetGrant(grant)))
    await stores.calls.finish_call(callback, _ended("c-cb", grant_write=KeepGrant()))
    memory = await stores.memory.get(NumberE164(NUMBER))
    assert memory is not None and memory.forward_grant == grant
    await stores.calls.finish_call(callback, _ended("c-cb", grant_write=ClearGrant()))
    cleared = await stores.memory.get(NumberE164(NUMBER))
    assert cleared is not None and cleared.forward_grant is None


async def contract_mode_step_race_steps_once(make: MakeStores) -> None:
    """T6. Fails if two finishes with owner declines a minute apart, run at once, step the
    mode twice or neither: exactly one `mode_changed` notice, `mode_source=auto`, and exactly
    one finish reports it."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    first, second = await _open(stores, "c-a"), await _open(stores, "c-b")
    results = await asyncio.gather(
        stores.calls.finish_call(first, _ended("c-a", owner_declined_at=AT - timedelta(minutes=1))),
        stores.calls.finish_call(second, _ended("c-b", owner_declined_at=AT)),
    )
    reported = [r for r in results if r.mode_notices]
    assert len(reported) == 1
    changed = [n for n in await stores.notices.list_unseen() if n.kind is NoticeKind.MODE_CHANGED]
    assert len(changed) == 1
    owner = await stores.owner.get_profile()
    assert (owner.mode, owner.mode_source) == (OwnerMode.BUSY, ModeSource.AUTO)


async def contract_expired_auto_busy_steps_again(make: MakeStores) -> None:
    """Fails if an automatic Busy that already expired blocks a new step (it reads as Normal)."""
    stores = await make()
    expired = replace(
        OWNER,
        mode=OwnerMode.BUSY,
        mode_source=ModeSource.AUTO,
        mode_expires_at=AT - timedelta(minutes=1),
    )
    await stores.owner.save_profile(expired)
    first, second = await _open(stores, "c-x"), await _open(stores, "c-y")
    await stores.calls.finish_call(
        first, _ended("c-x", owner_declined_at=AT - timedelta(minutes=2))
    )
    result = await stores.calls.finish_call(second, _ended("c-y", owner_declined_at=AT))
    assert [n.kind for n in result.mode_notices] == [NoticeKind.MODE_CHANGED]
    owner = await stores.owner.get_profile()
    assert owner.mode_expires_at == AT + timedelta(hours=2)


async def contract_record_call_keeps_grant(make: MakeStores) -> None:
    """Fails if post-call's memory update clears or overwrites the forward grant or the
    decline hold that the call's finish wrote."""
    stores = await make()
    call_id = await _open(stores, "c-k")
    grant = ForwardGrant(AT + timedelta(minutes=30), RUNG, call_id)
    hold = DeclineHold(AT + timedelta(minutes=30))
    await stores.calls.finish_call(
        call_id, _ended("c-k", grant_write=SetGrant(grant), decline_hold=hold)
    )
    await stores.memory.record_call(
        call_id, MemoryUpdate(NumberE164(NUMBER), "Ravi", None, Resolution.MESSAGE_SAVED)
    )
    memory = await stores.memory.get(NumberE164(NUMBER))
    assert memory is not None
    assert (memory.forward_grant, memory.decline_hold, memory.call_count) == (grant, hold, 1)


async def contract_first_time_caller_gets_grant_row(make: MakeStores) -> None:
    """Fails if a first-time caller's dropped forward leaves no grant because the number had
    no memory row yet (post-call creates it later)."""
    stores = await make()
    call_id = await _open(stores, "c-new")
    grant = ForwardGrant(AT + timedelta(minutes=30), RUNG, call_id)
    await stores.calls.finish_call(call_id, _ended("c-new", grant_write=SetGrant(grant)))
    memory = await stores.memory.get(NumberE164(NUMBER))
    assert memory is not None and memory.forward_grant == grant


async def contract_pending_derived_from_unseen_notice(make: MakeStores) -> None:
    """M16. Fails if a repeat caller's pending item doesn't come from an unseen, unsuperseded
    notice for the number: a message → MESSAGE; seen → none (and, with no memory row yet, no
    memory at all); superseded → none."""
    stores = await make()
    first = await _open(stores, "c-p1")
    await stores.calls.finish_call(
        first, _ended("c-p1", notices=NoticeOutcome((_notice("c-p1", NoticeKind.MESSAGE),), None))
    )
    memory = await stores.memory.get(NumberE164(NUMBER))
    assert memory is not None and memory.pending is PendingKind.MESSAGE
    await stores.notices.mark_seen("c-p1:call")
    seen = await stores.memory.get(NumberE164(NUMBER))
    assert seen is None  # no memory row and nothing pending: no memory (ruling 2)
    second, third = await _open(stores, "c-p2"), await _open(stores, "c-p3")
    missed = _notice(
        "c-p2",
        NoticeKind.MISSED_CALL,
    )
    await stores.calls.finish_call(second, _ended("c-p2", notices=NoticeOutcome((missed,), None)))
    missed_memory = await stores.memory.get(NumberE164(NUMBER))
    assert missed_memory is not None and missed_memory.pending is PendingKind.MISSED_CALL
    await stores.calls.finish_call(third, _ended("c-p3", notices=NoticeOutcome((), second)))
    superseded = await stores.memory.get(NumberE164(NUMBER))
    assert superseded is None  # the missed call was superseded: nothing pending, no row
    assert [n.notice_id for n in await stores.notices.list_unseen()] == []


async def contract_set_mode_only_if_auto(make: MakeStores) -> None:
    """Fails if "keep" or "revert" on an automatic-mode notice overrides a mode the owner set
    since (the owner's change wins; it returns False)."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    assert await stores.owner.set_mode(OwnerMode.DND, ModeSource.OWNER, None, None)
    reverted = await stores.owner.set_mode(
        OwnerMode.NORMAL, ModeSource.OWNER, None, ModeSource.AUTO
    )
    assert reverted is False
    assert (await stores.owner.get_profile()).mode is OwnerMode.DND


async def contract_notice_response_and_system_notice(make: MakeStores) -> None:
    """Fails if a notice's answer isn't recorded (and the notice marked seen), an unknown
    notice doesn't fail loudly, or a system notice isn't idempotent on its key."""
    stores = await make()
    await stores.notices.create_system("directory_stale:1", "Contacts couldn't refresh.")
    await stores.notices.create_system("directory_stale:1", "Contacts couldn't refresh.")
    (system,) = await stores.notices.list_unseen()
    assert (system.kind, system.call_id) == (
        NoticeKind.SYSTEM,
        None,
    )
    answered = await stores.notices.record_response(
        "directory_stale:1", NoticeChoice.DISMISS, reply="dismissed"
    )
    assert answered.response is NoticeChoice.DISMISS and answered.seen_at is not None
    assert answered.response_reply == "dismissed"
    assert (await stores.notices.get("directory_stale:1")).response_reply == "dismissed"
    assert await stores.notices.list_unseen() == ()
    with pytest.raises(KeyError, match="missing"):
        await stores.notices.get("missing")


async def contract_pending_without_memory_row(make: MakeStores) -> None:
    """Fails if a caller who left a message on their first call isn't seen as having one
    pending when they call back before post-call has written their memory."""
    stores = await make()
    call_id = await _open(stores, "c-first")
    await stores.calls.finish_call(
        call_id,
        _ended("c-first", notices=NoticeOutcome((_notice("c-first", NoticeKind.MESSAGE),), None)),
    )
    memory = await stores.memory.get(NumberE164(NUMBER))
    assert memory is not None and memory.pending is PendingKind.MESSAGE
    assert memory.call_count == 0


async def contract_auto_mode_needs_expiry(make: MakeStores) -> None:
    """Fails if setting an automatic mode with no expiry is accepted (it would never revert)
    or fails with a raw database error instead of naming the problem, and the mode changes."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    with pytest.raises(ValueError, match="mode_expires_at"):
        await stores.owner.set_mode(OwnerMode.BUSY, ModeSource.AUTO, None, None)
    assert (await stores.owner.get_profile()).mode is OwnerMode.NORMAL


async def contract_stale_mode_notice_reply_is_durable(make: MakeStores) -> None:
    """Fails if responding to an old auto-mode notice overrides the owner's edit or loses
    its 'mode already changed' reply on a real storage roundtrip."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    first, second = await _open(stores, "reply-first"), await _open(stores, "reply-second")
    await stores.calls.finish_call(
        first, _ended("reply-first", owner_declined_at=AT - timedelta(minutes=1))
    )
    await stores.calls.finish_call(second, _ended("reply-second", owner_declined_at=AT))
    [notice] = [n for n in await stores.notices.list_unseen() if n.kind is NoticeKind.MODE_CHANGED]
    await stores.owner.set_mode(OwnerMode.DND, ModeSource.OWNER, None, None)
    await NoticeService(stores.notices, stores.owner).respond(notice.notice_id, NoticeChoice.REVERT)
    assert (await stores.owner.get_profile()).mode is OwnerMode.DND
    answered = await stores.notices.get(notice.notice_id)
    assert answered.response is NoticeChoice.REVERT
    assert answered.response_reply == "mode already changed" and answered.seen_at is not None


async def contract_finish_retry_does_not_suggest_mode_from_old_decline(make: MakeStores) -> None:
    """Fails if retrying an earlier committed decline re-runs mode stepping against
    later declines and creates a new suggestion instead of being idempotent."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    first, second = await _open(stores, "retry-first"), await _open(stores, "retry-second")
    first_end = _ended("retry-first", owner_declined_at=AT - timedelta(minutes=1))
    second_end = _ended("retry-second", owner_declined_at=AT)
    assert (await stores.calls.finish_call(first, first_end)).mode_notices == ()
    assert [n.kind for n in (await stores.calls.finish_call(second, second_end)).mode_notices] == [
        NoticeKind.MODE_CHANGED
    ]
    before = await stores.owner.get_profile()
    notices = await stores.notices.list_unseen()
    assert (await stores.calls.finish_call(first, first_end)).mode_notices == ()
    assert await stores.owner.get_profile() == before
    assert await stores.notices.list_unseen() == notices


async def contract_finish_retry_preserves_owner_revert(make: MakeStores) -> None:
    """Fails if retrying a committed finish silently restores automatic Busy after
    the owner reverted its notice, or changes the durable reply/expiry."""
    stores = await make()
    await stores.owner.save_profile(OWNER)
    first, second = await _open(stores, "revert-first"), await _open(stores, "revert-second")
    await stores.calls.finish_call(
        first, _ended("revert-first", owner_declined_at=AT - timedelta(minutes=1))
    )
    ended = _ended("revert-second", owner_declined_at=AT)
    await stores.calls.finish_call(second, ended)
    [notice] = await stores.notices.list_unseen()
    await NoticeService(stores.notices, stores.owner).respond(notice.notice_id, NoticeChoice.REVERT)
    before = await stores.owner.get_profile()
    assert (before.mode, before.mode_source, before.mode_expires_at) == (
        OwnerMode.NORMAL,
        ModeSource.OWNER,
        None,
    )
    answered = await stores.notices.get(notice.notice_id)
    assert (await stores.calls.finish_call(second, ended)).mode_notices == ()
    assert await stores.owner.get_profile() == before
    assert await stores.notices.get(notice.notice_id) == answered
    assert await stores.notices.list_unseen() == ()
