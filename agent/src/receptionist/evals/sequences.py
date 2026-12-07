"""Multi-call sequence evals: the receptionist's memory across calls.

A sequence's steps share one seeded set of stores: each step's post-call job runs before the
next call, so what the receptionist learned is there when the same caller rings again.
Owner steps between calls (answering a question, adding a rule) are not built (plan 4).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import structlog
from pydantic import BaseModel

from receptionist.brain.ports.models import ChatModel
from receptionist.brain.ports.storage import CheckVerdict
from receptionist.evals.dataset import DatasetItem, DatasetItemModel, to_item
from receptionist.evals.runner import CaseResult, ExperimentRunner, run_case, seeded_background
from receptionist.textmode.composition import Settings

_log = structlog.get_logger()


@dataclass(frozen=True)
class SequenceCase:
    sequence_id: str
    steps: tuple[DatasetItem, ...]
    description: str = ""


@dataclass(frozen=True)
class SequenceResult:
    sequence_id: str
    steps: tuple[CaseResult, ...]

    @property
    def all_passed(self) -> bool:
        return all(
            step.expected_match is not False
            and step.caller_failure is None
            and all(score.verdict is not CheckVerdict.FAIL for score in step.scores)
            for step in self.steps
        )


class _SequenceModel(BaseModel):
    sequence_id: str
    description: str = ""
    steps: list[DatasetItemModel]


class _SequenceFile(BaseModel):
    sequences: list[_SequenceModel]


def load_sequences(path: Path) -> tuple[SequenceCase, ...]:
    """Load and validate a sequences JSON file. Raises `ValueError` naming the file."""
    try:
        parsed = _SequenceFile.model_validate_json(
            f'{{"sequences": {path.read_text(encoding="utf-8")}}}'
        )
    except Exception as error:
        raise ValueError(f"{path}: {error}") from error
    return tuple(
        SequenceCase(s.sequence_id, tuple(to_item(step) for step in s.steps), s.description)
        for s in parsed.sequences
    )


async def run_sequence(
    settings: Settings, model: ChatModel | None, case: SequenceCase, max_turns: int = 20
) -> SequenceResult:
    if settings.database is not None:
        run = await ExperimentRunner(settings, model, max_turns).run(case.steps, case.sequence_id)
        return SequenceResult(case.sequence_id, run.cases)
    background = await seeded_background(settings, model)
    steps: list[CaseResult] = []
    for item in case.steps:
        step = await run_case(settings, background, item, max_turns)
        steps.append(step)
        _log.info(
            "eval_sequence_step_complete",
            sequence_id=case.sequence_id,
            case_id=item.case_id,
            mismatches=step.mismatches,
        )
    await background.flush()
    return SequenceResult(case.sequence_id, tuple(steps))
