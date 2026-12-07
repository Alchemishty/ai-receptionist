"""Dataset format for eval golden cases: load, save, validate.

A dataset is a JSON array of ``DatasetItem`` objects.  Each item carries a
``CallerPersona`` and an optional ``ExpectedOutcome`` for the experiment
runner to verify after the call completes.

An item may also carry a ``CaseSpec``: setup on top of the eval seed (extra saved contacts)
and plain-language pass/fail criteria that a judge grades one at a time, given the case's
policy facts. Criteria describe observable behaviour and outcome, never exact wording or the
tool sequence.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from receptionist.core.models import EndedBy, OwnerMode, Resolution
from receptionist.evals.simulated_caller import CallerPersona


class ExpectedOutcome(BaseModel):
    resolution: Resolution | None = None
    ended_by: EndedBy | None = None
    saved_message: bool | None = None
    owner_rung: bool | None = None


class ExtraContact(BaseModel):
    """A saved contact added to the eval seed for one case."""

    name: Annotated[str, StringConstraints(min_length=1)]
    number_e164: Annotated[str, StringConstraints(pattern=r"^\+\d{8,15}$")]
    relationship: str | None = None
    tags: tuple[str, ...] = ()


_CriterionId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]+$")]
_CriterionText = Annotated[str, StringConstraints(min_length=1)]


class _CaseSpecModel(BaseModel):
    extra_contacts: tuple[ExtraContact, ...] = ()
    policy_facts: Annotated[str, StringConstraints(min_length=1)]
    pass_criteria: dict[_CriterionId, _CriterionText] = Field(default_factory=dict)
    fail_criteria: dict[_CriterionId, _CriterionText] = Field(default_factory=dict)
    ungated_checks: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _criterion_ids_unique(self) -> _CaseSpecModel:
        shared = sorted(set(self.pass_criteria) & set(self.fail_criteria))
        if shared:
            raise ValueError(f"criterion ids used as both pass and fail criteria: {shared}")
        return self


@dataclass(frozen=True)
class CaseSpec:
    """Setup and criteria for one case. `policy_facts` tells the judges what the owner's
    setup makes correct (e.g. whether the person asked for is a known family member)."""

    policy_facts: str
    extra_contacts: tuple[ExtraContact, ...] = ()
    pass_criteria: Mapping[str, str] = field(default_factory=dict)
    fail_criteria: Mapping[str, str] = field(default_factory=dict)
    # Checks still scored and reported but not deciding whether the case passes (e.g. tone
    # judges on a case about conversation handling).
    ungated_checks: tuple[str, ...] = ()


class _PersonaModel(BaseModel):
    name: str
    language: str
    purpose: str
    goal: str
    behaviour: str
    hidden_info: dict[str, str] = Field(default_factory=dict)


class DatasetItemModel(BaseModel):
    case_id: Annotated[str, StringConstraints(min_length=1)]
    tags: tuple[str, ...] = ()
    persona: _PersonaModel
    caller_number: str
    expected: ExpectedOutcome | None = None
    owner_mode: OwnerMode | None = None
    spec: _CaseSpecModel | None = None

    @field_validator("case_id")
    @classmethod
    def _case_id_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("case_id must not be blank")
        return v


class DatasetItem:
    __slots__ = ("caller_number", "case_id", "expected", "owner_mode", "persona", "spec", "tags")

    def __init__(
        self,
        case_id: str,
        tags: tuple[str, ...],
        persona: CallerPersona,
        caller_number: str,
        expected: ExpectedOutcome | None,
        owner_mode: OwnerMode | None = None,
        spec: CaseSpec | None = None,
    ) -> None:
        self.case_id = case_id
        self.tags = tags
        self.persona = persona
        self.caller_number = caller_number
        self.expected = expected
        self.owner_mode = owner_mode
        self.spec = spec

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DatasetItem):
            return NotImplemented
        return (
            self.case_id == other.case_id
            and self.tags == other.tags
            and self.persona == other.persona
            and self.caller_number == other.caller_number
            and self.owner_mode == other.owner_mode
            and self.expected == other.expected
            and self.spec == other.spec
        )


class _DatasetFile(BaseModel):
    items: list[DatasetItemModel]


def _to_spec(model: _CaseSpecModel | None) -> CaseSpec | None:
    if model is None:
        return None
    return CaseSpec(
        policy_facts=model.policy_facts,
        extra_contacts=model.extra_contacts,
        pass_criteria=dict(model.pass_criteria),
        fail_criteria=dict(model.fail_criteria),
        ungated_checks=model.ungated_checks,
    )


def _to_spec_model(spec: CaseSpec | None) -> _CaseSpecModel | None:
    if spec is None:
        return None
    return _CaseSpecModel(
        extra_contacts=spec.extra_contacts,
        policy_facts=spec.policy_facts,
        pass_criteria=dict(spec.pass_criteria),
        fail_criteria=dict(spec.fail_criteria),
        ungated_checks=spec.ungated_checks,
    )


def to_item(model: DatasetItemModel) -> DatasetItem:
    return DatasetItem(
        case_id=model.case_id,
        tags=model.tags,
        persona=CallerPersona(
            name=model.persona.name,
            language=model.persona.language,
            purpose=model.persona.purpose,
            goal=model.persona.goal,
            behaviour=model.persona.behaviour,
            hidden_info=model.persona.hidden_info,
        ),
        caller_number=model.caller_number,
        expected=model.expected,
        owner_mode=model.owner_mode,
        spec=_to_spec(model.spec),
    )


def _to_model(item: DatasetItem) -> DatasetItemModel:
    return DatasetItemModel(
        case_id=item.case_id,
        tags=item.tags,
        persona=_PersonaModel(
            name=item.persona.name,
            language=item.persona.language,
            purpose=item.persona.purpose,
            goal=item.persona.goal,
            behaviour=item.persona.behaviour,
            hidden_info=dict(item.persona.hidden_info),
        ),
        caller_number=item.caller_number,
        expected=item.expected,
        owner_mode=item.owner_mode,
        spec=_to_spec_model(item.spec),
    )


def load_dataset(path: Path) -> tuple[DatasetItem, ...]:
    """Load and validate a dataset JSON file.  Raises ``ValueError`` on schema errors."""
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = _DatasetFile.model_validate_json(f'{{"items": {raw}}}')
    except Exception as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return tuple(to_item(m) for m in parsed.items)


def save_dataset(path: Path, items: Sequence[DatasetItem]) -> None:
    """Write a dataset to a JSON file (pretty-printed)."""
    file = _DatasetFile(items=[_to_model(item) for item in items])
    path.write_text(
        "[\n"
        + ",\n".join(m.model_dump_json(indent=2, exclude_none=True) for m in file.items)
        + "\n]\n",
        encoding="utf-8",
    )


def append_item(path: Path, item: DatasetItem) -> None:
    """Upsert an item into the dataset file: replaces if case_id exists, appends otherwise."""
    existing: list[DatasetItem] = list(load_dataset(path)) if path.exists() else []
    replaced = False
    for i, old in enumerate(existing):
        if old.case_id == item.case_id:
            existing[i] = item
            replaced = True
            break
    if not replaced:
        existing.append(item)
    save_dataset(path, existing)
