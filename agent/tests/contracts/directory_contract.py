"""Behaviour every DirectorySource must share (fake and Postgres). Each function is one
contract; the stores write the data, the source reads it back."""

import pytest

from receptionist.brain.ports.storage import NameTokenEntry
from receptionist.core.identity.name_index import TokenId, lookup_token
from receptionist.core.ids import NumberE164
from receptionist.core.models import RuleAction, RuleScope, RuleStatus
from tests.contracts.storage_contract import OWNER_PROFILE, _rule, row
from tests.contracts.stores import MakeStores

RAHUL = NumberE164("+919990000101")
RAHUL_WORK = NumberE164("+919990000111")
PRIYA = NumberE164("+919990000104")
STRANGER = NumberE164("+919990000777")


async def contract_load_returns_consistent_snapshot(make: MakeStores) -> None:
    """Fails if a source's snapshot differs from what the stores hold (pipeline tests on the
    fake would then prove nothing about Postgres): contacts by every number, active rules by
    target, manual blocks, VIP-first keyterms, companies and the owner."""
    stores = await make()
    await stores.owner.save_profile(OWNER_PROFILE)
    await stores.writer.upsert_contacts(
        [row("Rahul Sharma", RAHUL, RAHUL_WORK), row("Priya Nair", PRIYA, vip=True)]
    )
    rahul = await stores.contacts.find_by_number(RAHUL)
    assert rahul is not None
    acme_id = (await stores.orgs.get_or_create("Acme Loans")).org_id
    for rule in (
        _rule("n1", RuleScope.NUMBER, STRANGER, RuleAction.DECLINE),
        _rule("c1", RuleScope.CONTACT, rahul.contact_id, RuleAction.ALWAYS_RING),
        _rule("w1", RuleScope.WORD, "acme loans", RuleAction.TAKE_MESSAGE),
        _rule("p1", RuleScope.NUMBER, RAHUL, RuleAction.DECLINE, RuleStatus.PROPOSED),
    ):
        await stores.rules.save(rule)
    await stores.blocks.block(STRANGER, None)

    snapshot = await stores.directory.load()

    assert snapshot.owner == OWNER_PROFILE
    assert {n: c.display_name for n, c in snapshot.contacts_by_number.items()} == {
        RAHUL: "Rahul Sharma",
        RAHUL_WORK: "Rahul Sharma",
        PRIYA: "Priya Nair",
    }
    assert snapshot.contacts_by_number[RAHUL].contact_id == rahul.contact_id
    caller = snapshot.rules_for(RAHUL, rahul.contact_id)
    assert caller.number_rules == ()  # the proposed rule never applies
    assert [r.rule_id for r in caller.contact_rules] == ["c1"]
    assert [r.rule_id for r in caller.word_rules] == ["w1"]
    assert [r.rule_id for r in snapshot.rules_for(STRANGER, None).number_rules] == ["n1"]
    assert snapshot.blocked_numbers == frozenset({STRANGER})
    assert snapshot.keyterms == ("Priya Nair", "Rahul Sharma")
    assert snapshot.org_index.by_key["acme loans"] == acme_id
    assert snapshot.org_index.orgs[acme_id].name == "Acme Loans"
    assert snapshot.version


async def contract_load_sees_later_writes(make: MakeStores) -> None:
    """Fails if a source caches its first read, so a reload never shows the owner's edits."""
    stores = await make()
    await stores.owner.save_profile(OWNER_PROFILE)
    first = await stores.directory.load()
    await stores.writer.upsert_contacts([row("Rahul Sharma", RAHUL)])
    second = await stores.directory.load()
    assert RAHUL not in first.contacts_by_number and RAHUL in second.contacts_by_number


async def contract_load_without_owner_raises(make: MakeStores) -> None:
    """Fails if a directory without an owner profile loads with a placeholder owner, so the
    greeting names nobody and the worker starts anyway."""
    stores = await make()
    with pytest.raises(LookupError, match="owner profile"):
        await stores.directory.load()


async def contract_snapshot_includes_names_and_contacts(make: MakeStores) -> None:
    """Fails if the snapshot lacks the name index or contacts by id (identity design §3.2),
    so screening can't find a caller by name, or finds one only on one source: every contact
    by id (numberless ones too), each contact's ordered tokens, and a token's Devanagari form."""
    stores = await make()
    await stores.owner.save_profile(OWNER_PROFILE)
    await stores.writer.upsert_contacts([row("Rahul Sharma", RAHUL), row("Priya Nair")])
    await stores.tokens.save([NameTokenEntry("rahul", True, "राहुल", "Rahul", "rahul", "llm")])
    rahul = await stores.contacts.find_by_number(RAHUL)
    assert rahul is not None

    snapshot = await stores.directory.load()

    assert snapshot.contacts_by_id[rahul.contact_id] == rahul
    assert sorted(c.display_name for c in snapshot.contacts_by_id.values()) == [
        "Priya Nair",
        "Rahul Sharma",
    ]
    names = snapshot.names
    assert names.contact_tokens[rahul.contact_id] == (TokenId("rahul"), TokenId("sharma"))
    ids, _ = lookup_token("राहुल", names)
    assert ids == frozenset({TokenId("rahul")})
    assert names.contacts_by_token[TokenId("rahul")] == frozenset({rahul.contact_id})


ALL_DIRECTORY_CONTRACTS = [
    value for name, value in sorted(globals().items()) if name.startswith("contract_")
]
