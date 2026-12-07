"""Sequence eval tests: the dataset loads, and steps share stores so memory carries over."""

from __future__ import annotations

from pathlib import Path

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole
from receptionist.core.models import PurposeCategory, Resolution
from receptionist.evals.dataset import DatasetItem, ExpectedOutcome
from receptionist.evals.judges import JUDGE_PROMPTS, JudgeResponse
from receptionist.evals.sequences import SequenceCase, load_sequences, run_sequence
from receptionist.evals.simulated_caller import CallerPersona, CallerResponse
from receptionist.textmode.composition import Settings
from tests.brain.test_post_call import analysis
from tests.brain.test_screener import screened

SEQUENCES_PATH = Path(__file__).resolve().parents[2] / "evals" / "datasets" / "sequences.json"
COURIER = CallerPersona(
    "Ravi", "English", "Deliver a parcel", "Find out where to leave it", "Brief"
)


def test_sequences_dataset_loads_with_shared_numbers() -> None:
    """Fails if the sequences file doesn't load through the typed loader (the review: nothing
    loaded it), or a sequence's steps use different numbers (the point is memory)."""
    sequences = load_sequences(SEQUENCES_PATH)
    assert len(sequences) >= 5
    step_ids = [step.case_id for s in sequences for step in s.steps]
    assert len(step_ids) == len(set(step_ids))
    for sequence in sequences:
        assert len(sequence.steps) >= 2
        assert len({step.caller_number for step in sequence.steps}) == 1


def test_malformed_sequences_file_names_the_file(tmp_path: Path) -> None:
    """Fails if a broken sequences file raises without naming the file."""
    path = tmp_path / "bad.json"
    path.write_text('[{"sequence_id": "s"}]', encoding="utf-8")
    with pytest.raises(ValueError, match=r"bad\.json"):
        load_sequences(path)


async def test_steps_share_the_call_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if each step gets fresh stores, so the second call can't see the first (memory
    sequences would test nothing)."""
    delivery = [screened(purpose=PurposeCategory.DELIVERY, org_name="Swiggy")]
    model = FakeChatModel(
        structured={
            ModelRole.SIMULATED_CALLER: [
                CallerResponse(text="Swiggy delivery, where do I leave it?", ended=False),
                CallerResponse(text="ok", ended=True),
            ]
            * 2,
            ModelRole.SCREENER: delivery * 2,
            ModelRole.POST_CALL: [analysis(), analysis()],
            ModelRole.EVAL_JUDGE: [JudgeResponse(verdict="pass", reasoning="Fine.")]
            * (2 * len(JUDGE_PROMPTS)),
        },
        text=[["One second."], ["Leave it at the front desk."]] * 2,
    )
    step = ExpectedOutcome(resolution=Resolution.DELIVERY_RESOLVED)
    case = SequenceCase(
        "seq-courier",
        (
            DatasetItem("seq-courier-1", ("sequence",), COURIER, "+919990000999", step),
            DatasetItem("seq-courier-2", ("sequence",), COURIER, "+919990000999", step),
        ),
    )
    from receptionist.evals import sequences

    built: list[object] = []
    real = sequences.seeded_background

    async def counting(settings: Settings, chat: FakeChatModel) -> object:
        built.append(await real(settings, chat))
        return built[-1]

    monkeypatch.setattr(sequences, "seeded_background", counting)
    result = await run_sequence(Settings.for_tests(), model, case)
    assert len(built) == 1  # one set of stores for both calls
    assert [s.case_id for s in result.steps] == ["seq-courier-1", "seq-courier-2"]
    assert result.steps[0].call_id != result.steps[1].call_id
    assert result.all_passed
    from receptionist.core.ids import NumberE164

    memory = await built[0].stores.memory.get(NumberE164("+919990000999"))
    assert memory is not None and memory.call_count == 2


def test_demo_sequences_have_explicit_modes_and_complete_expectations() -> None:
    """Fails if a sequence silently passes unchecked steps or runs all calls in the seed mode."""
    sequences = load_sequences(SEQUENCES_PATH)
    assert len(sequences) == 5
    for sequence in sequences:
        assert len(sequence.steps) == 2
        for step in sequence.steps:
            assert step.owner_mode is not None
            assert step.expected is not None
            assert step.expected.resolution is not None
            assert step.expected.owner_rung is not None
            if step.expected.resolution is Resolution.MESSAGE_SAVED:
                assert step.expected.saved_message is True
    from receptionist.core.models import OwnerMode

    assert {(s.steps[0].owner_mode, s.steps[1].owner_mode) for s in sequences} == {
        (OwnerMode.BUSY, OwnerMode.DND),
        (OwnerMode.BUSY, OwnerMode.NORMAL),
        (OwnerMode.NORMAL, OwnerMode.NORMAL),
        (OwnerMode.DND, OwnerMode.NORMAL),
    }


@pytest.mark.parametrize("failure", ["quality", "caller"])
async def test_sequence_cannot_pass_failed_quality_or_caller(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if matching outcomes hide a failed judge or a simulated-caller failure."""
    from datetime import UTC, datetime

    from receptionist.brain.ports.storage import CheckVerdict, EvalScore
    from receptionist.core.ids import CallId
    from receptionist.evals.runner import CaseResult
    from receptionist.evals.sequences import SequenceResult

    call_id = CallId("seq-call")
    scores = (
        (
            EvalScore(
                "score",
                call_id,
                "judge_naturalness",
                CheckVerdict.FAIL,
                "repeats question",
                datetime.now(UTC),
            ),
        )
        if failure == "quality"
        else ()
    )
    step = CaseResult(
        "step",
        (),
        call_id,
        scores,
        (),
        1,
        0,
        False,
        100,
        "model timeout" if failure == "caller" else None,
    )
    result = SequenceResult("sequence", (step,))
    assert not result.all_passed
    from receptionist.evals import cli

    monkeypatch.setattr(cli, "load_sequences", lambda _: [SequenceCase("sequence", ())])

    async def fake_run(*args):
        return result

    monkeypatch.setattr(cli, "run_sequence", fake_run)
    report = await cli._run_sequences(Settings.for_tests(), SEQUENCES_PATH)
    assert "sequence: FAIL" in report
    assert (
        "judge_naturalness" if failure == "quality" else "caller failure: model timeout"
    ) in report


async def test_database_sequences_use_one_durable_runner_for_both_calls(monkeypatch) -> None:
    """Fails if database sequences use memory and leave no dashboard traces."""
    from types import SimpleNamespace

    from receptionist.database.composition import DatabaseSettings
    from receptionist.evals import sequences as module

    settings = Settings(database=DatabaseSettings.local("postgresql://localhost/eval_test"))
    case = load_sequences(SEQUENCES_PATH)[0]
    recorded = []

    class DurableRunner:
        def __init__(self, actual_settings, model, max_turns):
            assert actual_settings is settings
            assert max_turns == 7

        async def run(self, steps, tag):
            recorded.append((steps, tag))
            return SimpleNamespace(cases=())

    async def no_memory(*args):
        raise AssertionError("Database sequence must not use in-memory stores")

    monkeypatch.setattr(module, "ExperimentRunner", DurableRunner)
    monkeypatch.setattr(module, "seeded_background", no_memory)
    result = await run_sequence(settings, None, case, max_turns=7)
    assert recorded == [(case.steps, case.sequence_id)]
    assert result.sequence_id == case.sequence_id
