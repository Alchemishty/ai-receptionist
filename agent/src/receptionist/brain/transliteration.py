"""Transliterate unseen name tokens in batches; tokens the model skips get a romanised fallback."""

from __future__ import annotations

from collections.abc import Sequence

from receptionist.brain.llm_schemas import TransliterationBatch
from receptionist.brain.ports.models import ChatModel, ModelRole, StructuredRequest
from receptionist.brain.ports.storage import NameTokenEntry, NameTokenStore
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.prompts import load_prompt
from receptionist.core.config import TimeoutConfig
from receptionist.core.identity.keys import name_key

BATCH_SIZE = 200
_PROMPT = load_prompt("transliterate_v1")


class TransliterationJob:
    def __init__(
        self, model: ChatModel, tokens: NameTokenStore, timeouts: TimeoutConfig, tracer: Tracer
    ) -> None:
        self._model = model
        self._tokens = tokens
        self._timeouts = timeouts
        self._tracer = tracer

    async def run(self, tokens: Sequence[str]) -> None:
        for start in range(0, len(tokens), BATCH_SIZE):
            await self._run_batch(tokens[start : start + BATCH_SIZE])

    async def _run_batch(self, batch: Sequence[str]) -> None:
        request = StructuredRequest(
            ModelRole.TRANSLITERATION,
            _PROMPT.text,
            "\n".join(batch),
            TransliterationBatch,
            self._timeouts.transliteration_batch_seconds,
            _PROMPT.version,
            max_output_tokens=16000,
        )
        async with self._tracer.span("transliteration.batch", size=len(batch)) as span:
            result = await self._model.structured(request)
            wanted = set(batch)
            returned = {item.token: item for item in result.items if item.token in wanted}
            entries = [
                NameTokenEntry(
                    token,
                    item.is_name,
                    item.devanagari,
                    item.spoken_form,
                    name_key(token),
                    "llm",
                )
                for token, item in returned.items()
            ]
            missing = [t for t in batch if t not in returned]
            entries += [
                NameTokenEntry(t, True, None, t.capitalize(), name_key(t), "romanised_fallback")
                for t in missing
            ]
            span.set(missing=len(missing))
            await self._tokens.save(entries)
