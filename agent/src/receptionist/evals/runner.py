"""Experiment runner: drives dataset cases through the receptionist and scores them.

Each case gets fresh in-memory stores seeded with the eval owner, one call driven by a
`SimulatedCaller`, its post-call and scoring jobs, and a comparison with the expected outcome.
One model client serves every role; the brain, the simulated caller and the judges each use
their own role (and so their own model).
"""

from __future__ import annotations

import io
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import uuid4

import asyncpg
import structlog

from receptionist.brain.contact_import import ParsedContacts, import_contacts
from receptionist.brain.ports.models import ChatModel
from receptionist.brain.ports.storage import CallBundle, ContactImportRow, EvalScore, Speaker
from receptionist.core.ids import CallId, NumberE164
from receptionist.core.triage.types import ModeSource
from receptionist.evals.dataset import CaseSpec, DatasetItem, ExtraContact
from receptionist.evals.driver import (
    QUESTION_GOALS,
    CapturingSpeech,
    drain_jobs,
    drive_call,
    expected_mismatches,
    owner_rung,
)
from receptionist.evals.judges import CallJudges, CallRecord
from receptionist.evals.seed import seed_eval_data
from receptionist.evals.simulated_caller import SimulatedCaller
from receptionist.textmode.composition import (
    Background,
    Settings,
    build_background,
    build_text_runtime,
)

_log = structlog.get_logger()

# A case promoted from a real call replays on the demo owner's data, not the eval seed's.
DEMO_OWNER_TAG = "demo-owner"


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    tags: tuple[str, ...]
    call_id: CallId
    scores: tuple[EvalScore, ...]
    mismatches: tuple[str, ...] | None  # None: the case has no expected outcome
    caller_turns: int
    questions_asked: int
    owner_rung: bool
    duration_ms: int
    caller_failure: str | None = None
    ungated_checks: frozenset[str] = frozenset()  # reported, but not deciding the case
    transcript: tuple[str, ...] = ()  # "Caller: …" / "Receptionist: …", for failing cases

    @property
    def expected_match(self) -> bool | None:
        return None if self.mismatches is None else not self.mismatches


@dataclass(frozen=True)
class ExperimentRun:
    run_id: str
    tag: str
    config_version: str
    started_at: datetime
    cases: tuple[CaseResult, ...]


async def seeded_background(
    settings: Settings, model: ChatModel | None, demo_owner: bool = False
) -> Background:
    """Fresh in-memory stores (never the database), ready for a call: the eval owner, contacts
    and blocks, or with `demo_owner` the demo owner and contacts a promoted call ran with."""
    background = await build_background(
        replace(settings, database=None, seed_in_memory=demo_owner), model
    )
    if not demo_owner:
        stores = background.stores
        await seed_eval_data(stores.owner, stores.writer, stores.tokens, stores.jobs, stores.blocks)
    return background


async def seed_extra_contacts(background: Background, contacts: Sequence[ExtraContact]) -> None:
    """A case's own saved contacts, on top of the eval seed (in-memory stores only)."""
    if not contacts:
        return
    rows = tuple(
        ContactImportRow(c.name, (NumberE164(c.number_e164),), c.relationship, c.tags, False, None)
        for c in contacts
    )
    stores = background.stores
    await import_contacts(ParsedContacts(rows, ()), stores.writer, stores.tokens, stores.jobs)


async def score_criteria(
    background: Background, bundle: CallBundle, spec: CaseSpec
) -> tuple[EvalScore, ...]:
    """Grade the case's own criteria on the finished call and save them beside its other
    scores, so the report and the dashboard show them as checks."""
    judges = CallJudges(background.chat, background.timeouts)
    record = CallRecord(bundle.call.resolution, bundle.call.ended_by, bundle.saved_message)
    results = await judges.judge_criteria(
        bundle.turns, record, spec.policy_facts, spec.pass_criteria, spec.fail_criteria
    )
    now = datetime.now(UTC)
    scores = tuple(
        EvalScore(uuid.uuid4().hex, bundle.call.call_id, r.name, r.verdict, r.detail, now)
        for r in results
    )
    await background.stores.eval_scores.save_scores(scores)
    return scores


_HEARD_FIELDS = (
    "requested_person",
    "requested_person_known",
    "declined_message",
    "wants_callback",
    "caller_said_goodbye",
)


def annotated_transcript(bundle: CallBundle) -> tuple[str, ...]:
    """The call's lines, each caller turn followed by what screening heard (the
    conversation fields that were set) and what the policy decided on it, so a failing
    case's first wrong step can be found without re-running it."""
    heard: dict[int, str] = {}
    for event in bundle.events:
        if event.kind != "ScreeningCompleted":
            continue
        claim = event.payload.get("claim")
        intent = claim.get("intent") if isinstance(claim, dict) else None
        turn = event.payload.get("turn_index")
        if isinstance(intent, dict) and isinstance(turn, int):
            heard[turn] = ", ".join(
                f"{name}={intent[name]!r}" for name in _HEARD_FIELDS if intent.get(name)
            )
    decided: dict[int, list[str]] = {}
    for d in bundle.decisions:
        decided.setdefault(d.turn_index, []).append(
            d.goal + (f" ({', '.join(d.actions)})" if d.actions else "")
        )
    lines: list[str] = []
    for t in bundle.turns:
        speaker = "Caller" if t.speaker is Speaker.CALLER else "Receptionist"
        lines.append(f"{speaker}: {t.text}")
        if t.speaker is Speaker.CALLER:
            notes = [f"heard: {heard[t.turn_index] or '-'}"] if t.turn_index in heard else []
            notes += (
                [f"decided: {'; '.join(decided[t.turn_index])}"] if t.turn_index in decided else []
            )
            if notes:
                lines.append(f"  [{' | '.join(notes)}]")
    return tuple(lines)


async def run_case(
    settings: Settings, background: Background, item: DatasetItem, max_turns: int
) -> CaseResult:
    """One call on `background`'s stores (which a sequence shares between its steps)."""
    started_ms = _now_ms()
    if item.owner_mode is not None:
        applied = await background.stores.owner.set_mode(
            item.owner_mode, ModeSource.OWNER, None, None
        )
        if not applied:
            raise RuntimeError(f"case {item.case_id}: could not set owner_mode {item.owner_mode}")
    if item.spec is not None:
        await seed_extra_contacts(background, item.spec.extra_contacts)
    speech = CapturingSpeech()
    runtime = await build_text_runtime(
        settings, output=io.StringIO(), background=background, speech=speech
    )
    caller = SimulatedCaller(background.chat, item.persona, background.timeouts, max_turns)
    try:
        driven = await drive_call(runtime, speech, caller, item.caller_number, max_turns)
    finally:
        await runtime.directory.close()
    await drain_jobs(background)
    stores = background.stores
    bundle = await stores.calls.load_for_post_call(driven.result.call_id)
    scores = await stores.eval_scores.for_call(driven.result.call_id)
    if item.spec is not None:
        scores = (*scores, *await score_criteria(background, bundle, item.spec))
    return CaseResult(
        case_id=item.case_id,
        tags=item.tags,
        call_id=driven.result.call_id,
        scores=scores,
        mismatches=None if item.expected is None else expected_mismatches(item.expected, bundle),
        caller_turns=driven.caller_turns,
        questions_asked=sum(1 for d in bundle.decisions if d.goal in QUESTION_GOALS),
        owner_rung=owner_rung(bundle),
        duration_ms=_now_ms() - started_ms,
        caller_failure=driven.caller_failure,
        ungated_checks=frozenset(item.spec.ungated_checks) if item.spec else frozenset(),
        transcript=annotated_transcript(bundle),
    )


class ExperimentRunner:
    """With `settings.database` set, every case runs on that database (seeded once with the
    eval owner), so the calls and their scores show on the trace dashboard; cases there share
    call history. Otherwise each case gets fresh in-memory stores."""

    def __init__(
        self,
        settings: Settings,
        model: ChatModel | None = None,
        max_turns: int = 20,
        pool: asyncpg.Pool | None = None,  # an open pool for `settings.database` (tests)
    ) -> None:
        self._settings = settings
        self._model = model  # None: built from settings (live keys)
        self._max_turns = max_turns
        self._pool = pool

    async def run(self, dataset: Sequence[DatasetItem], tag: str) -> ExperimentRun:
        run_id, started_at = uuid4().hex[:12], datetime.now(UTC)
        durable = await self._durable_background(dataset)
        cases: list[CaseResult] = []
        for item in dataset:
            background = durable or await seeded_background(
                self._settings, self._model, demo_owner=DEMO_OWNER_TAG in item.tags
            )
            case = await run_case(self._settings, background, item, self._max_turns)
            await background.flush()
            cases.append(case)
            _log.info(
                "eval_case_complete",
                case_id=case.case_id,
                call_id=case.call_id,
                mismatches=case.mismatches,
                caller_turns=case.caller_turns,
            )
        return ExperimentRun(
            run_id, tag, self._settings.policy.config_version, started_at, tuple(cases)
        )

    async def _durable_background(self, dataset: Sequence[DatasetItem]) -> Background | None:
        if self._settings.database is None:
            return None
        demo_cases = [item.case_id for item in dataset if DEMO_OWNER_TAG in item.tags]
        if demo_cases:
            raise ValueError(
                f"cases {demo_cases} replay on the demo owner's data; run them without a database"
            )
        with_contacts = [
            item.case_id for item in dataset if item.spec is not None and item.spec.extra_contacts
        ]
        if with_contacts:
            raise ValueError(
                f"cases {with_contacts} add their own contacts, which would leak into every "
                "case sharing the database; run them without a database"
            )
        background = await build_background(self._settings, self._model, self._pool)
        stores = background.stores
        await seed_eval_data(stores.owner, stores.writer, stores.tokens, stores.jobs, stores.blocks)
        return background


def _now_ms() -> int:
    return int(time.monotonic() * 1000)
