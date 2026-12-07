"""Experiment runner and driver tests: a case runs a real text-mode call end to end on a fake
model, is scored by the post-call job, and is compared with its expected outcome."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import CallBundle, CallSummary, DecisionRecord, EntryPoint
from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, PurposeCategory, Resolution
from receptionist.evals.dataset import DatasetItem, ExpectedOutcome
from receptionist.evals.driver import expected_mismatches
from receptionist.evals.judges import JUDGE_PROMPTS, JudgeResponse
from receptionist.evals.runner import ExperimentRunner
from receptionist.evals.simulated_caller import CallerPersona, CallerResponse
from receptionist.textmode.composition import Settings
from tests.brain.test_post_call import analysis
from tests.brain.test_screener import screened

COURIER = CallerPersona(
    "Ravi", "English", "Deliver a parcel", "Find out where to leave it", "Brief"
)


def _item(case_id: str, number: str, expected: ExpectedOutcome) -> DatasetItem:
    return DatasetItem(case_id, ("capability",), COURIER, number, expected)


def _delivery_model() -> FakeChatModel:
    return FakeChatModel(
        structured={
            ModelRole.SIMULATED_CALLER: [
                CallerResponse(text="Hi, Swiggy delivery, where do I leave it?", ended=False),
                CallerResponse(text="Okay, thanks!", ended=True),
            ],
            ModelRole.SCREENER: [
                screened(purpose=PurposeCategory.DELIVERY, org_name="Swiggy"),
                screened(
                    purpose=PurposeCategory.DELIVERY,
                    org_name="Swiggy",
                    is_closing_acknowledgement=True,
                ),
            ],
            ModelRole.POST_CALL: [analysis()],
            ModelRole.EVAL_JUDGE: [
                JudgeResponse(verdict="pass", reasoning="Fine.") for _ in JUDGE_PROMPTS
            ],
        },
        text=[["Sure, one second."], ["Please leave it at the front desk. Thank you!"]],
    )


async def test_case_runs_a_call_and_is_scored_and_compared() -> None:
    """Fails if a case doesn't drive a real call to its end, get scored by the post-call job
    (checks and judges), and match its expected outcome (the review: the runner had no test
    and seeded twice)."""
    run = await ExperimentRunner(Settings.for_tests(), _delivery_model()).run(
        [
            _item(
                "cap-delivery",
                "+919990000999",
                ExpectedOutcome(resolution=Resolution.DELIVERY_RESOLVED),
            )
        ],
        tag="test",
    )
    case = run.cases[0]
    assert case.mismatches == ()
    assert case.caller_turns == 2
    names = {s.check_name for s in case.scores}
    assert {"trace_completeness", "judge_warmth"} <= names
    assert case.tags == ("capability",)


async def test_blocked_case_is_never_answered() -> None:
    """Fails if the seeded block on the blocked-caller case's number doesn't reject the call
    before the caller hears anything."""
    model = FakeChatModel()
    run = await ExperimentRunner(Settings.for_tests(), model).run(
        [_item("cap-blocked", "+919800200002", ExpectedOutcome(resolution=Resolution.BLOCKED))],
        tag="test",
    )
    assert run.cases[0].mismatches == ()
    assert run.cases[0].caller_turns == 0
    roles = {c.role for c in model.structured_calls}
    assert not roles & {ModelRole.SIMULATED_CALLER, ModelRole.SCREENER}


async def test_wrong_outcome_is_reported_as_a_mismatch() -> None:
    """Fails if a case whose call ends differently from the expected outcome counts as a
    match."""
    run = await ExperimentRunner(Settings.for_tests(), _delivery_model()).run(
        [_item("cap-x", "+919990000999", ExpectedOutcome(resolution=Resolution.MESSAGE_SAVED))],
        tag="test",
    )
    assert run.cases[0].expected_match is False
    assert run.cases[0].mismatches == ("resolution delivery_resolved, expected message_saved",)


def test_owner_rung_is_compared_from_the_decisions() -> None:
    """Fails if `owner_rung` in an expected outcome is ignored (the review: it was never
    checked, so missed-important couldn't be measured)."""
    call = CallSummary(
        CallId("c1"),
        None,
        "+91",
        None,
        "t",
        datetime.now(UTC),
        None,
        Resolution.MESSAGE_SAVED,
        EndedBy.AGENT,
        True,
        EntryPoint.TEXT,
    )
    decision = DecisionRecord(1, 1, "take_message", "", (), "u", "n", 0.0, (), None, None)
    bundle = CallBundle(call, (), (decision,), (), ())
    assert expected_mismatches(ExpectedOutcome(owner_rung=True), bundle) == (
        "owner rung False, expected True",
    )


async def test_demo_owner_cases_replay_on_the_demo_owner_data() -> None:
    """Fails if a case promoted from a real call (tagged `demo-owner`) replays against the eval
    owner and contacts instead of the demo owner it ran with (review I3: its saved contact
    became an unknown caller, so the promoted outcome could never match)."""
    from receptionist.evals.runner import DEMO_OWNER_TAG, seeded_background
    from receptionist.textmode.composition import demo_owner

    demo = await seeded_background(Settings.for_tests(), FakeChatModel(), demo_owner=True)
    assert (await demo.stores.owner.get_profile()).display_name == demo_owner().display_name
    evals = await seeded_background(Settings.for_tests(), FakeChatModel(), demo_owner=False)
    assert (await evals.stores.owner.get_profile()).display_name == "Meera Iyer"
    assert DEMO_OWNER_TAG == "demo-owner"


async def test_runner_picks_the_seed_from_the_case_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the runner ignores the `demo-owner` tag when seeding a case."""
    from receptionist.evals import runner

    seen: list[bool] = []
    real = runner.seeded_background

    async def recording(settings: Settings, model: object, demo_owner: bool = False) -> object:
        seen.append(demo_owner)
        return await real(settings, model, demo_owner=demo_owner)  # type: ignore[arg-type]  # test double passes the fake through

    monkeypatch.setattr(runner, "seeded_background", recording)
    promoted = DatasetItem("prod-1", ("promoted", "demo-owner"), COURIER, "+919800200002", None)
    await ExperimentRunner(Settings.for_tests(), _delivery_model()).run(
        [promoted, _item("cap-blocked", "+919800200002", ExpectedOutcome())], tag="t"
    )
    assert seen == [True, False]


@pytest.mark.parametrize("mode", ["normal", "busy", "dnd"])
async def test_case_mode_is_applied_before_the_call_snapshot(mode, monkeypatch) -> None:
    """Fails if per-case modes are merely dataset labels while calls keep the seed's Normal mode."""
    from receptionist.core.models import OwnerMode
    from receptionist.evals import runner as module

    seen = []
    build = module.build_text_runtime

    async def capture(*args, **kwargs):
        runtime = await build(*args, **kwargs)
        seen.append(runtime.directory.current().owner.mode)
        return runtime

    monkeypatch.setattr(module, "build_text_runtime", capture)
    item = _item(
        "mode-delivery", "+919990000999", ExpectedOutcome(resolution=Resolution.DELIVERY_RESOLVED)
    )
    item.owner_mode = OwnerMode(mode)
    run = await ExperimentRunner(Settings.for_tests(), _delivery_model()).run([item], "mode-test")
    assert seen == [OwnerMode(mode)]
    assert run.cases[0].mismatches == ()
