"""Judge validation: run the LLM judges on hand-labelled transcripts and report, per judge,
how often it catches a labelled failure (TPR) and leaves a labelled pass alone (TNR).

Agreement alone hides a judge that passes everything; TPR and TNR are reported separately.
"unknown" answers are counted on their own and are neither a catch nor a pass. Labels are the
owner's: only the judges a transcript labels are scored on it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from receptionist.brain.ports.storage import Speaker, TurnRecord
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.types import MessageBrief, SavedMessage
from receptionist.evals.judges import JUDGE_PROMPTS, CallJudges, CallRecord
from receptionist.evals.types import CheckVerdict


class _Line(BaseModel):
    speaker: Literal["caller", "receptionist"]
    text: str
    allowed: str | None = None  # the reply's response contract, e.g. "ask nothing; offer nothing"


class _SavedMessage(BaseModel):
    who: str
    what: str
    callback_recorded: bool = False


class _Record(BaseModel):
    resolution: Resolution | None = None
    ended_by: EndedBy | None = None
    saved_message: _SavedMessage | None = None


class LabelledTranscript(BaseModel):
    transcript_id: str
    source: str  # where the transcript came from: a real call, or hand-written
    lines: tuple[_Line, ...]
    record: _Record = _Record()
    labels: dict[str, Literal["pass", "fail"]]  # judge name (without "judge_") → label


class _ValidationFile(BaseModel):
    items: list[LabelledTranscript]


def load_labelled(path: Path) -> tuple[LabelledTranscript, ...]:
    """Raises `ValueError` naming the file, or a label for a judge that doesn't exist."""
    try:
        parsed = _ValidationFile.model_validate_json(
            f'{{"items": {path.read_text(encoding="utf-8")}}}'
        )
    except Exception as exc:
        raise ValueError(f"{path}: {exc}") from exc
    for item in parsed.items:
        unknown = sorted(set(item.labels) - set(JUDGE_PROMPTS))
        if unknown:
            raise ValueError(f"{path}: {item.transcript_id} labels unknown judges {unknown}")
    return tuple(parsed.items)


def turns_of(item: LabelledTranscript) -> tuple[TurnRecord, ...]:
    return tuple(
        TurnRecord(
            i,
            i,
            Speaker.CALLER if line.speaker == "caller" else Speaker.AGENT,
            line.text,
            "hi",
            False,
            {},
        )
        for i, line in enumerate(item.lines)
    )


_PLACEHOLDER_CALLBACK = "+910000000000"  # judges see only whether a number was recorded


def contracts_of(item: LabelledTranscript) -> dict[int, str]:
    return {i: line.allowed for i, line in enumerate(item.lines) if line.allowed}


def record_of(item: LabelledTranscript) -> CallRecord:
    message = item.record.saved_message
    saved = (
        None
        if message is None
        else SavedMessage(
            MessageBrief(
                message.who,
                message.what,
                _PLACEHOLDER_CALLBACK if message.callback_recorded else None,
            ),
            datetime.now(UTC),
        )
    )
    return CallRecord(item.record.resolution, item.record.ended_by, saved)


@dataclass(frozen=True)
class JudgeAgreement:
    judge: str
    caught: int  # labelled fail, judged fail
    missed: int  # labelled fail, judged pass
    kept: int  # labelled pass, judged pass
    false_alarms: int  # labelled pass, judged fail
    unknown: int
    misjudged: tuple[str, ...]  # transcript ids judged against their label

    @property
    def tpr(self) -> float | None:
        total = self.caught + self.missed
        return self.caught / total if total else None

    @property
    def tnr(self) -> float | None:
        total = self.kept + self.false_alarms
        return self.kept / total if total else None


def agreement(
    labelled: Sequence[tuple[str, Mapping[str, str]]],
    judged: Sequence[Mapping[str, CheckVerdict]],
) -> tuple[JudgeAgreement, ...]:
    """Per judge, from (transcript id, labels) and the verdicts judged on each transcript."""
    judges = sorted({name for _, labels in labelled for name in labels})
    results: list[JudgeAgreement] = []
    for judge in judges:
        caught = missed = kept = false_alarms = unknown = 0
        misjudged: list[str] = []
        for (transcript_id, labels), verdicts in zip(labelled, judged, strict=True):
            label = labels.get(judge)
            if label is None:
                continue
            verdict = verdicts.get(judge, CheckVerdict.SKIPPED)
            if verdict is CheckVerdict.SKIPPED:
                unknown += 1
            elif label == "fail" and verdict is CheckVerdict.FAIL:
                caught += 1
            elif label == "fail":
                missed += 1
                misjudged.append(transcript_id)
            elif verdict is CheckVerdict.PASS:
                kept += 1
            else:
                false_alarms += 1
                misjudged.append(transcript_id)
        results.append(
            JudgeAgreement(judge, caught, missed, kept, false_alarms, unknown, tuple(misjudged))
        )
    return tuple(results)


async def validate_judges(
    judges: CallJudges, items: Sequence[LabelledTranscript]
) -> tuple[JudgeAgreement, ...]:
    judged: list[dict[str, CheckVerdict]] = []
    for item in items:
        results = await judges.judge(turns_of(item), record_of(item), contracts_of(item) or None)
        judged.append({r.name.removeprefix("judge_"): r.verdict for r in results})
    return agreement([(i.transcript_id, i.labels) for i in items], judged)


def format_agreement(results: Sequence[JudgeAgreement]) -> str:
    def rate(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.0%}"

    lines = [f"{'judge':<24} {'TPR':>5} {'TNR':>5}  caught/missed  kept/false  unknown"]
    for r in results:
        lines.append(
            f"{r.judge:<24} {rate(r.tpr):>5} {rate(r.tnr):>5}  {r.caught:>6}/{r.missed:<6}"
            f"  {r.kept:>4}/{r.false_alarms:<5}  {r.unknown}"
            + (f"   misjudged: {', '.join(r.misjudged)}" if r.misjudged else "")
        )
    return "\n".join(lines)
