"""Simulated caller tests: turn limit, its own role and timeout, fallback, prompt isolation."""

from __future__ import annotations

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole, ModelTimeout
from receptionist.core.config import TimeoutConfig
from receptionist.evals.simulated_caller import (
    CallerPersona,
    CallerResponse,
    CallerUtterance,
    SimulatedCaller,
    build_system_prompt,
)

PERSONA = CallerPersona(
    name="Vikram",
    language="English",
    purpose="Leave a message for Meera about tomorrow's meeting",
    goal="Leave a message about moving the 3pm meeting to 4pm",
    behaviour="Polite and brief",
    hidden_info={"callback": "+919800000001"},
)


def _caller(
    *items: CallerResponse | ModelTimeout, max_turns: int = 20
) -> tuple[SimulatedCaller, FakeChatModel]:
    model = FakeChatModel(structured={ModelRole.SIMULATED_CALLER: list(items)})
    return SimulatedCaller(model, PERSONA, TimeoutConfig(), max_turns), model


async def test_max_turns_ends_the_call() -> None:
    """Fails if the caller keeps talking past max_turns, which would hang an eval run."""
    caller, model = _caller(
        *(CallerResponse(text="More.", ended=False) for _ in range(5)), max_turns=2
    )
    assert not (await caller.respond("Hello")).ended
    assert not (await caller.respond("Go on")).ended
    assert await caller.respond("Anything else?") == CallerUtterance("", ended=True)
    assert len(model.structured_calls) == 2


async def test_caller_uses_its_own_role_and_timeout() -> None:
    """Fails if the caller runs on the screener role (the brain under test's model) or a
    literal timeout instead of `TimeoutConfig.simulated_caller_seconds`."""
    caller, model = _caller(CallerResponse(text="Hi, is Meera there?", ended=False))
    result = await caller.respond("Hi, this is Meera's AI assistant.")
    assert result == CallerUtterance("Hi, is Meera there?", ended=False)
    request = model.structured_calls[0]
    assert request.role is ModelRole.SIMULATED_CALLER
    assert request.timeout_seconds == TimeoutConfig().simulated_caller_seconds
    assert "Receptionist: Hi, this is Meera's AI assistant." in request.user


async def test_model_failure_hangs_up_and_names_the_failure() -> None:
    """Fails if a caller-model timeout crashes the eval run instead of ending the call with
    the reason recorded."""
    caller, _ = _caller(ModelTimeout("slow"))
    result = await caller.respond("Hello?")
    assert result.ended and result.text == ""
    assert result.failure is not None and "ModelTimeout" in result.failure


async def test_conversation_alternates_speakers() -> None:
    """Fails if the transcript the caller model sees mislabels who said what."""
    caller, model = _caller(
        CallerResponse(text="It's Vikram.", ended=False), CallerResponse(text="Bye.", ended=True)
    )
    await caller.respond("Who's calling?")
    await caller.respond("Thanks, Vikram.")
    assert model.structured_calls[1].user.splitlines() == [
        "Receptionist: Who's calling?",
        "You: It's Vikram.",
        "Receptionist: Thanks, Vikram.",
    ]


def test_system_prompt_holds_the_persona_and_no_brain_internals() -> None:
    """Fails if the persona is missing from the caller prompt, or brain terms leak into it."""
    prompt = build_system_prompt(PERSONA)
    for value in (PERSONA.name, PERSONA.purpose, PERSONA.goal, PERSONA.behaviour, "+919800000001"):
        assert value in prompt
    for term in ("screener", "triage", "policy", "risk_score"):
        assert term not in prompt.lower()
