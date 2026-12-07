"""Onboarding over the API (web design §5.8): profile, greeting preview, contact import and
Reset to demo."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI

from receptionist.adapters.fakes.storage import InMemoryDemoReset, InMemoryStores, in_memory_stores
from receptionist.api.app import create_app
from receptionist.brain.ports.demo_reset import CallLive
from receptionist.brain.ports.storage import ContactImportRow, ContactWriteResult
from receptionist.core.models import OwnerMode, OwnerProfile
from receptionist.core.triage.types import ModeSource
from tests.api.conftest import client_for, deps_with

PROFILE = {
    "display_name": "Meera Iyer",
    "spoken_name": "Meera Iyer",
    "pronoun_subject": "she",
    "pronoun_object": "her",
    "assistant_name": "Meera's assistant",
    "delivery_instructions": "Leave parcels at the gate",
    "delivery_faq": "",
}
CSV = "name,phones\nRahul Sharma,9990000101\n,9990000102\nBad Number,12\nPriya Nair,9990000101\n"
VCARD = (
    "BEGIN:VCARD\nVERSION:3.0\nFN:Asha Rao\nTEL:+91 99900 00201\nEND:VCARD\n"
    "BEGIN:VCARD\nVERSION:3.0\nFN:No Phone\nEND:VCARD\n"
)


class FakeDemoReset:
    def __init__(self, stores: InMemoryStores, live: bool = False) -> None:
        self._stores = stores
        self.live = live
        self.resets = 0

    async def reset(self, contacts: list[ContactImportRow]) -> ContactWriteResult:
        if self.live:
            raise CallLive("call call-9 is in progress (started 10:00); end it before resetting")
        self.resets += 1
        return await self._stores.contacts.upsert_contacts(contacts)


def _app(stores: InMemoryStores, **overrides: object) -> FastAPI:
    defaults: dict[str, object] = {
        "owner": stores.owner,
        "contact_writer": stores.contacts,
        "tokens": stores.contacts,
        "jobs": stores.jobs,
        "demo_reset": InMemoryDemoReset(stores),
        "rules": stores.rules,
        "org_store": stores.orgs,
        "directory": stores.contacts,
    }
    return create_app(deps_with(**{**defaults, **overrides}))


async def test_profile_get_before_onboarding_is_409() -> None:
    """Fails if a missing owner profile is a 500 or an empty 200 instead of 409 naming it."""
    async with client_for(_app(in_memory_stores())) as http:
        response = await http.get("/api/onboarding/profile")
    assert response.status_code == 409
    assert response.json()["error"] == "owner_profile_missing"


async def test_new_profile_starts_normal() -> None:
    """Fails if a first-time owner's profile isn't saved, or starts in a mode they didn't pick."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        saved = await http.put("/api/onboarding/profile", json=PROFILE)
        read = await http.get("/api/onboarding/profile")
    assert saved.status_code == 200
    assert read.json() == saved.json()
    assert saved.json()["mode"] == "normal"
    assert (await stores.owner.get_profile()).spoken_name == "Meera Iyer"


async def test_profile_put_keeps_mode_and_precedence() -> None:
    """Fails if editing the profile resets the owner's current mode, its expiry, or their
    answer to the company-precedence question."""
    stores = in_memory_stores()
    expires_at = datetime.now(UTC) + timedelta(hours=1)
    await stores.owner.save_profile(
        OwnerProfile(
            "Asha Rao",
            "Aasha Rao",
            "she",
            "her",
            "Asha's assistant",
            OwnerMode.BUSY,
            "",
            mode_source=ModeSource.AUTO,
            mode_expires_at=expires_at,
        )
    )
    async with client_for(_app(stores)) as http:
        response = await http.put("/api/onboarding/profile", json=PROFILE)
    assert response.status_code == 200
    profile = await stores.owner.get_profile()
    assert (profile.display_name, profile.mode, profile.mode_source, profile.mode_expires_at) == (
        "Meera Iyer",
        OwnerMode.BUSY,
        ModeSource.AUTO,
        expires_at,
    )


async def test_profile_fields_are_bounded() -> None:
    """Fails if a blank name or an overlong FAQ is saved instead of refused naming the field."""
    async with client_for(_app(in_memory_stores())) as http:
        blank = await http.put("/api/onboarding/profile", json={**PROFILE, "display_name": " "})
        long_faq = await http.put(
            "/api/onboarding/profile", json={**PROFILE, "delivery_faq": "x" * 2001}
        )
    assert blank.status_code == 422 and "display_name" in blank.json()["detail"]
    assert long_faq.status_code == 422 and "delivery_faq" in long_faq.json()["detail"]


async def test_greeting_preview_saves_nothing() -> None:
    """Fails if the preview differs from the greeting function's text, or saves the profile."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        unknown = await http.post(
            "/api/onboarding/greeting-preview", json={**PROFILE, "caller_name": None}
        )
        contact = await http.post(
            "/api/onboarding/greeting-preview", json={**PROFILE, "caller_name": "Rahul Sharma"}
        )
    assert unknown.status_code == 200
    assert unknown.json()["text"].startswith("Hello? This is ")
    assert contact.json()["text"].startswith("Hello? This is ")
    assert "Meera" in unknown.json()["text"]
    with pytest.raises(LookupError):  # the preview saved no profile
        await stores.owner.get_profile()


async def test_import_reports_each_skipped_row() -> None:
    """Fails if good rows aren't imported or any bad row (no name, invalid number, a duplicate
    number) is dropped without its row number and reason (Review Focus 4)."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        csv = await http.post(
            "/api/onboarding/contacts", params={"filename": "contacts.csv"}, content=CSV.encode()
        )
        vcf = await http.post(
            "/api/onboarding/contacts", params={"filename": "phone.VCF"}, content=VCARD.encode()
        )
    assert csv.status_code == 200
    body = csv.json()
    assert body["imported"] == 2
    assert (body["skipped"][0]["row"], "name" in body["skipped"][0]["reason"]) == (3, True)
    assert any(s["row"] == 4 and "'12'" in s["reason"] for s in body["skipped"])
    assert body["duplicate_numbers"] == ["+919990000101"]
    assert "rahul" in body["queued_tokens"]
    assert vcf.json()["imported"] == 1
    assert [s["row"] for s in vcf.json()["skipped"]] == [2]
    assert "no valid phone number" in vcf.json()["skipped"][0]["reason"]


async def test_unsupported_file_is_422_and_oversize_is_413() -> None:
    """Fails if a spreadsheet or a huge upload is parsed instead of refused naming the problem."""
    async with client_for(_app(in_memory_stores())) as http:
        xlsx = await http.post(
            "/api/onboarding/contacts", params={"filename": "contacts.xlsx"}, content=b"PK..."
        )
        huge = await http.post(
            "/api/onboarding/contacts",
            params={"filename": "contacts.csv"},
            content=b"name,phones\n" + b"x" * (1024 * 1024),
        )
        not_text = await http.post(
            "/api/onboarding/contacts", params={"filename": "contacts.csv"}, content=b"\xff\xfe\x00"
        )
    assert xlsx.status_code == 422
    assert ".xlsx" in xlsx.json()["detail"]
    assert huge.status_code == 413
    assert huge.json()["error"] == "file_too_large"
    assert not_text.status_code == 422


async def test_reset_refuses_while_call_live() -> None:
    """Fails if Reset to demo runs while a typed call is live in this process, or while the
    store reports a live call, instead of 409 call_live with nothing reset."""
    stores = in_memory_stores()

    class OneLiveCall:
        live_call_count = 1

    reset = FakeDemoReset(stores)
    async with client_for(_app(stores, demo_reset=reset, text_calls=OneLiveCall())) as http:
        registry = await http.post("/api/onboarding/reset-demo")
    assert registry.status_code == 409
    assert registry.json()["error"] == "call_live"
    assert reset.resets == 0
    async with client_for(_app(stores, demo_reset=FakeDemoReset(stores, live=True))) as http:
        store = await http.post("/api/onboarding/reset-demo")
    assert store.status_code == 409
    assert "call-9" in store.json()["detail"]


async def test_reset_clears_the_owner_and_loads_contacts() -> None:
    """Fails if Reset to demo keeps (or writes) an owner instead of returning to onboarding,
    or doesn't load and report the sample contacts."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        response = await http.post("/api/onboarding/reset-demo")
    assert response.status_code == 200
    assert response.json()["imported"] == 50
    with pytest.raises(LookupError):
        await stores.owner.get_profile()


async def test_complete_marks_setup_and_needs_a_profile() -> None:
    """Fails if finishing onboarding without a saved profile succeeds (Try it would show the
    call screen for no owner), or finishing doesn't mark setup complete."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        missing = await http.post("/api/onboarding/complete")
        await http.put("/api/onboarding/profile", json=PROFILE)
        done = await http.post("/api/onboarding/complete")
    assert missing.status_code == 409
    assert missing.json()["error"] == "owner_profile_missing"
    assert done.status_code == 204
    assert await stores.owner.setup_completed_at() is not None


async def test_demo_owner_after_reset_finishes_setup() -> None:
    """Fails if Use the demo owner doesn't leave a complete, set-up Aditya after a reset."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        await http.post("/api/onboarding/reset-demo")
        response = await http.post("/api/onboarding/demo-owner")
        health = await http.get("/api/health")
    assert response.status_code == 204
    assert (await stores.owner.get_profile()).display_name == "Aditya Kulkarni"
    assert health.json()["setup_complete"] is True


async def test_demo_owner_without_demo_contacts_is_409() -> None:
    """Fails if Use the demo owner on a directory missing the demo contacts errors vaguely
    instead of naming the contact and telling the tester to reset."""
    stores = in_memory_stores()
    async with client_for(_app(stores)) as http:
        response = await http.post("/api/onboarding/demo-owner")
    assert response.status_code == 409
    assert response.json()["error"] == "demo_contacts_missing"
    assert "Reset to demo" in response.json()["detail"]
