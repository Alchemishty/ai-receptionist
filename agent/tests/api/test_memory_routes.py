"""Rules & Memory over the API (web design §5.7): companies, number memory, contacts and
name tokens."""

from __future__ import annotations

from fastapi import FastAPI

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.api.app import create_app
from receptionist.brain.alias_suggester import AliasSuggester
from receptionist.brain.orgs import OrgService
from receptionist.brain.ports.storage import ContactImportRow, MemoryUpdate, NameTokenEntry
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.models import Resolution
from tests.api.conftest import client_for, deps_with
from tests.api.memory_read_double import StaticMemoryReader
from tests.contracts.memory_read_contract import (
    NOW,
    contact_views,
    number_views,
    org_views,
    token_views,
)
from tests.core.factories import CONFIG

NUMBER = NumberE164("+919990000401")


def _orgs(stores: InMemoryStores) -> OrgService:
    suggester = AliasSuggester(FakeChatModel(), TimeoutConfig(), RecordingTracer())
    return OrgService(stores.orgs, stores.contacts, suggester, CONFIG)


def _app(stores: InMemoryStores, **overrides: object) -> FastAPI:
    return create_app(
        deps_with(
            orgs=_orgs(stores),
            org_store=stores.orgs,
            number_memory=stores.memory,
            blocks=stores.blocks,
            contact_writer=stores.contacts,
            tokens=stores.contacts,
            jobs=stores.jobs,
            **overrides,
        )
    )


async def test_reads_return_each_section() -> None:
    """Fails if a section's fields are lost between the reader and the page: aliases, active
    grant/hold expiries, numbers and overrides, token forms and counts."""
    reader = StaticMemoryReader(
        orgs=org_views(),
        numbers=number_views(),
        contacts=contact_views(),
        tokens=token_views(),
        now=NOW,
    )
    async with client_for(create_app(deps_with(memory=reader))) as http:
        orgs = (await http.get("/api/memory/orgs")).json()["orgs"]
        numbers = (await http.get("/api/memory/numbers", params={"limit": "1"})).json()
        contacts = (await http.get("/api/memory/contacts")).json()["contacts"]
        tokens = (await http.get("/api/memory/name-tokens")).json()["tokens"]
        bad_limit = await http.get("/api/memory/numbers", params={"limit": "0"})
    assert orgs[0] == {
        "org_id": "org-acme",
        "name": "Acme Finance",
        "aliases": ["acme", "acme fin"],
        "rejected_aliases": ["acme bank"],
        "linked_numbers": ["+919990000301"],
        "alias_questions_enabled": True,
    }
    [recent] = numbers["numbers"]
    assert recent["number_e164"] == "+919990000402"
    assert recent["forward_grant_expires_at"] is None
    assert recent["decline_hold_expires_at"] is not None
    assert contacts[0]["numbers_e164"] == ["+919990000101", "+919990000111"]
    assert (contacts[0]["spoken_form_override"], contacts[0]["spoken_name"]) == (
        "Raahul",
        "Raahul",
    )
    assert tokens[0] == {
        "token": "rahul",
        "is_name": True,
        "devanagari": "राहुल",
        "spoken_form": "Rahul",
        "source": "owner",
        "contact_count": 2,
    }
    assert bad_limit.status_code == 422


async def test_confirm_alias_widens_recognition() -> None:
    """Fails if confirming an alias isn't stored (so the variant is recognised as the
    company), or refused aliases and unknown companies aren't 422/404 naming why."""
    stores = in_memory_stores()
    acme = await stores.orgs.get_or_create("Acme Finance")
    async with client_for(_app(stores)) as http:
        confirmed = await http.post(
            f"/api/memory/orgs/{acme.org_id}/aliases", json={"alias": "Acme Fin"}
        )
        too_short = await http.post(f"/api/memory/orgs/{acme.org_id}/aliases", json={"alias": "Ac"})
        missing = await http.post("/api/memory/orgs/org-ghost/aliases", json={"alias": "Ghost Co"})
    assert confirmed.status_code == 204
    assert too_short.status_code == 422
    assert too_short.json()["error"] == "alias_rejected"
    assert missing.status_code == 404
    assert missing.json()["error"] == "org_not_found"
    assert "Acme Fin" in (await stores.orgs.all())[0].aliases


async def test_manual_block_list_round_trips() -> None:
    """Fails if blocking a number (any spelling) doesn't store its E.164 form, the list
    misses it, unblocking an unblocked number isn't 404, or a non-number isn't 422."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        blocked = await http.put("/api/memory/blocked/098200 41736")
        listed = (await http.get("/api/memory/blocked")).json()["numbers"]
        invalid = await http.put("/api/memory/blocked/not-a-number")
        unblocked = await http.delete("/api/memory/blocked/+919820041736")
        again = await http.delete("/api/memory/blocked/+919820041736")
    assert blocked.status_code == 204
    assert [n["number_e164"] for n in listed] == ["+919820041736"]
    assert invalid.status_code == 422 and invalid.json()["error"] == "invalid_number"
    assert unblocked.status_code == 204
    assert again.status_code == 404 and again.json()["error"] == "number_not_blocked"
    assert await stores.blocks.all() == ()


async def test_company_create_suggest_reject_and_disable() -> None:
    """Fails if adding a company, its suggestions, rejecting a variant or turning alias
    questions off doesn't reach the store, or a nameless company is accepted."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        created = await http.post("/api/memory/orgs", json={"name": "HDFC Bank"})
        nameless = await http.post("/api/memory/orgs", json={"name": "Pvt Ltd"})
        suggested = await http.get("/api/memory/orgs/suggest", params={"name": "HDFC Bank"})
        org_id = created.json()["org_id"]
        rejected = await http.post(
            f"/api/memory/orgs/{org_id}/rejected-aliases", json={"alias": "HDFC Life"}
        )
        disabled = await http.post(f"/api/memory/orgs/{org_id}/alias-questions/disable")
        ghost = await http.post("/api/memory/orgs/org-ghost/alias-questions/disable")
    assert created.status_code == 201
    assert created.json()["name"] == "HDFC Bank"
    assert nameless.status_code == 422
    assert suggested.status_code == 200
    assert isinstance(suggested.json()["suggestions"], list)
    assert (rejected.status_code, disabled.status_code, ghost.status_code) == (204, 204, 404)
    [org] = await stores.orgs.all()
    assert org.rejected_aliases and not org.alias_questions_enabled


async def test_forget_number_route() -> None:
    """Fails if forgetting a number doesn't clear its memory, or an unknown number isn't 404."""
    stores = in_memory_stores()
    await stores.memory.record_call(
        CallId("c1"), MemoryUpdate(NUMBER, "Ravi", None, Resolution.MESSAGE_SAVED)
    )
    async with client_for(_app(stores)) as http:
        forgot = await http.delete(f"/api/memory/numbers/{NUMBER}")
        again = await http.delete(f"/api/memory/numbers/{NUMBER}")
    assert forgot.status_code == 204
    assert again.status_code == 404
    assert again.json() == {"error": "number_not_found", "detail": f"no memory of {NUMBER}"}
    assert await stores.memory.get(NUMBER) is None


async def test_contact_edit_route_saves_and_queues_new_tokens() -> None:
    """Fails if an edit isn't saved, a renamed contact's new token isn't queued, or a blank
    name or unknown contact isn't refused."""
    stores = in_memory_stores()
    await stores.contacts.upsert_contacts(
        [ContactImportRow("Rahul", (NumberE164("+919990000101"),), None, (), False, None)]
    )
    contact = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert contact is not None
    body = {
        "display_name": "Rahul Khanna",
        "relationship": "cousin",
        "tags": ["family"],
        "is_vip": True,
        "notes": None,
        "spoken_form_override": None,
    }
    async with client_for(_app(stores)) as http:
        saved = await http.put(f"/api/memory/contacts/{contact.contact_id}", json=body)
        blank = await http.put(
            f"/api/memory/contacts/{contact.contact_id}", json={**body, "display_name": "  "}
        )
        ghost = await http.put("/api/memory/contacts/contact-ghost", json=body)
    assert saved.status_code == 204
    assert (blank.status_code, ghost.status_code) == (422, 404)
    assert ghost.json()["error"] == "contact_not_found"
    updated = await stores.contacts.find_by_number(NumberE164("+919990000101"))
    assert updated is not None and (updated.display_name, updated.is_vip) == ("Rahul Khanna", True)
    job = await stores.jobs.claim_next()
    assert job is not None and "khanna" in job.payload["tokens"]


async def test_token_edit_route() -> None:
    """Fails if a token fix isn't saved, or an unknown token or blank spoken form is accepted."""
    stores = in_memory_stores()
    await stores.contacts.save([NameTokenEntry("rahul", True, "राहुल", "Rahul", "RL", "llm")])
    async with client_for(_app(stores)) as http:
        saved = await http.put(
            "/api/memory/name-tokens/rahul", json={"devanagari": "राहूल", "spoken_form": "Raahul"}
        )
        blank = await http.put(
            "/api/memory/name-tokens/rahul", json={"devanagari": None, "spoken_form": " "}
        )
        ghost = await http.put(
            "/api/memory/name-tokens/ghost", json={"devanagari": None, "spoken_form": "Ghost"}
        )
    assert saved.status_code == 204
    assert (blank.status_code, ghost.status_code) == (422, 404)
    assert ghost.json()["error"] == "name_token_not_found"
    assert await stores.contacts.devanagari_for(["rahul"]) == {"rahul": "राहूल"}
