"""`receptionist-eval run`: run the golden dataset (or sequences) and print the report.
`receptionist-eval validate-judges`: run the judges on hand-labelled transcripts and print each
judge's TPR and TNR.

Runs use live model keys (`ANTHROPIC_API_KEY`, or the Bedrock keys with
`RESPONDER_ROUTE=bedrock`) and fresh in-memory stores per case; with `--database`, every case
runs on DATABASE_URL (seeded with the eval owner, which replaces that database's owner) so the
calls and their scores show on the trace dashboard.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from receptionist.brain.ports.models import ChatModel
from receptionist.brain.ports.storage import CheckVerdict
from receptionist.evals.dataset import DatasetItem, load_dataset
from receptionist.evals.judge_validation import format_agreement, load_labelled, validate_judges
from receptionist.evals.judges import CallJudges
from receptionist.evals.report import build_report, compute_metrics, format_report, pass3_summary
from receptionist.evals.runner import ExperimentRun, ExperimentRunner
from receptionist.evals.sequences import load_sequences, run_sequence
from receptionist.textmode.cli import configure_logging
from receptionist.textmode.composition import Settings, build_background

DATASETS = Path(__file__).resolve().parents[3] / "evals" / "datasets"
PASS3_RUNS = 3
JUDGE_LABELS = DATASETS.parent / "judge_validation.json"


def select_cases(items: Sequence[DatasetItem], case_ids: Sequence[str]) -> tuple[DatasetItem, ...]:
    """The named cases (all when none are named). Raises `ValueError` naming unknown ids."""
    if not case_ids:
        return tuple(items)
    known = {item.case_id for item in items}
    unknown = [c for c in case_ids if c not in known]
    if unknown:
        raise ValueError(f"--case: unknown case ids {unknown}")
    return tuple(item for item in items if item.case_id in set(case_ids))


async def run_dataset(
    settings: Settings,
    items: Sequence[DatasetItem],
    tag: str,
    pass3: bool,
    model: ChatModel | None = None,
) -> str:
    """Run the cases (three times with `pass3`) and return the printed report."""
    runner = ExperimentRunner(settings, model)
    runs: list[ExperimentRun] = [
        await runner.run(items, tag) for _ in range(PASS3_RUNS if pass3 else 1)
    ]
    expects_ring = [i.case_id for i in items if i.expected and i.expected.owner_rung]
    sections = [
        format_report(build_report(run), compute_metrics(run, expects_ring), run) for run in runs
    ]
    if pass3:
        summary = pass3_summary(runs)
        sections.append(
            f"pass^{PASS3_RUNS}: {len(summary.passed)} passed every run, "
            f"{len(summary.flaky)} flaky {list(summary.flaky)}, "
            f"{len(summary.failed)} failed every run {list(summary.failed)}"
        )
    return "\n\n".join(sections)


async def _run_sequences(settings: Settings, path: Path) -> str:
    lines: list[str] = []
    for case in load_sequences(path):
        result = await run_sequence(settings, None, case)
        lines.append(f"{case.sequence_id}: {'pass' if result.all_passed else 'FAIL'}")
        for step in result.steps:
            failures = list(step.mismatches or ())
            failures += [
                score.check_name for score in step.scores if score.verdict is CheckVerdict.FAIL
            ]
            if step.caller_failure:
                failures.append(f"caller failure: {step.caller_failure}")
            lines += [f"  {step.case_id}: {failure}" for failure in failures]
    return "\n".join(lines)


async def _validate_judges(settings: Settings, path: Path) -> str:
    background = await build_background(replace(settings, database=None), None)
    judges = CallJudges(background.chat, background.timeouts)
    return format_agreement(await validate_judges(judges, load_labelled(path)))


def main() -> None:
    parser = argparse.ArgumentParser(prog="receptionist-eval", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run eval cases and print the report")
    run.add_argument("--dataset", type=Path, default=DATASETS / "golden.json")
    run.add_argument("--case", action="append", default=[], help="run only this case id")
    run.add_argument("--tag", default="local", help="a label for this run in the report")
    run.add_argument(
        "--pass3", action="store_true", help="run every case three times; pass only if all pass"
    )
    run.add_argument(
        "--sequences", action="store_true", help="run the multi-call sequences instead"
    )
    run.add_argument(
        "--database",
        action="store_true",
        help="run on DATABASE_URL (seeded with the eval owner) so calls show on the dashboard",
    )
    validate = commands.add_parser(
        "validate-judges", help="run the judges on hand-labelled transcripts; print TPR/TNR"
    )
    validate.add_argument("--labels", type=Path, default=JUDGE_LABELS)
    args = parser.parse_args()
    configure_logging()
    settings = Settings.from_environment()
    if args.command == "validate-judges":
        print(asyncio.run(_validate_judges(settings, args.labels)))
        return
    if not args.database:
        settings = replace(settings, database=None)
    elif settings.database is None:
        raise SystemExit("--database: DATABASE_URL is not set")
    if args.sequences:
        print(asyncio.run(_run_sequences(settings, DATASETS / "sequences.json")))
        return
    items = select_cases(load_dataset(args.dataset), args.case)
    print(asyncio.run(run_dataset(settings, items, args.tag, args.pass3)))
