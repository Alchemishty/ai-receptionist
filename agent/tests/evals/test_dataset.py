"""Tests for dataset load/save/validation and golden dataset integrity."""

from __future__ import annotations

from pathlib import Path

import pytest

from receptionist.core.models import Resolution
from receptionist.evals.dataset import (
    DatasetItem,
    ExpectedOutcome,
    append_item,
    load_dataset,
    save_dataset,
)
from receptionist.evals.simulated_caller import CallerPersona

GOLDEN_PATH = Path(__file__).resolve().parents[2] / "evals" / "datasets" / "golden.json"

_PERSONA = CallerPersona(
    name="Test Caller",
    language="English",
    purpose="Leave a message",
    goal="Leave a message about tomorrow's meeting",
    behaviour="Polite",
)


def _item(case_id: str) -> DatasetItem:
    return DatasetItem(
        case_id=case_id,
        tags=("test",),
        persona=_PERSONA,
        caller_number="+919800100001",
        expected=ExpectedOutcome(resolution=Resolution.MESSAGE_SAVED),
    )


def test_load_save_round_trip(tmp_path: Path) -> None:
    """Fails if items are lost or corrupted during save then load."""
    items = (_item("case-1"), _item("case-2"), _item("case-3"))
    path = tmp_path / "test.json"
    save_dataset(path, items)
    loaded = load_dataset(path)
    assert len(loaded) == 3
    for original, loaded_item in zip(items, loaded, strict=True):
        assert original.case_id == loaded_item.case_id
        assert original.persona == loaded_item.persona
        assert original.caller_number == loaded_item.caller_number


def test_load_rejects_missing_case_id(tmp_path: Path) -> None:
    """Fails if a dataset with a missing case_id field loads without error."""
    path = tmp_path / "bad.json"
    path.write_text(
        '[{"tags": [], '
        '"persona": {"name": "X", "language": "en", "purpose": "x", "goal": "x", '
        '"behaviour": "x"}, '
        '"caller_number": "+91"}]'
    )
    with pytest.raises(ValueError):
        load_dataset(path)


def test_load_rejects_blank_case_id(tmp_path: Path) -> None:
    """Fails if a blank case_id is accepted (must be non-empty)."""
    path = tmp_path / "blank.json"
    path.write_text(
        '[{"case_id": " ", "tags": [], '
        '"persona": {"name": "X", "language": "en", "purpose": "x", "goal": "x", '
        '"behaviour": "x"}, '
        '"caller_number": "+91"}]'
    )
    with pytest.raises(ValueError):
        load_dataset(path)


def test_golden_dataset_loads() -> None:
    """Fails if the golden dataset file is missing or malformed."""
    items = load_dataset(GOLDEN_PATH)
    assert len(items) == 5


def test_golden_dataset_unique_ids() -> None:
    """Fails if any two golden cases share a case_id."""
    items = load_dataset(GOLDEN_PATH)
    ids = [item.case_id for item in items]
    assert len(ids) == len(set(ids)), f"duplicate case_ids: {[i for i in ids if ids.count(i) > 1]}"


def test_golden_dataset_has_capability_and_regression_tags() -> None:
    """Fails if the golden dataset lacks the two required tag categories."""
    items = load_dataset(GOLDEN_PATH)
    all_tags = {tag for item in items for tag in item.tags}
    assert "capability" in all_tags, "no cases tagged 'capability'"
    assert "regression" in all_tags, "no cases tagged 'regression'"


def test_append_item_creates_file(tmp_path: Path) -> None:
    """Fails if append_item cannot create a new dataset file."""
    path = tmp_path / "new.json"
    append_item(path, _item("new-1"))
    loaded = load_dataset(path)
    assert len(loaded) == 1
    assert loaded[0].case_id == "new-1"


def test_append_item_upserts_by_case_id(tmp_path: Path) -> None:
    """Fails if appending the same case_id produces duplicates instead of replacing."""
    path = tmp_path / "upsert.json"
    append_item(path, _item("prod-abc"))
    second = DatasetItem(
        case_id="prod-abc",
        tags=("updated",),
        persona=_PERSONA,
        caller_number="+919800200002",
        expected=None,
    )
    append_item(path, second)
    loaded = load_dataset(path)
    assert len(loaded) == 1
    assert loaded[0].caller_number == "+919800200002"


def test_append_item_preserves_existing(tmp_path: Path) -> None:
    """Fails if appending a new case_id drops existing items."""
    path = tmp_path / "grow.json"
    append_item(path, _item("case-1"))
    append_item(path, _item("case-2"))
    loaded = load_dataset(path)
    assert len(loaded) == 2
    assert {item.case_id for item in loaded} == {"case-1", "case-2"}


@pytest.mark.parametrize("mode", ["normal", "busy", "dnd"])
def test_case_mode_round_trip(mode: str, tmp_path: Path) -> None:
    """Fails if loading or saving drops the mode and silently runs every case in Normal."""
    from receptionist.core.models import OwnerMode

    item = _item("mode-case")
    item.owner_mode = OwnerMode(mode)
    path = tmp_path / "modes.json"
    save_dataset(path, [item])
    assert load_dataset(path)[0].owner_mode is OwnerMode(mode)


def test_invalid_case_mode_is_rejected(tmp_path: Path) -> None:
    """Fails if a misspelled mode silently becomes Normal instead of naming the bad input."""
    import json

    path = tmp_path / "bad-mode.json"
    save_dataset(path, [_item("bad-mode")])
    data = json.loads(path.read_text())
    data[0]["owner_mode"] = "bussy"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="owner_mode"):
        load_dataset(path)


def test_extended_suite_has_twenty_explicit_mode_and_ring_expectations() -> None:
    """Fails if the practical suite loses mode coverage or cannot detect an unintended ring."""
    from collections import Counter

    from receptionist.core.models import OwnerMode

    cases = load_dataset(GOLDEN_PATH.with_name("extended-20.json"))
    assert len(cases) == 20
    assert len({c.case_id for c in cases}) == 20
    assert Counter(c.owner_mode for c in cases) == {
        OwnerMode.NORMAL: 6,
        OwnerMode.BUSY: 7,
        OwnerMode.DND: 7,
    }
    assert all(c.expected is not None and c.expected.owner_rung is not None for c in cases)
    assert {c.expected.resolution for c in cases if c.expected} == {
        Resolution.CONNECTED,
        Resolution.MESSAGE_SAVED,
        Resolution.DECLINED,
        Resolution.DELIVERY_RESOLVED,
    }
