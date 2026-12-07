from dataclasses import replace

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.alias_suggester import AliasSuggester
from receptionist.brain.llm_schemas import AliasSuggestions
from receptionist.brain.orgs import OrgService
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import NameTokenEntry
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import OrgId
from receptionist.core.orgs import AliasRejectedError, build_org_index, match_org
from tests.core.factories import CONFIG


async def test_suggestions_capped_and_validated() -> None:
    """Fails if suggestions include generic/short/taken aliases, duplicate keys, or exceed
    the configured cap; suggesting alone must not create a company."""
    stores = in_memory_stores()
    await stores.orgs.get_or_create("Other")
    model = FakeChatModel(
        structured={
            ModelRole.ALIAS_SUGGESTER: [
                AliasSuggestions(aliases=["AGF", "bank", "xx", "Other", "Acme"])
            ]
        }
    )
    service = OrgService(
        stores.orgs,
        stores.contacts,
        AliasSuggester(model, TimeoutConfig(), RecordingTracer()),
        replace(CONFIG, alias_suggestions_max=2),
    )
    assert await service.suggest("Acme Global Finance") == ("agf", "Acme")
    assert [o.name for o in await stores.orgs.all()] == ["Other"]


@pytest.mark.parametrize("complete", [True, False])
async def test_devanagari_suggestion_needs_every_token(complete: bool) -> None:
    """Fails if a partial transliteration is suggested or complete stored forms are ignored."""
    stores = in_memory_stores()
    entries = [NameTokenEntry("acme", False, "ऐक्मी", "Acme", "acme", "owner")]
    if complete:
        entries.append(NameTokenEntry("finance", False, "फाइनेंस", "Finance", "finance", "owner"))
    await stores.contacts.save(entries)
    model = FakeChatModel(structured={ModelRole.ALIAS_SUGGESTER: [AliasSuggestions(aliases=[])]})
    service = OrgService(
        stores.orgs,
        stores.contacts,
        AliasSuggester(model, TimeoutConfig(), RecordingTracer()),
        CONFIG,
    )
    assert await service.suggest("Acme Finance") == (("ऐक्मी फाइनेंस",) if complete else ())


async def test_confirm_alias_widens_recognition() -> None:
    """Fails if a confirmed alias doesn't make the variant match the company (recognising
    the claimed company name), or a dangerous alias or a missing company is accepted."""
    stores = in_memory_stores()
    service = OrgService(
        stores.orgs,
        stores.contacts,
        AliasSuggester(FakeChatModel(), TimeoutConfig(), RecordingTracer()),
        CONFIG,
    )
    bank = await service.add("HDFC Bank")
    assert (await service.add("HDFC Bank")).org_id == bank.org_id
    await service.confirm_alias(bank.org_id, "HDFC")
    assert match_org("HDFC", build_org_index(await stores.orgs.all())) == bank.org_id
    with pytest.raises(AliasRejectedError):
        await service.confirm_alias(bank.org_id, "Bank")
    with pytest.raises(KeyError, match="missing"):
        await service.confirm_alias(OrgId("missing"), "Another")


async def test_empty_company_name_fails_loudly() -> None:
    """Fails if an empty company name consumes a model call or silently creates a company."""
    stores = in_memory_stores()
    model = FakeChatModel()
    service = OrgService(
        stores.orgs,
        stores.contacts,
        AliasSuggester(model, TimeoutConfig(), RecordingTracer()),
        CONFIG,
    )
    with pytest.raises(ValueError, match="company name"):
        await service.suggest("Pvt Ltd")
    with pytest.raises(ValueError, match="company name"):
        await service.add(" ")
    assert model.structured_calls == []
