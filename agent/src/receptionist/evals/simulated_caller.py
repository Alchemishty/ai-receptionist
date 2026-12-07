"""A simulated caller driven by an LLM persona for eval runs.

The harness owns the turn limit: after `max_turns` the caller hangs up whatever the model says.
The prompt holds only the persona and conversation mechanics, never the brain's prompt or
internals. It runs on its own model role (`SIMULATED_CALLER`), separate from the brain. A model
failure hangs up and names the failure.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

import structlog
from pydantic import BaseModel

from receptionist.brain.ports.models import ChatModel, ModelFailure, ModelRole, StructuredRequest
from receptionist.core.config import TimeoutConfig

PROMPT_VERSION = "simulated-caller-v2"
_log = structlog.get_logger()


@dataclass(frozen=True)
class CallerPersona:
    name: str
    language: str
    purpose: str
    goal: str
    behaviour: str
    hidden_info: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CallerUtterance:
    text: str
    ended: bool  # the caller hangs up after saying `text`
    failure: str | None = None  # why the caller model gave up, when it did


class CallerResponse(BaseModel):
    text: str
    ended: bool


_SYSTEM_TEMPLATE = """\
You are role-playing a phone caller named {name}.
You are calling someone's phone. An AI assistant has answered.

Language preference: {language}
Your purpose for calling: {purpose}
Your goal: {goal}
How you behave: {behaviour}
{hidden_section}
Reply with what you say next, naturally, as this caller would. When your goal is achieved or
you decide to hang up, set "ended" to true.

Never reveal that you are an AI or a simulated caller."""


def build_system_prompt(persona: CallerPersona) -> str:
    hidden_section = ""
    if persona.hidden_info:
        lines = "\n".join(f"- {k}: {v}" for k, v in persona.hidden_info.items())
        hidden_section = f"\nInformation you know (share only if asked):\n{lines}\n"
    return _SYSTEM_TEMPLATE.format(
        name=persona.name,
        language=persona.language,
        purpose=persona.purpose,
        goal=persona.goal,
        behaviour=persona.behaviour,
        hidden_section=hidden_section,
    )


class SimulatedCaller:
    def __init__(
        self,
        model: ChatModel,
        persona: CallerPersona,
        timeouts: TimeoutConfig,
        max_turns: int = 20,
    ) -> None:
        self._model = model
        self._persona = persona
        self._timeout_seconds = timeouts.simulated_caller_seconds
        self._max_turns = max_turns
        self._system = build_system_prompt(persona)
        self._turn_count = 0
        self._transcript: list[str] = []

    async def respond(self, agent_utterance: str) -> CallerUtterance:
        self._turn_count += 1
        if self._turn_count > self._max_turns:
            return CallerUtterance("", ended=True)
        self._transcript.append(f"Receptionist: {agent_utterance}")
        try:
            response = await self._model.structured(
                StructuredRequest(
                    role=ModelRole.SIMULATED_CALLER,
                    system=self._system,
                    user="\n".join(self._transcript),
                    schema=CallerResponse,
                    timeout_seconds=self._timeout_seconds,
                    prompt_version=PROMPT_VERSION,
                )
            )
        except ModelFailure as error:
            failure = f"{type(error).__name__}: {error}"
            _log.warning("simulated_caller_failed", persona=self._persona.name, failure=failure)
            return CallerUtterance("", ended=True, failure=failure)
        self._transcript.append(f"You: {response.text}")
        return CallerUtterance(response.text, ended=response.ended)
