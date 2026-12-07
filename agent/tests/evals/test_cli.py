"""`receptionist-eval` tests: case selection and a full run printing its report."""

from __future__ import annotations

import pytest

from receptionist.core.models import Resolution
from receptionist.evals.cli import DATASETS, run_dataset, select_cases
from receptionist.evals.dataset import DatasetItem, ExpectedOutcome, load_dataset
from receptionist.evals.simulated_caller import CallerPersona
from receptionist.textmode.composition import Settings
from tests.evals.test_experiment_runner import _delivery_model

COURIER = CallerPersona(
    "Ravi", "English", "Deliver a parcel", "Find out where to leave it", "Brief"
)


def test_unknown_case_id_is_named() -> None:
    """Fails if a mistyped --case silently runs nothing."""
    with pytest.raises(ValueError, match="cap-nope"):
        select_cases(load_dataset(DATASETS / "golden.json"), ["cap-nope"])


def test_golden_dataset_loads_from_the_default_path() -> None:
    """Fails if the CLI's default dataset path doesn't point at the golden cases."""
    assert len(select_cases(load_dataset(DATASETS / "golden.json"), [])) == 5


async def test_run_prints_the_report() -> None:
    """Fails if `receptionist-eval run` can't run a case end to end and print its result."""
    item = DatasetItem(
        "cap-delivery",
        ("capability",),
        COURIER,
        "+919990000999",
        ExpectedOutcome(resolution=Resolution.DELIVERY_RESOLVED),
    )
    text = await run_dataset(
        Settings.for_tests(), [item], "t", pass3=False, model=_delivery_model()
    )
    assert "1 cases" in text
    assert "expected_outcome               1/1" in text
