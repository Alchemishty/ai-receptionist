"""Bounded, structured company alias suggestions; the owner confirms every alias."""

from receptionist.brain.llm_schemas import AliasSuggestions
from receptionist.brain.ports.models import ChatModel, ModelRole, StructuredRequest
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.prompts import load_prompt
from receptionist.core.config import TimeoutConfig

_PROMPT = load_prompt("suggest_aliases_v1")


class AliasSuggester:
    def __init__(self, model: ChatModel, timeouts: TimeoutConfig, tracer: Tracer) -> None:
        self._model = model
        self._timeouts = timeouts
        self._tracer = tracer

    async def suggest(self, name: str) -> tuple[str, ...]:
        async with self._tracer.span("alias_suggester.suggest") as span:
            try:
                result = await self._model.structured(
                    StructuredRequest(
                        ModelRole.ALIAS_SUGGESTER,
                        _PROMPT.text,
                        name,
                        AliasSuggestions,
                        self._timeouts.alias_suggester_seconds,
                        _PROMPT.version,
                    )
                )
            except Exception as error:
                span.error(type(error).__name__)
                raise
        return tuple(result.aliases)
