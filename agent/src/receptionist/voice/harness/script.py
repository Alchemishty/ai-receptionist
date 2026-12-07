"""Typed call scripts: what the scripted caller says and does, and what the call must achieve.

Scripts are validated at construction: an unknown step kind or field, caller speech after
hanging up, two owner answers or an unparseable caller number fail naming the problem.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from receptionist.core.models import EndedBy, Resolution
from receptionist.core.phone import Parsed, normalize_number

type CallerLanguage = Literal["en", "hi"]  # the synthesizer's language for a caller line
type NonBlankText = Annotated[str, Field(min_length=1, pattern=r"\S")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Say(_Strict):
    """Speak once the receptionist has finished its line, then `pause_ms` of silence."""

    kind: Literal["say"] = "say"
    text: NonBlankText
    language: CallerLanguage
    pause_ms: int = Field(600, ge=0)


class SayOver(_Strict):
    """Barge in once the receptionist has been heard for `after_agent_audio_ms`."""

    kind: Literal["say_over"] = "say_over"
    text: NonBlankText
    language: CallerLanguage
    after_agent_audio_ms: int = Field(ge=0)


class StaySilent(_Strict):
    kind: Literal["stay_silent"] = "stay_silent"
    seconds: float = Field(gt=0, le=120)


class HangUp(_Strict):
    kind: Literal["hang_up"] = "hang_up"


class Owner(_Strict):
    """How the scripted owner's phone answers a ring, `after_ms` after it starts."""

    kind: Literal["owner"] = "owner"
    answer: Literal["accept", "decline", "ignore"]
    after_ms: int = Field(ge=0)


type Step = Annotated[Say | SayOver | StaySilent | HangUp | Owner, Field(discriminator="kind")]
type SpokenStep = Say | SayOver


class Expectation(_Strict):
    resolution: Resolution
    ended_by: EndedBy
    saved_message: bool
    owner_rung: bool
    answered: bool = True


class CallScript(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    caller_number: str
    steps: tuple[Step, ...] = Field(min_length=1)
    expect: Expectation
    # The owner has blocked this number before the call: the runner seeds a number block
    # rule (the demo data has none).
    blocked: bool = False

    @field_validator("caller_number")
    @classmethod
    def _parseable(cls, value: str) -> str:
        if not isinstance(normalize_number(value), Parsed):
            raise ValueError(f"caller_number {value!r}: not a parseable phone number")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        owners = [step for step in self.steps if isinstance(step, Owner)]
        if len(owners) > 1:
            raise ValueError(f"script {self.name}: at most one owner step, got {len(owners)}")
        hung_up = False
        for step in self.steps:
            if hung_up and not isinstance(step, Owner):
                raise ValueError(f"script {self.name}: {step.kind} after hang_up")
            hung_up = hung_up or isinstance(step, HangUp)
        if self.blocked and (
            self.expect.answered or self.expect.resolution is not Resolution.BLOCKED
        ):
            raise ValueError(
                f"script {self.name}: a blocked number must expect answered=False and blocked"
            )
        return self

    def owner_step(self) -> Owner | None:
        return next((step for step in self.steps if isinstance(step, Owner)), None)

    def spoken_steps(self) -> tuple[SpokenStep, ...]:
        return tuple(step for step in self.steps if isinstance(step, Say | SayOver))
