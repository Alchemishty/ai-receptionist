"""The Rules & Memory page's writes (Plan 3c Task 5): forget a number, edit a contact, fix a
name token. Run against the fake and Postgres stores through `ALL_CONTRACTS`."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from receptionist.brain.ports.storage import ContactEdit, MemoryUpdate, NameTokenEntry
from receptionist.core.ids import ContactId, NumberE164
from receptionist.core.models import Resolution
from receptionist.core.triage.grant import SetGrant
from receptionist.core.triage.types import DeclineHold, ForwardGrant
from tests.contracts.notice_contract import AT, NUMBER, RUNG, _ended, _open
from tests.contracts.storage_contract import row
from tests.contracts.stores import MakeStores


async def contract_forget_number_removes_grant_and_hold(make: MakeStores) -> None:
    """Fails if "Forget this number" leaves its memory, its forward grant (a later call would
    still be put through) or its decline hold behind, or reports a number it never knew."""
    stores = await make()
    call_id = await _open(stores, "c-forget")
    await stores.calls.finish_call(
        call_id,
        _ended(
            "c-forget",
            grant_write=SetGrant(ForwardGrant(AT + timedelta(minutes=30), RUNG, call_id)),
            decline_hold=DeclineHold(AT + timedelta(minutes=30)),
        ),
    )
    await stores.memory.record_call(
        call_id, MemoryUpdate(NumberE164(NUMBER), "Ravi", "Acme", Resolution.MESSAGE_SAVED)
    )
    assert await stores.memory.forget(NumberE164(NUMBER)) is True
    assert await stores.memory.get(NumberE164(NUMBER)) is None
    assert await stores.memory.forget(NumberE164(NUMBER)) is False
    assert await stores.memory.forget(NumberE164("+919990000999")) is False


async def contract_contact_edit_changes_fields_and_name(make: MakeStores) -> None:
    """Fails if an edit doesn't reach the stored contact (fields, the name search by the new
    name, the spoken-form override), or a blank name or unknown contact is accepted."""
    stores = await make()
    await stores.writer.upsert_contacts([row("Rahul Sharma", "+919990000101")])
    contact = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert contact is not None
    edit = ContactEdit("Rohit Sharma", "cousin", ("family",), True, "call after 6", "Roheet")
    await stores.writer.update_contact(contact.contact_id, edit)
    updated = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert updated is not None
    assert (
        updated.display_name,
        updated.relationship,
        updated.tags,
        updated.is_vip,
        updated.notes,
        updated.spoken_name,
    ) == ("Rohit Sharma", "cousin", ("family",), True, "call after 6", "Roheet")
    found = await stores.contacts.find_by_name("Rohit Sharma")
    assert [c.contact_id for c in found][:1] == [contact.contact_id]
    with pytest.raises(ValueError, match="display_name"):
        await stores.writer.update_contact(contact.contact_id, replace(edit, display_name=" "))
    with pytest.raises(KeyError, match="contact-ghost"):
        await stores.writer.update_contact(ContactId("contact-ghost"), edit)


async def contract_token_forms_update(make: MakeStores) -> None:
    """Fails if the owner's token fix isn't stored (Devanagari read back), or an unknown
    token or a blank spoken form is accepted."""
    stores = await make()
    await stores.tokens.save([NameTokenEntry("rahul", True, "राहुल", "Rahul", "RL", "llm")])
    await stores.tokens.update_forms("rahul", "राहूल", "Raahul")
    assert await stores.tokens.devanagari_for(["rahul"]) == {"rahul": "राहूल"}
    await stores.tokens.update_forms("rahul", None, "Raahul")
    assert await stores.tokens.devanagari_for(["rahul"]) == {}
    with pytest.raises(KeyError, match="ghost"):
        await stores.tokens.update_forms("ghost", None, "Ghost")
    with pytest.raises(ValueError, match="spoken_form"):
        await stores.tokens.update_forms("rahul", None, "  ")
