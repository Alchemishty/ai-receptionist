"""Behaviour every storage adapter and its fake must share. Each function is one contract."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from receptionist.brain.ports.storage import (
    ContactImportRow,
    DeadJob,
    DecisionRecord,
    EntryPoint,
    JobKind,
    LlmCallRecord,
    MemoryUpdate,
    NameTokenEntry,
    NewCall,
    NewReviewItem,
    PermanentStorageError,
    PostCallReport,
    ReviewAnswer,
    Speaker,
    TurnRecord,
    Verdict,
)
from receptionist.core.call.commands import CallEnded
from receptionist.core.call.events import CallerHungUp, TimerName
from receptionist.core.call.events import TimerFired as NewTimerFired
from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.lifecycles import (
    Actor,
    IllegalLifecycleTransition,
    JobStatus,
    ReviewStatus,
    RuleLifecycleAction,
)
from receptionist.core.models import (
    EndedBy,
    OwnerMode,
    OwnerProfile,
    Resolution,
    Rule,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.orgs import AliasRejectedError, AliasRejection, OrgId, normalise_org_name
from receptionist.core.triage.types import ModeSource
from tests.contracts.stores import MakeStores, Stores

T0 = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 11, 13, 10, 3, tzinfo=UTC)
OWNER_PROFILE = OwnerProfile(
    "Asha Rao", "Asha Rao", "she", "her", "Asha's assistant", OwnerMode.NORMAL, "Gate 2"
)


async def open_call(stores: Stores, call_id: str = "call-a", number: str | None = None) -> CallId:
    """Create a call under a client-chosen id, as the runtime does (runtime design §8)."""
    number_e164 = NumberE164(number) if number else None
    await stores.calls.create(
        NewCall(
            CallId(call_id),
            number_e164,
            number or "anon",
            None,
            "v1",
            T0,
            entry_point=EntryPoint.TEXT,
        )
    )
    return CallId(call_id)


def row(
    name: str, *numbers: str, vip: bool = False, tags: tuple[str, ...] = ()
) -> ContactImportRow:
    return ContactImportRow(name, tuple(NumberE164(n) for n in numbers), None, tags, vip, None)


async def _seed_rahuls(make: MakeStores) -> Stores:
    stores = await make()
    await stores.writer.upsert_contacts(
        [
            row("Rahul Sharma", "+919990000101"),
            row("Rahul Verma", "+919990000102"),
            row("Rahul Gupta", "+919990000103"),
            row("Priya Nair", "+919990000104", vip=True),
        ]
    )
    return stores


async def contract_unknown_number_returns_none(make: MakeStores) -> None:
    """Fails if an unknown caller is matched to some contact."""
    stores = await _seed_rahuls(make)
    assert await stores.contacts.find_by_number(NumberE164("+919990009999")) is None


async def contract_number_lookup_finds_contact(make: MakeStores) -> None:
    """Fails if a saved number isn't recognised at ring time."""
    stores = await _seed_rahuls(make)
    contact = await stores.contacts.find_by_number(NumberE164("+919990000102"))
    assert contact is not None and contact.display_name == "Rahul Verma"


async def contract_duplicate_number_reported(make: MakeStores) -> None:
    """Fails if one number is silently assigned to two contacts."""
    stores = await make()
    result = await stores.writer.upsert_contacts(
        [
            row("Amit Shah", "+919990000201"),
            row("Amit S", "+919990000201"),
        ]
    )
    assert result.duplicate_numbers == (NumberE164("+919990000201"),)
    assert (result.imported, result.updated) == (2, 0)
    contact = await stores.contacts.find_by_number(NumberE164("+919990000201"))
    assert contact is not None and contact.display_name == "Amit Shah"


async def contract_name_search_tolerates_spelling(make: MakeStores) -> None:
    """Fails if 'Raahul' doesn't find Rahul Sharma."""
    stores = await _seed_rahuls(make)
    names = {c.display_name for c in await stores.contacts.find_by_name("Raahul")}
    assert "Rahul Sharma" in names


async def contract_name_search_returns_all_same_first_names(make: MakeStores) -> None:
    """Fails if only one of several Rahuls is returned, hiding the ambiguity."""
    stores = await _seed_rahuls(make)
    names = {c.display_name for c in await stores.contacts.find_by_name("Rahul")}
    assert names == {"Rahul Sharma", "Rahul Verma", "Rahul Gupta"}


async def contract_name_search_matches_devanagari(make: MakeStores) -> None:
    """Fails if STT returns 'राहुल' and the contact is stored as 'Rahul'."""
    stores = await _seed_rahuls(make)
    await stores.tokens.save([NameTokenEntry("rahul", True, "राहुल", "Rahul", "rahul", "llm")])
    names = {c.display_name for c in await stores.contacts.find_by_name("राहुल")}
    assert "Rahul Verma" in names


async def contract_label_only_name_found_by_exact_display_name(make: MakeStores) -> None:
    """Fails if contacts saved only as a label ('Mom', 'Papa') can't be found by name."""
    stores = await make()
    await stores.writer.upsert_contacts([row("Mom", "+919990000001"), row("Papa", "+919990000002")])
    assert [c.display_name for c in await stores.contacts.find_by_name("mom")] == ["Mom"]


async def contract_keyterms_put_vips_first(make: MakeStores) -> None:
    """Fails if VIP names can be pushed out of the STT keyterm list."""
    stores = await _seed_rahuls(make)
    assert (await stores.contacts.keyterms(1)) == ["Priya Nair"]


async def contract_attach_number_links_new_number(make: MakeStores) -> None:
    """Fails if the owner's 'add this number to Rahul' answer doesn't make the number recognised."""
    stores = await _seed_rahuls(make)
    rahul = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert rahul is not None
    await stores.writer.attach_number(rahul.contact_id, NumberE164("+919990000555"))
    found = await stores.contacts.find_by_number(NumberE164("+919990000555"))
    assert found is not None and found.contact_id == rahul.contact_id


async def contract_attach_number_rejects_number_owned_by_other(make: MakeStores) -> None:
    """Fails if attaching a number silently steals it from another contact."""
    stores = await _seed_rahuls(make)
    rahul = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert rahul is not None
    with pytest.raises(ValueError, match="already belongs"):
        await stores.writer.attach_number(rahul.contact_id, NumberE164("+919990000102"))


async def contract_token_store_reports_known(make: MakeStores) -> None:
    """Fails if already-transliterated tokens are reported unknown and sent to the LLM again."""
    stores = await make()
    await stores.tokens.save([NameTokenEntry("sharma", True, "शर्मा", "Sharma", "sarm", "llm")])
    assert await stores.tokens.known(["sharma", "verma"]) == {"sharma"}


async def contract_onboarding_answers_preserve_latest_owner_settings(make: MakeStores) -> None:
    """Fails if saving stale onboarding answers reverts a newer mode setting."""
    stores = await make()
    await stores.owner.save_profile(OWNER_PROFILE)
    stale = await stores.owner.get_profile()
    await stores.owner.set_mode(OwnerMode.BUSY, ModeSource.AUTO, T1, None)
    saved = await stores.owner.save_answers(replace(stale, display_name="Meera"))
    assert saved.display_name == "Meera"
    assert saved.mode is OwnerMode.BUSY
    assert (saved.mode_source, saved.mode_expires_at) == (ModeSource.AUTO, T1)
    assert saved == await stores.owner.get_profile()


async def contract_owner_profile_roundtrip(make: MakeStores) -> None:
    """Fails if the owner's profile isn't stored exactly (the delivery FAQ included)."""
    stores = await make()
    profile = OwnerProfile(
        "Asha Rao",
        "Aasha Rao",
        "she",
        "her",
        "Asha's assistant",
        OwnerMode.DND,
        "Gate 2",
        delivery_faq="Gate 3 closes at 9 pm; leave it with the guard.",
    )
    await stores.owner.save_profile(profile)
    assert await stores.owner.get_profile() == profile


async def contract_missing_owner_profile_raises(make: MakeStores) -> None:
    """Fails if a missing owner profile silently becomes a default during a call."""
    stores = await make()
    with pytest.raises(LookupError, match="owner profile"):
        await stores.owner.get_profile()


def _rule(
    rule_id: str,
    scope: RuleScope,
    target: str,
    action: RuleAction,
    status: RuleStatus = RuleStatus.ACTIVE,
) -> Rule:
    return Rule(RuleId(rule_id), scope, target, action, "", status, "owner", None)


async def contract_rules_scoped_to_caller(make: MakeStores) -> None:
    """Fails if rules for other numbers or contacts leak into this caller's set, or an
    active word rule is missing from it (any caller may say the word)."""
    stores = await make()
    for rule in (
        _rule("n1", RuleScope.NUMBER, "+919990000101", RuleAction.DECLINE),
        _rule("n2", RuleScope.NUMBER, "+919990000999", RuleAction.DECLINE),
        _rule("c1", RuleScope.CONTACT, "contact-1", RuleAction.ALWAYS_RING),
        _rule("w1", RuleScope.WORD, "acme finance", RuleAction.TAKE_MESSAGE),
        _rule("p1", RuleScope.WORD, "landlord", RuleAction.DECLINE, RuleStatus.PROPOSED),
    ):
        await stores.rules.save(rule)
    rule_set = await stores.rules.for_caller(NumberE164("+919990000101"), ContactId("contact-1"))
    assert [r.rule_id for r in rule_set.number_rules] == ["n1"]
    assert [r.rule_id for r in rule_set.contact_rules] == ["c1"]
    assert [r.rule_id for r in rule_set.word_rules] == ["w1"]


async def contract_rules_for_target(make: MakeStores) -> None:
    """Fails if a target lookup returns another target's rules, an inactive rule, or misses
    a word rule stored under its whole-word form ("HDFC Bank!" is stored as "hdfc bank")."""
    stores = await make()
    for rule in (
        _rule("w1", RuleScope.WORD, "HDFC Bank!", RuleAction.TAKE_MESSAGE),
        _rule("w2", RuleScope.WORD, "hdfc", RuleAction.DECLINE),
        _rule("p1", RuleScope.WORD, "hdfc bank", RuleAction.DECLINE, RuleStatus.PROPOSED),
        _rule("n1", RuleScope.NUMBER, "+919990000101", RuleAction.NEVER_RING),
    ):
        await stores.rules.save(rule)
    assert [r.rule_id for r in await stores.rules.for_target(RuleScope.WORD, "hdfc bank")] == ["w1"]
    numbers = await stores.rules.for_target(RuleScope.NUMBER, "+919990000101")
    assert [(r.rule_id, r.action) for r in numbers] == [("n1", RuleAction.NEVER_RING)]


async def contract_save_never_changes_status_of_existing_rule(make: MakeStores) -> None:
    """Fails if re-saving a rule can activate or reactivate it without the lifecycle."""
    stores = await make()
    await stores.rules.save(
        _rule("x1", RuleScope.WORD, "landlord", RuleAction.DECLINE, RuleStatus.PROPOSED)
    )
    await stores.rules.save(
        _rule("x1", RuleScope.WORD, "landlord", RuleAction.ALWAYS_RING, RuleStatus.ACTIVE)
    )
    assert (await stores.rules.for_caller(None, None)).word_rules == ()


async def contract_blocks_are_idempotent(make: MakeStores) -> None:
    """Fails if blocking twice duplicates or restamps a block, unblocking a number that
    isn't blocked reports success, or the list isn't newest first."""
    stores = await make()
    first, second = NumberE164("+919990000101"), NumberE164("+919990000102")
    await stores.blocks.block(first, CallId("call-1"))
    await stores.blocks.block(second, None)
    await stores.blocks.block(first, None)
    blocked = await stores.blocks.all()
    assert {b.number_e164 for b in blocked} == {first, second}
    assert next(b for b in blocked if b.number_e164 == first).origin_call_id == CallId("call-1")
    assert [b.blocked_at for b in blocked] == sorted((b.blocked_at for b in blocked), reverse=True)
    assert await stores.blocks.unblock(first) is True
    assert await stores.blocks.unblock(first) is False
    assert [b.number_e164 for b in await stores.blocks.all()] == [second]


async def contract_reimport_updates_instead_of_duplicating(make: MakeStores) -> None:
    """Fails if importing the same contacts twice makes every name ambiguous (I10)."""
    stores = await _seed_rahuls(make)
    result = await stores.writer.upsert_contacts(
        [
            row("Rahul Sharma", "+919990000101", tags=("college",)),
            row("Rahul Verma", "+919990000102"),
        ]
    )
    assert (result.imported, result.updated) == (0, 2)
    names = [c.display_name for c in await stores.contacts.find_by_name("Rahul Sharma")]
    assert names.count("Rahul Sharma") == 1
    updated = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert updated is not None and updated.tags == ("college",)


async def contract_system_cannot_activate_rule(make: MakeStores) -> None:
    """Fails if the store lets a learned rule activate without the owner."""
    stores = await make()
    await stores.rules.save(
        _rule("p1", RuleScope.WORD, "landlord", RuleAction.DECLINE, RuleStatus.PROPOSED)
    )
    with pytest.raises(IllegalLifecycleTransition):
        await stores.rules.change_status(RuleId("p1"), RuleLifecycleAction.ACTIVATE, Actor.SYSTEM)
    activated = await stores.rules.change_status(
        RuleId("p1"), RuleLifecycleAction.ACTIVATE, Actor.OWNER
    )
    assert activated.status is RuleStatus.ACTIVE
    assert [r.rule_id for r in (await stores.rules.for_caller(None, None)).word_rules] == ["p1"]


async def contract_memory_records_calls(make: MakeStores) -> None:
    """Fails if a repeat caller's history isn't accumulated."""
    stores = await make()
    number = NumberE164("+919990000301")
    assert await stores.memory.get(number) is None
    await stores.memory.record_call(
        CallId("mem-1"), MemoryUpdate(number, "Ravi", "Acme", Resolution.MESSAGE_SAVED)
    )
    await stores.memory.record_call(
        CallId("mem-2"), MemoryUpdate(number, "Ravi K", None, Resolution.DECLINED)
    )
    memory = await stores.memory.get(number)
    assert memory is not None
    assert memory.call_count == 2
    assert memory.identity_claims == ("Ravi", "Ravi K")
    assert memory.org_name == "Acme"
    assert memory.last_resolution is Resolution.DECLINED
    assert memory.pending is None  # pending items come from owner notices (Task 9)


async def contract_append_event_twice_leaves_one_row(make: MakeStores) -> None:
    """Fails if a retried event write (the first attempt committed, then timed out) stores the
    event twice, so replay and post-call see it twice."""
    stores = await make()
    call_id = await open_call(stores)
    event = CallerHungUp(event_id="e1", occurred_at=T0)
    await stores.calls.append_event(call_id, event)
    await stores.calls.append_event(call_id, event)
    bundle = await stores.calls.load_for_post_call(call_id)
    assert [e.event_id for e in bundle.events] == ["e1"]
    assert bundle.events[0].kind == "CallerHungUp"


async def contract_append_new_call_event(make: MakeStores) -> None:
    """Fails if the store can't log an event of the new call runtime (`core.call.events`), so
    every event the call actor puts in its write queue is dropped."""
    stores = await make()
    call_id = await open_call(stores)
    fired = NewTimerFired(TimerName.SILENCE_PROMPT, 3, event_id="e2", occurred_at=T0)
    await stores.calls.append_event(call_id, fired)
    [stored] = (await stores.calls.load_for_post_call(call_id)).events
    assert (stored.event_id, stored.kind, stored.occurred_at) == ("e2", "TimerFired", T0)
    assert dict(stored.payload) == {"timer": "silence_prompt", "generation": 3}


async def contract_append_turn_twice_leaves_one_row(make: MakeStores) -> None:
    """Fails if a retried turn write duplicates the turn in the transcript post-call reads.
    Two different turns may share a `turn_index` (caller and agent), so the key is `turn_seq`."""
    stores = await make()
    call_id = await open_call(stores)
    caller = TurnRecord(1, 1, Speaker.CALLER, "hello", "en", False, {})
    agent = TurnRecord(2, 1, Speaker.AGENT, "Hi, who is calling?", "en", False, {})
    for turn in (caller, caller, agent, agent):
        await stores.calls.append_turn(call_id, turn)
    assert (await stores.calls.load_for_post_call(call_id)).turns == (caller, agent)


async def contract_append_decision_twice_leaves_one_row(make: MakeStores) -> None:
    """Fails if a retried decision write records the same decision twice."""
    stores = await make()
    call_id = await open_call(stores)
    first = decision_record(1, turn_index=1)
    second = decision_record(2, turn_index=1, goal="take_message")
    for decision in (first, first, second):
        await stores.calls.append_decision(call_id, decision)
    assert (await stores.calls.load_for_post_call(call_id)).decisions == (first, second)


async def contract_decision_keeps_red_flags_and_weak_signals(make: MakeStores) -> None:
    """Fails if a decision's weak signals aren't stored apart from its red flags (identity
    design §3.8), so review details lose them or a weak signal reads back as a red flag."""
    stores = await make()
    call_id = await open_call(stores)
    decision = decision_record(
        1,
        risk_score=0.3,
        risk_flags=("story_changed",),
        weak_signals=("name_without_context", "name_unconfirmed"),
    )
    await stores.calls.append_decision(call_id, decision)
    assert (await stores.calls.load_for_post_call(call_id)).decisions == (decision,)


async def contract_append_llm_call_twice_leaves_one_row(make: MakeStores) -> None:
    """Fails if a retried LLM-call write stores the row twice, so post-call counts its tokens
    and cost twice. The store must use the record's own id, never mint one per write."""
    stores = await make()
    call_id = await open_call(stores)
    record = llm_call_record(llm_call_id="llm-1")
    await stores.calls.append_llm_call(call_id, record)
    await stores.calls.append_llm_call(call_id, record)
    assert (await stores.calls.load_for_post_call(call_id)).llm_calls == (record,)


async def contract_unattached_llm_call_twice_leaves_one_row(make: MakeStores) -> None:
    """Fails if a retried LLM-call write outside a call (imports, post-call) is stored twice."""
    stores = await make()
    record = llm_call_record(llm_call_id="llm-2", role="transliteration")
    await stores.calls.append_llm_call(None, record)
    await stores.calls.append_llm_call(None, record)
    assert await stores.calls.unattached_llm_calls(limit=10) == [record]


async def contract_create_with_client_id(make: MakeStores) -> None:
    """Fails if the store ignores the id the runtime chose, so spans and logs written under
    that id before the row existed point at no call."""
    stores = await make()
    call_id = CallId("0192f7a1-client-chosen")
    await stores.calls.create(
        NewCall(
            call_id,
            NumberE164("+919990000401"),
            "99900 00401",
            None,
            "v1",
            T0,
            entry_point=EntryPoint.TEXT,
        )
    )
    call = (await stores.calls.load_for_post_call(call_id)).call
    assert call.call_id == call_id
    assert (call.number_e164, call.raw_number, call.started_at) == (
        "+919990000401",
        "99900 00401",
        T0,
    )
    assert (call.resolution, call.ended_by, call.ended_at) == (None, None, None)
    assert call.was_answered is True


async def contract_create_twice_leaves_one_call(make: MakeStores) -> None:
    """Fails if a retried call open (the first attempt committed, then timed out) raises, so
    the write queue drops it and skips every later write for a call that was in fact stored
    (owner ruling, 2026-11-15: create is idempotent by call id)."""
    stores = await make()
    call_id = await open_call(stores)
    await open_call(stores)
    await stores.calls.append_event(call_id, CallerHungUp(event_id="e1", occurred_at=T0))
    bundle = await stores.calls.load_for_post_call(call_id)
    assert bundle.call.call_id == call_id
    assert [e.event_id for e in bundle.events] == ["e1"]


async def contract_new_call_keeps_entry_point(make: MakeStores) -> None:
    """Fails if a store drops or rewrites the entry point a composition root gave the call,
    so the trace reader shows a browser or scripted call as a terminal text call."""
    stores = await make()
    call_id = CallId("call-scripted")
    await stores.calls.create(NewCall(call_id, None, "anon", None, "v1", T0, EntryPoint.SCRIPTED))
    assert (await stores.calls.load_for_post_call(call_id)).call.entry_point is EntryPoint.SCRIPTED


async def contract_finish_call_sets_all_fields(make: MakeStores) -> None:
    """Fails if ending a call loses its resolution, who ended it or when (post-call reads
    them; runtime design §13)."""
    stores = await make()
    call_id = await open_call(stores)
    ended = CallEnded(Resolution.MESSAGE_SAVED, EndedBy.CALLER_HUNG_UP, T1)
    await stores.calls.finish_call(call_id, ended)
    call = (await stores.calls.load_for_post_call(call_id)).call
    assert (call.resolution, call.ended_by, call.ended_at) == (
        Resolution.MESSAGE_SAVED,
        EndedBy.CALLER_HUNG_UP,
        T1,
    )
    assert call.was_answered is True


async def contract_finish_call_records_unanswered(make: MakeStores) -> None:
    """Fails if a blocked number's attempt is stored as answered, so the call log's "Blocked"
    filter misses it (spec A6)."""
    stores = await make()
    call_id = await open_call(stores)
    ended = CallEnded(Resolution.BLOCKED, EndedBy.AGENT, T1, was_answered=False)
    await stores.calls.finish_call(call_id, ended)
    call = (await stores.calls.load_for_post_call(call_id)).call
    assert (call.resolution, call.ended_by, call.was_answered) == (
        Resolution.BLOCKED,
        EndedBy.AGENT,
        False,
    )


async def contract_finish_call_twice_keeps_one_ending(make: MakeStores) -> None:
    """Fails if a retried call finish (the first attempt committed) raises or changes the
    stored ending."""
    stores = await make()
    call_id = await open_call(stores)
    ended = CallEnded(Resolution.DECLINED, EndedBy.AGENT, T1)
    await stores.calls.finish_call(call_id, ended)
    await stores.calls.finish_call(call_id, ended)
    call = (await stores.calls.load_for_post_call(call_id)).call
    assert (call.resolution, call.ended_at) == (Resolution.DECLINED, T1)


async def contract_finish_unknown_call_is_permanent(make: MakeStores) -> None:
    """Fails if finishing a call that was never stored looks like success, or like an outage
    worth retrying, instead of a permanent error naming the call."""
    stores = await make()
    ended = CallEnded(Resolution.DECLINED, EndedBy.AGENT, T1)
    with pytest.raises(PermanentStorageError, match="no-such-call"):
        await stores.calls.finish_call(CallId("no-such-call"), ended)


async def contract_append_to_unknown_call_is_permanent(make: MakeStores) -> None:
    """Fails if a write for a call that was never stored is silently kept, or raised as a
    transient error the write queue would retry for nothing (Postgres: foreign key)."""
    stores = await make()
    missing = CallId("no-such-call")
    turn = TurnRecord(1, 1, Speaker.CALLER, "hi", "en", False, {})
    writes: tuple[Callable[[], Awaitable[None]], ...] = (
        lambda: stores.calls.append_event(missing, CallerHungUp(event_id="e9", occurred_at=T0)),
        lambda: stores.calls.append_turn(missing, turn),
        lambda: stores.calls.append_decision(missing, decision_record(1)),
        lambda: stores.calls.append_llm_call(missing, llm_call_record(llm_call_id="llm-9")),
    )
    for write in writes:
        with pytest.raises(PermanentStorageError):
            await write()
    assert await stores.calls.unattached_llm_calls(limit=10) == []


async def contract_name_token_devanagari_forms(make: MakeStores) -> None:
    """Fails if stored forms cannot be read, missing forms are guessed, or unrelated
    tokens leak into a company's proposed Devanagari alias."""
    stores = await make()
    await stores.tokens.save(
        [
            NameTokenEntry("acme", False, "ऐक्मी", "Acme", "acme", "owner"),
            NameTokenEntry("finance", False, None, "Finance", "finance", "owner"),
            NameTokenEntry("blank", False, "", "Blank", "blank", "owner"),
        ]
    )
    assert await stores.tokens.devanagari_for(["acme", "finance", "blank", "unknown"]) == {
        "acme": "ऐक्मी"
    }
    assert await stores.tokens.devanagari_for([]) == {}
    assert await stores.tokens.devanagari_for(["unknown"]) == {}


async def contract_call_records_roundtrip(make: MakeStores) -> None:
    """Fails if turns, decisions, usage or the resolution are lost before post-call, or the
    post-call report isn't stored."""
    stores = await make()
    call_id = await open_call(stores, number="+919990000401")
    turn = TurnRecord(1, 1, Speaker.CALLER, "parcel aaya hai", "hi", False, {"stt_ms": 120})
    decision = decision_record(
        1,
        conflicting_rules=("o1",),
        weak_signals=("name_without_context",),
        relationship="unknown",
        need="emergency",
        importance=0.95,
        mode="dnd",
        actions=("ring_owner",),
    )
    usage = llm_call_record()
    await stores.calls.append_turn(call_id, turn)
    await stores.calls.append_decision(call_id, decision)
    await stores.calls.append_llm_call(call_id, usage)
    ended = CallEnded(Resolution.DELIVERY_RESOLVED, EndedBy.AGENT, T0)
    await stores.calls.finish_call(call_id, ended)
    bundle = await stores.calls.load_for_post_call(call_id)
    assert bundle.turns == (turn,)
    assert bundle.decisions == (decision,)
    assert bundle.llm_calls == (usage,)
    assert bundle.call.resolution is Resolution.DELIVERY_RESOLVED
    await stores.calls.save_post_call(
        call_id,
        PostCallReport(
            "Rider asked where to leave parcel",
            "…",
            "delivery",
            Resolution.DELIVERY_RESOLVED,
            {},
            0.0012,
        ),
    )


def decision_record(decision_seq: int, **overrides: object) -> DecisionRecord:
    from dataclasses import replace as dc_replace

    base = DecisionRecord(
        decision_seq=decision_seq,
        turn_index=1,
        goal="give_delivery_instructions",
        say_hint="",
        rules_fired=("g1",),
        identity_status="none",
        verification="anonymous",
        risk_score=0.0,
        risk_flags=(),
        purpose="delivery",
        purpose_confidence=0.9,
    )
    return dc_replace(base, **overrides)  # type: ignore[arg-type]  # overrides are DecisionRecord fields given as kwargs


def llm_call_record(**overrides: object) -> LlmCallRecord:
    from dataclasses import replace as dc_replace

    base = LlmCallRecord(
        llm_call_id="llm-0",
        role="screener",
        model="claude-haiku-5-5",
        prompt_version="extract_claims_v1",
        config_version="v1",
        system_text="You analyse a phone call.",
        messages=({"role": "user", "content": "Caller: hi"},),
        output={"purpose": "personal"},
        result="ok",
        stop_reason="end_turn",
        latency_ms=420,
        first_token_ms=None,
        tokens_in=900,
        tokens_out=120,
        cache_read_tokens=800,
        fallback_used=False,
        started_at=T0,
    )
    return dc_replace(base, **overrides)  # type: ignore[arg-type]  # overrides are LlmCallRecord fields given as kwargs


async def contract_llm_call_outside_a_call_recorded(make: MakeStores) -> None:
    """Fails if transliteration or rule-parsing LLM calls (no call) can't be traced."""
    stores = await make()
    record = llm_call_record(role="transliteration", output=None, result="timeout")
    await stores.calls.append_llm_call(None, record)
    assert await stores.calls.unattached_llm_calls(limit=10) == [record]


async def contract_review_lifecycle(make: MakeStores) -> None:
    """Fails if a review can be applied before the owner answers it."""
    stores = await make()
    call_id = await open_call(stores)
    review_id = await stores.reviews.create(
        NewReviewItem(call_id, "Did you enquire about a loan?", ("yes", "no"), {"org": "Acme"})
    )
    with pytest.raises(IllegalLifecycleTransition):
        await stores.reviews.mark_applied(review_id)
    answered = await stores.reviews.answer(review_id, ReviewAnswer("no", None, None))
    assert answered.status is ReviewStatus.ANSWERED and answered.answer is not None
    await stores.reviews.mark_applied(review_id)
    assert (await stores.reviews.get(review_id)).status is ReviewStatus.APPLIED


async def contract_open_reviews_listed_oldest_first(make: MakeStores) -> None:
    """Fails if the owner can't see which reviews still need an answer."""
    stores = await make()
    call_id = await open_call(stores)
    first = await stores.reviews.create(NewReviewItem(call_id, "first?", ("no_change",), {}))
    second = await stores.reviews.create(NewReviewItem(call_id, "second?", ("no_change",), {}))
    await stores.reviews.answer(first, ReviewAnswer("no_change", None, None))
    assert [r.review_id for r in await stores.reviews.list_open()] == [second]


async def contract_review_dedupe_key_creates_once(make: MakeStores) -> None:
    """Fails if a second review with a taken dedupe key is written (two alias questions about
    one company in a day), or doesn't report that it wrote nothing, or if reviews without a
    key are deduplicated."""
    stores = await make()
    call_id = await open_call(stores)
    keyed = NewReviewItem(call_id, "Is 'HDFC' HDFC Bank?", ("alias_yes",), {}, "alias:o1:d")
    first = await stores.reviews.create(keyed)
    assert first is not None
    assert await stores.reviews.create(replace(keyed, question="again?")) is None
    assert await stores.reviews.create(replace(keyed, dedupe_key="alias:o1:e")) is not None
    plain = NewReviewItem(call_id, "plain?", ("no_change",), {})
    assert None not in {await stores.reviews.create(plain), await stores.reviews.create(plain)}
    assert [r.question for r in await stores.reviews.list_open()].count("again?") == 0
    assert len(await stores.reviews.list_open()) == 4


async def contract_false_emergency_rate(make: MakeStores) -> None:
    """Fails if the false-emergency count (spec §7.7) counts a "no change" answer or an
    unanswered review, or misses either emergency answer."""
    stores = await make()
    call_id = await open_call(stores)
    assert await stores.reviews.false_emergency_rate() == (0, 0)
    options = (
        "emergency_yes",
        "emergency_no_block",
        "no_change",
        "severity_extreme",
        "severity_critical",
        "severity_claimed",
        "severity_none",
    )
    for choice in (
        "emergency_yes",
        "emergency_no_block",
        "emergency_no_block",
        "no_change",
        None,
        "severity_extreme",
        "severity_critical",
        "severity_claimed",
        "severity_none",
    ):
        review_id = await stores.reviews.create(
            NewReviewItem(call_id, "Was it really an emergency?", options, {})
        )
        assert review_id is not None
        if choice is not None:
            await stores.reviews.answer(review_id, ReviewAnswer(choice, None, None))
    assert await stores.reviews.false_emergency_rate() == (3, 7)


async def contract_record_call_is_idempotent(make: MakeStores) -> None:
    """Fails if post-call recording the same call twice (an at-least-once retry) counts it
    twice or repeats its claim, or if a different call isn't counted."""
    stores = await make()
    number = NumberE164("+919990000302")
    once = MemoryUpdate(number, "Ravi", "Acme", Resolution.MESSAGE_SAVED)
    await stores.memory.record_call(CallId("c1"), once)
    await stores.memory.record_call(CallId("c1"), once)
    memory = await stores.memory.get(number)
    assert memory is not None
    assert (memory.call_count, memory.identity_claims) == (1, ("Ravi",))
    await stores.memory.record_call(CallId("c2"), once)
    memory = await stores.memory.get(number)
    assert memory is not None and memory.call_count == 2


async def contract_post_call_analysis_checkpoint(make: MakeStores) -> None:
    """Fails if the post-call analysis checkpoint isn't stored per call with its prompt
    version, a later save doesn't replace it, or an unknown call isn't refused."""
    from receptionist.brain.ports.storage import StoredAnalysis

    stores = await make()
    call_id = await open_call(stores, "call-analysis")
    assert await stores.calls.load_analysis(call_id) is None
    first = StoredAnalysis({"summary_line": "x", "claims_prior_contact": False}, "post_call_v1")
    await stores.calls.save_analysis(call_id, first)
    assert await stores.calls.load_analysis(call_id) == first
    second = StoredAnalysis({"summary_line": "y"}, "post_call_v2")
    await stores.calls.save_analysis(call_id, second)
    assert await stores.calls.load_analysis(call_id) == second
    with pytest.raises(KeyError, match="no-such-call"):
        await stores.calls.save_analysis(CallId("no-such-call"), first)


async def contract_post_call_writes_are_idempotent(make: MakeStores) -> None:
    """Fails if saving the same post-call report or linking the same number twice (a retry)
    duplicates or changes anything (small-fixes Task 3 relies on both)."""
    stores = await make()
    await stores.owner.save_profile(OWNER_PROFILE)  # the directory snapshot needs the owner
    call_id = await open_call(stores, "call-repeat", "+919990000303")
    await stores.calls.finish_call(call_id, CallEnded(Resolution.MESSAGE_SAVED, EndedBy.AGENT, T1))
    report = PostCallReport("line", "summary", "sales", Resolution.MESSAGE_SAVED, {"a": "b"}, 0.5)
    await stores.calls.save_post_call(call_id, report)
    acme = await stores.orgs.get_or_create("Acme")
    await stores.orgs.link_number(acme.org_id, NumberE164("+919990000303"))
    await stores.calls.save_post_call(call_id, report)
    await stores.orgs.link_number(acme.org_id, NumberE164("+919990000303"))
    assert await stores.orgs.all() == (acme,)


async def contract_owner_create_if_absent_keeps_existing(make: MakeStores) -> None:
    """Fails if creating the owner profile when one exists overwrites the owner's answers
    (a re-seed resetting their mode), or doesn't create one when absent."""
    stores = await make()
    assert await stores.owner.create_if_absent(OWNER_PROFILE) is True
    await stores.owner.set_mode(OwnerMode.BUSY, ModeSource.OWNER, None, None)
    chosen = await stores.owner.get_profile()
    assert await stores.owner.create_if_absent(replace(OWNER_PROFILE, mode=OwnerMode.DND)) is False
    assert await stores.owner.get_profile() == chosen


async def contract_job_claimed_once(make: MakeStores) -> None:
    """Fails if two workers can claim the same post-call job."""
    stores = await make()
    job_id = await stores.jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    first = await stores.jobs.claim_next()
    assert first is not None and not isinstance(first, DeadJob)
    assert first.job_id == job_id and first.status is JobStatus.RUNNING
    assert await stores.jobs.claim_next() is None
    await stores.jobs.complete(job_id, first.lease_token)
    assert await stores.jobs.claim_next() is None


async def contract_job_wrong_lease_token_refused(make: MakeStores) -> None:
    """Fails if a worker holding another lease's token can complete or fail a job (a
    zombie worker finishing a job it no longer owns), or a refused call changes it."""
    from receptionist.brain.ports.storage import LeaseLost

    stores = await make()
    job_id = await stores.jobs.enqueue(JobKind.POST_CALL, {"call_id": "c1"})
    job = await stores.jobs.claim_next()
    assert job is not None and not isinstance(job, DeadJob) and job.lease_token
    with pytest.raises(LeaseLost, match=job_id):
        await stores.jobs.complete(job_id, "not-the-token")
    with pytest.raises(LeaseLost, match=job_id):
        await stores.jobs.fail(job_id, "not-the-token", "ValueError", 0)
    await stores.jobs.complete(job_id, job.lease_token)
    with pytest.raises(LeaseLost, match=job_id):
        await stores.jobs.complete(job_id, job.lease_token)  # done: the lease is over


async def contract_job_retry_then_dead(make: MakeStores) -> None:
    """Fails if a failing job isn't retried with backoff or retries forever."""
    stores = await make()
    await stores.jobs.enqueue(JobKind.POST_CALL, {"call_id": "c2"})
    statuses = []
    for _ in range(5):
        job = await stores.jobs.claim_next()
        assert job is not None
        assert not isinstance(job, DeadJob)
        statuses.append(
            await stores.jobs.fail(job.job_id, job.lease_token, "boom", retry_after_seconds=0)
        )
    assert statuses == [JobStatus.RETRYING] * 4 + [JobStatus.DEAD]
    assert await stores.jobs.claim_next() is None


async def contract_job_backoff_respected(make: MakeStores) -> None:
    """Fails if a job waiting out its backoff is claimed early."""
    stores = await make()
    await stores.jobs.enqueue(JobKind.POST_CALL, {"call_id": "c3"})
    job = await stores.jobs.claim_next()
    assert job is not None and not isinstance(job, DeadJob)
    await stores.jobs.fail(job.job_id, job.lease_token, "boom", retry_after_seconds=3600)
    assert await stores.jobs.claim_next() is None


async def contract_latest_label_wins(make: MakeStores) -> None:
    """Fails if relabelling a call loses its history or the report uses an old label."""
    stores = await make()
    first = await open_call(stores, "call-1")
    second = await open_call(stores, "call-2")
    await stores.labels.label(first, Verdict.FAIL, "asked a third question", "asha")
    await stores.labels.label(first, Verdict.PASS, "re-read: fine", "asha")
    await stores.labels.label(second, Verdict.FAIL, "leaked schedule", "asha")
    history = await stores.labels.history(first)
    assert [(h.verdict, h.note) for h in history] == [
        (Verdict.FAIL, "asked a third question"),
        (Verdict.PASS, "re-read: fine"),
    ]
    latest = await stores.labels.latest([first, second])
    assert {k: v.verdict for k, v in latest.items()} == {first: Verdict.PASS, second: Verdict.FAIL}


async def contract_label_requires_existing_call(make: MakeStores) -> None:
    """Fails if a label can point at a call that doesn't exist."""
    stores = await make()
    with pytest.raises(KeyError, match="no call"):
        await stores.labels.label(CallId("missing"), Verdict.PASS, "", "asha")


async def contract_get_or_create_is_idempotent(make: MakeStores) -> None:
    """Fails if two concurrent creations of one company (by any spelling of it) make two
    companies, so its rules and aliases split between them (spec §7.8 entities)."""
    stores = await make()
    first, second = await asyncio.gather(
        stores.orgs.get_or_create("Acme Finance Pvt Ltd"),
        stores.orgs.get_or_create("acme  FINANCE"),
    )
    assert first == second
    assert [o.org_id for o in await stores.orgs.all()] == [first.org_id]
    assert first.name in ("Acme Finance Pvt Ltd", "acme  FINANCE")


async def contract_get_or_create_rejects_empty_key(make: MakeStores) -> None:
    """Fails if a name with no key ("Pvt Ltd") becomes a company every empty claim matches."""
    stores = await make()
    with pytest.raises(ValueError, match="Pvt Ltd"):
        await stores.orgs.get_or_create("Pvt Ltd")


async def contract_alias_unique_across_orgs(make: MakeStores) -> None:
    """Fails if one alias can belong to two companies, or an alias can be another company's
    name (spec §7.8 safety), so a claim matches whichever loaded first."""
    stores = await make()
    hdfc = await stores.orgs.get_or_create("HDFC Bank")
    other = await stores.orgs.get_or_create("HDFC Securities")
    await stores.orgs.add_alias(hdfc.org_id, "HDFC")
    await stores.orgs.add_alias(hdfc.org_id, "hdfc")  # idempotent
    with pytest.raises(AliasRejectedError) as taken:
        await stores.orgs.add_alias(other.org_id, "Hdfc.")
    assert taken.value.reason is AliasRejection.TAKEN
    with pytest.raises(AliasRejectedError) as named:
        await stores.orgs.add_alias(other.org_id, "HDFC Bank Ltd")
    assert named.value.reason is AliasRejection.TAKEN
    assert {o.org_id: o.aliases for o in await stores.orgs.all()} == {
        hdfc.org_id: ("HDFC",),
        other.org_id: (),
    }


async def contract_get_or_create_resolves_confirmed_alias(make: MakeStores) -> None:
    """Fails if creating a company by a name that is another company's confirmed alias makes
    a second company (tr-4 review C1): post-call looks up every claimed company, so "Acme"
    for "Acme Loans" would take the key and drop the owner's rules for the alias."""
    stores = await make()
    acme = await stores.orgs.get_or_create("Acme Loans")
    await stores.orgs.add_alias(acme.org_id, "Acme")
    assert (await stores.orgs.get_or_create("ACME")).org_id == acme.org_id
    assert [o.org_id for o in await stores.orgs.all()] == [acme.org_id]


async def contract_alias_and_create_race_keeps_one_holder(make: MakeStores) -> None:
    """Fails if a concurrent alias confirmation and company creation for the same key leave
    the key held twice (once as a name, once as an alias)."""
    stores = await make()
    acme = await stores.orgs.get_or_create("Acme Loans")
    results = await asyncio.gather(
        stores.orgs.add_alias(acme.org_id, "Acme"),
        stores.orgs.get_or_create("Acme"),
        return_exceptions=True,
    )
    holders = {
        o.org_id
        for o in await stores.orgs.all()
        if "acme" in {normalise_org_name(n) for n in (o.name, *o.aliases)}
    }
    assert len(holders) == 1, results


async def contract_alias_with_empty_key_rejected(make: MakeStores) -> None:
    """Fails if an alias with no key ("Pvt. Ltd.") is stored as dead data (tr-4 review M1)."""
    stores = await make()
    acme = await stores.orgs.get_or_create("Acme Loans")
    with pytest.raises(AliasRejectedError) as rejected:
        await stores.orgs.add_alias(acme.org_id, "Pvt. Ltd.")
    assert rejected.value.reason is AliasRejection.TOO_SHORT
    assert (await stores.orgs.all())[0].aliases == ()


async def contract_alias_rejection_and_questions_reach_snapshot(make: MakeStores) -> None:
    """Fails if a confirmed alias, a rejected variant or "never suggest" isn't in the next
    snapshot, so the variant still doesn't match, or is suggested again (spec §7.8)."""
    stores = await make()
    await stores.owner.save_profile(OWNER_PROFILE)
    hdfc = await stores.orgs.get_or_create("HDFC Bank")
    await stores.orgs.add_alias(hdfc.org_id, "HDFC")
    await stores.orgs.reject_alias(hdfc.org_id, "HDFC Securities")
    await stores.orgs.reject_alias(hdfc.org_id, "HDFC Securities")
    await stores.orgs.disable_alias_questions(hdfc.org_id)
    snapshot = await stores.directory.load()
    org = snapshot.org_index.orgs[hdfc.org_id]
    assert org.aliases == ("HDFC",)
    assert org.rejected_aliases == ("hdfc securities",)
    assert org.alias_questions_enabled is False
    assert snapshot.org_index.by_key["hdfc"] == hdfc.org_id


async def contract_org_mutators_reject_unknown_org(make: MakeStores) -> None:
    """Fails if an alias, rejection or link for a company that doesn't exist is silently
    dropped instead of failing (null safety)."""
    stores = await make()
    missing = OrgId("o-missing")
    with pytest.raises(KeyError, match="o-missing"):
        await stores.orgs.add_alias(missing, "Acme")
    with pytest.raises(KeyError, match="o-missing"):
        await stores.orgs.reject_alias(missing, "Acme")
    with pytest.raises(KeyError, match="o-missing"):
        await stores.orgs.disable_alias_questions(missing)
    with pytest.raises(KeyError, match="o-missing"):
        await stores.orgs.link_number(missing, NumberE164("+919990000101"))


async def contract_save_message_upserts(make: MakeStores) -> None:
    """Fails if the message saved during a call isn't stored durably, or a later save (a
    changed brief) adds a second message instead of replacing it (spec §7.5: written at the
    decision, upserted by call)."""
    from datetime import UTC, datetime

    from receptionist.core.triage.types import MessageBrief, SavedMessage

    stores = await make()
    call_id = await open_call(stores, "c-msg")
    first = SavedMessage(
        MessageBrief("Ravi", "the invoice", "+919876543210"),
        datetime(2026, 11, 15, 10, 0, tzinfo=UTC),
    )
    second = SavedMessage(
        MessageBrief("Ravi", "the revised invoice", None),
        datetime(2026, 11, 15, 10, 1, tzinfo=UTC),
    )
    await stores.calls.save_message(call_id, first)
    await stores.calls.save_message(call_id, first)
    assert (await stores.calls.load_for_post_call(call_id)).saved_message == first
    await stores.calls.save_message(call_id, second)
    assert (await stores.calls.load_for_post_call(call_id)).saved_message == second


from tests.contracts import (  # noqa: E402
    learning_contract,
    memory_writes_contract,
    notice_contract,
    post_call_contract,
    review_sequences_contract,
    rule_versioning_contract,
)

ALL_CONTRACTS = [
    value
    for name, value in sorted(
        {
            **globals(),
            **vars(notice_contract),
            **vars(post_call_contract),
            **vars(review_sequences_contract),
            **vars(learning_contract),
            **vars(rule_versioning_contract),
            **vars(memory_writes_contract),
        }.items()
    )
    if name.startswith("contract_")
]
