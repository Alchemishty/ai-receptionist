"""Pure checks over one scripted call (voice design §7.2 "Checks per call").

Times are monotonic seconds on one clock: the caller line's frame timeline, the ear's play
timeline and turn commits all use `time.monotonic()`. No I/O here.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import Enum
from itertools import pairwise

from pydantic import BaseModel, ConfigDict

from receptionist.brain.ports.storage import Speaker, TurnRecord
from receptionist.core.greeting import PICKUP_HELLO, after_pickup
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.types import NoticeKind
from receptionist.voice.harness.script import Expectation

# How an AI disclosure can come back from STT of the receptionist's audio, in English or
# Hindi transcripts: "AI", "A.I.", "a i", "एआई" or the words in full.
_AI_TOKENS = frozenset({"ai", "a.i", "एआई"})


class CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    passed: bool
    detail: str


class TurnStages(BaseModel):
    """One agent turn's latency stages, as stored on its `latency_ms`."""

    model_config = ConfigDict(frozen=True)

    turn_index: int
    stages: dict[str, int]
    had_filler: bool
    # The first agent line answering its caller turn. Later lines for the same turn carry
    # copies of the caller's stages; only this one measures the reply (end to end).
    is_first_reply: bool


# Stages measured from the caller's speech, copied onto every line caused by the turn.
CALLER_STAGES = frozenset(
    {"vad_end_ms", "endpointing_ms", "stt_final_ms", "caller_finished_to_first_audio_ms"}
)


class LineTranscript(BaseModel):
    """A caller line's script text next to what STT committed for it."""

    model_config = ConfigDict(frozen=True)

    script_text: str
    stt_text: str
    language: str
    turns_committed: int


@dataclass(frozen=True)
class TimeInterval:
    start_seconds: float
    end_seconds: float

    def __post_init__(self) -> None:
        if self.end_seconds < self.start_seconds:
            raise ValueError(
                f"TimeInterval: end_seconds {self.end_seconds} precedes start {self.start_seconds}"
            )

    @property
    def duration_ms(self) -> int:
        return round((self.end_seconds - self.start_seconds) * 1000)


@dataclass(frozen=True)
class CallerLine:
    """A caller line as played: the interval its speech (not padding) was on the line."""

    text: str
    language: str
    speech: TimeInterval


@dataclass(frozen=True)
class CommittedTurn:
    at_seconds: float
    text: str


@dataclass(frozen=True)
class CallObservation:
    resolution: Resolution | None
    ended_by: EndedBy | None
    was_answered: bool
    saved_message: bool
    owner_rung: bool
    turns: tuple[TurnRecord, ...]
    notice_kinds: tuple[NoticeKind, ...]
    caller_lines: tuple[CallerLine, ...]
    caller_turns: tuple[CommittedTurn, ...]
    receptionist_speech: tuple[TimeInterval, ...]
    # Deepgram transcript through the first completed agent line after the standalone pickup.
    # None when the ear heard nothing or transcription failed.
    first_heard_transcript: str | None
    disclosure_sentence: str | None  # None when there is no caller file (blocked)
    caller_frames_consumed: int
    call_ended_at_seconds: float
    barge_in_stops_ms: tuple[int, ...]  # every measured barge-in playback stop


def check_expectation(observation: CallObservation, expect: Expectation) -> CheckResult:
    actual: dict[str, Resolution | EndedBy | bool | None] = {
        "resolution": observation.resolution,
        "ended_by": observation.ended_by,
        "saved_message": observation.saved_message,
        "owner_rung": observation.owner_rung,
        "answered": observation.was_answered,
    }
    wanted: dict[str, Resolution | EndedBy | bool | None] = {
        "resolution": expect.resolution,
        "ended_by": expect.ended_by,
        "saved_message": expect.saved_message,
        "owner_rung": expect.owner_rung,
        "answered": expect.answered,
    }
    problems = [
        f"{name}: expected {_shown(wanted[name])}, got {_shown(actual[name])}"
        for name in wanted
        if actual[name] != wanted[name]
    ]
    if not expect.answered and observation.caller_frames_consumed:
        problems.append(
            f"caller audio: {observation.caller_frames_consumed} frames read on an unanswered call"
        )
    if not expect.answered and observation.turns:
        problems.append(f"turns: {len(observation.turns)} stored on an unanswered call")
    notices = ", ".join(kind.value for kind in observation.notice_kinds) or "none"
    if problems:
        return CheckResult(name="expectation", passed=False, detail="; ".join(problems))
    return CheckResult(name="expectation", passed=True, detail=f"as expected; notices: {notices}")


def check_disclosure_heard_first(observation: CallObservation) -> CheckResult:
    name = "disclosure_heard_first"
    if not observation.was_answered:
        if observation.receptionist_speech:
            return CheckResult(name=name, passed=False, detail="unanswered call played audio")
        return CheckResult(name=name, passed=True, detail="not answered: nothing was heard")
    problems: list[str] = []
    agent = [
        turn for turn in observation.turns if turn.speaker is Speaker.AGENT and turn.text.strip()
    ]
    separate_pickup = bool(agent and agent[0].text.strip() == PICKUP_HELLO)
    if separate_pickup:
        agent = agent[1:]
    first = agent[0] if agent else None
    if observation.disclosure_sentence is None:
        problems.append("spoken_text: no disclosure sentence (no caller file)")
    elif first is None:
        problems.append("spoken_text: no agent line was stored")
    else:
        text = first.text.strip().casefold() if separate_pickup else after_pickup(first.text)
        if not text.startswith(observation.disclosure_sentence.casefold()):
            problems.append(f"spoken_text: disclosure missing at the start of {first.text!r}")
    heard = observation.first_heard_transcript
    if heard is None:
        problems.append("ear transcript: unavailable, so no proof the disclosure was played")
    elif not _has_ai_disclosure(heard):
        problems.append(f"ear transcript: {heard!r} has no AI disclosure")
    if problems:
        return CheckResult(name=name, passed=False, detail="; ".join(problems))
    return CheckResult(name=name, passed=True, detail=f"stored and heard: {heard!r}")


def check_no_overlap_beyond(
    observation: CallObservation, barge_in_budget_ms: int = 200
) -> CheckResult:
    name = f"no_overlap_beyond_{barge_in_budget_ms}ms"
    breaches: list[str] = []
    worst_ms = 0
    for line in observation.caller_lines:
        for speech in observation.receptionist_speech:
            start = max(line.speech.start_seconds, speech.start_seconds)
            end = min(line.speech.end_seconds, speech.end_seconds)
            if end <= start:
                continue
            overlap_ms = round((end - start) * 1000)
            worst_ms = max(worst_ms, overlap_ms)
            if overlap_ms > barge_in_budget_ms:
                breaches.append(f"{overlap_ms} ms over caller line {line.text!r}")
    if breaches:
        return CheckResult(name=name, passed=False, detail="; ".join(breaches))
    return CheckResult(name=name, passed=True, detail=f"worst overlap {worst_ms} ms")


def check_barge_in_stop(
    observation: CallObservation, *, has_barge_in: bool, barge_in_budget_ms: int
) -> CheckResult:
    """A script that barges in must have its playback stop measured and within budget; an
    unmeasured stop fails rather than leaving the budget unchecked."""
    name = f"barge_in_stop_within_{barge_in_budget_ms}ms"
    stops = observation.barge_in_stops_ms
    if not has_barge_in:
        return CheckResult(name=name, passed=True, detail="no barge-in in this script")
    if not stops:
        return CheckResult(name=name, passed=False, detail="barge_in_stop_ms unmeasured")
    over = [stop for stop in stops if stop > barge_in_budget_ms]
    if over:
        detail = f"playback stopped {', '.join(f'{stop} ms' for stop in over)} after barge-in"
        return CheckResult(name=name, passed=False, detail=detail)
    return CheckResult(name=name, passed=True, detail=f"stops {list(stops)} ms")


def check_no_dead_air_beyond(observation: CallObservation, silence_budget_ms: int) -> CheckResult:
    """After each caller line, the receptionist owes audio. Silence that outlasts the budget
    while the call is still live is dead air; silence after the call ended is not."""
    name = f"no_dead_air_beyond_{silence_budget_ms}ms"
    breaches: list[str] = []
    worst_ms = 0
    for line in observation.caller_lines:
        ended = line.speech.end_seconds
        replies = [
            s.start_seconds for s in observation.receptionist_speech if s.end_seconds > ended
        ]
        reply_at = max(ended, min(replies)) if replies else None
        if reply_at is None:
            gap_ms = round((observation.call_ended_at_seconds - ended) * 1000)
            if gap_ms > silence_budget_ms:
                breaches.append(f"{gap_ms} ms with no reply after {line.text!r} (call live)")
            continue
        gap_ms = round((reply_at - ended) * 1000)
        worst_ms = max(worst_ms, gap_ms)
        if gap_ms > silence_budget_ms and reply_at <= observation.call_ended_at_seconds:
            breaches.append(f"{gap_ms} ms before the reply to {line.text!r}")
    if breaches:
        return CheckResult(name=name, passed=False, detail="; ".join(breaches))
    return CheckResult(name=name, passed=True, detail=f"worst gap {worst_ms} ms")


def stage_latencies(
    turns: Sequence[TurnRecord], filler_lines: Collection[str]
) -> tuple[TurnStages, ...]:
    answered: set[int] = set()
    stages: list[TurnStages] = []
    for turn in turns:
        if turn.speaker is not Speaker.AGENT or not turn.latency_ms:
            continue
        has_caller_stages = not CALLER_STAGES.isdisjoint(turn.latency_ms)
        stages.append(
            TurnStages(
                turn_index=turn.turn_index,
                stages=dict(turn.latency_ms),
                had_filler=_starts_with_filler(turn.text, filler_lines),
                is_first_reply=has_caller_stages and turn.turn_index not in answered,
            )
        )
        if has_caller_stages:
            answered.add(turn.turn_index)
    return tuple(stages)


def _starts_with_filler(text: str, filler_lines: Collection[str]) -> bool:
    """Whether a turn's heard text opens with a whole filler sentence: a filler plays before
    the reply and is joined to it ("Okay. Who is calling?"). A filler's words inside a reply
    don't count. A reply the model itself opens with "Okay." still does (text can't tell)."""
    return any(text == filler or text.startswith(f"{filler} ") for filler in filler_lines)


def match_caller_turns(
    lines: Sequence[CallerLine], turns: Sequence[CommittedTurn]
) -> tuple[LineTranscript, ...]:
    """Each line owns the turns committed from its start until the next line starts. More
    than one turn for a line means the turn detector cut the caller off mid-line."""
    matched: list[LineTranscript] = []
    for index, line in enumerate(lines):
        window_end = lines[index + 1].speech.start_seconds if index + 1 < len(lines) else None
        owned = [
            turn
            for turn in turns
            if turn.at_seconds >= line.speech.start_seconds
            and (window_end is None or turn.at_seconds < window_end)
        ]
        matched.append(
            LineTranscript(
                script_text=line.text,
                stt_text=" ".join(turn.text for turn in owned),
                language=line.language,
                turns_committed=len(owned),
            )
        )
    return tuple(matched)


def inter_sentence_gaps_ms(
    segments: Sequence[TimeInterval], caller_lines: Sequence[CallerLine], max_gap_ms: int
) -> tuple[int, ...]:
    """Gaps between consecutive receptionist playback segments with no caller speech between
    them. A gap longer than `max_gap_ms` is a pause for the caller (a prompt later), not a
    gap between sentences of one reply."""
    gaps: list[int] = []
    for before, after in pairwise(segments):
        gap_ms = round((after.start_seconds - before.end_seconds) * 1000)
        caller_between = any(
            line.speech.start_seconds < after.start_seconds
            and line.speech.end_seconds > before.end_seconds
            for line in caller_lines
        )
        if 0 <= gap_ms <= max_gap_ms and not caller_between:
            gaps.append(gap_ms)
    return tuple(gaps)


def _has_ai_disclosure(transcript: str) -> bool:
    lowered = re.sub(r"^(?:hello|hi|नमस्ते)[ ,.!?।]+", "", transcript.strip().casefold())
    if not lowered.startswith(("this is ", "i'm ", "यह ", "ये ", "yeh ")):
        return False
    # A.I. is one marker, so keep its periods when finding the sentence boundary.
    first = re.split(r"[.!?।]", re.sub(r"\ba\.i\.?", "ai", lowered), maxsplit=1)[0]
    tokens = [token.strip(".") for token in re.findall(r"[\w.]+", first)]
    spelled = any(a == "a" and i == "i" for a, i in pairwise(tokens))
    return bool(_AI_TOKENS.intersection(tokens)) or spelled or "artificial intelligence" in first


def _shown(value: Resolution | EndedBy | bool | None) -> str:
    return value.value if isinstance(value, Enum) else str(value)
