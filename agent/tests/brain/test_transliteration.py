import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.llm_schemas import TokenTransliteration, TransliterationBatch
from receptionist.brain.ports.models import ModelRole, ModelTimeout
from receptionist.brain.transliteration import TransliterationJob
from receptionist.core.config import TimeoutConfig
from receptionist.core.identity.keys import name_key


def batch(*tokens: str) -> TransliterationBatch:
    return TransliterationBatch(
        items=[
            TokenTransliteration(token=t, is_name=True, devanagari=f"<{t}>", spoken_form=t.title())
            for t in tokens
        ]
    )


async def test_tokens_saved_with_devanagari_and_spoken_form() -> None:
    """Fails if transliteration results aren't stored for matching and pronunciation."""
    stores = in_memory_stores()
    model = FakeChatModel(structured={ModelRole.TRANSLITERATION: [batch("priya", "verma")]})
    await TransliterationJob(model, stores.contacts, TimeoutConfig(), RecordingTracer()).run(
        ["priya", "verma"]
    )
    assert await stores.contacts.known(["priya", "verma"]) == {"priya", "verma"}


async def test_batches_capped_at_200() -> None:
    """Fails if one LLM call is asked to transliterate more than 200 tokens."""
    tokens = [f"t{i}" for i in range(450)]
    model = FakeChatModel(
        structured={
            ModelRole.TRANSLITERATION: [
                batch(*tokens[:200]),
                batch(*tokens[200:400]),
                batch(*tokens[400:]),
            ]
        }
    )
    await TransliterationJob(
        model, in_memory_stores().contacts, TimeoutConfig(), RecordingTracer()
    ).run(tokens)
    assert [len(r.user.split("\n")) for r in model.structured_calls] == [200, 200, 50]


async def test_missing_tokens_get_romanised_fallback() -> None:
    """Fails if a token the model skipped is left with no pronunciation at all."""
    stores = in_memory_stores()
    model = FakeChatModel(structured={ModelRole.TRANSLITERATION: [batch("priya")]})
    await TransliterationJob(model, stores.contacts, TimeoutConfig(), RecordingTracer()).run(
        ["priya", "venkatesh"]
    )
    assert await stores.contacts.known(["venkatesh"]) == {"venkatesh"}


async def test_model_failure_raises_for_job_retry() -> None:
    """Fails if a transliteration outage is swallowed instead of retried by the job queue."""
    model = FakeChatModel(structured={ModelRole.TRANSLITERATION: [ModelTimeout("slow")]})
    with pytest.raises(ModelTimeout):
        await TransliterationJob(
            model, in_memory_stores().contacts, TimeoutConfig(), RecordingTracer()
        ).run(["priya"])


async def test_stored_keys_use_name_key() -> None:
    """Fails if a stored token key is the old `phonetic_key`, so the learning-only
    `find_by_name` disagrees with the snapshot's name index on Devanagari names."""
    stores = in_memory_stores()
    model = FakeChatModel(structured={ModelRole.TRANSLITERATION: [TransliterationBatch(items=[])]})
    await TransliterationJob(model, stores.contacts, TimeoutConfig(), RecordingTracer()).run(
        ["राहुल"]
    )
    (entry,) = stores.contacts.name_token_entries()
    assert entry.phonetic_key == name_key("राहुल")
