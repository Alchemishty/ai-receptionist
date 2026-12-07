"""Per-turn monotonic milestones, separate from overlapping latency diagnostics.

Server playback is an output callback, never a claim about a remote listener's ears.
The scripted harness adds actual PCM speech boundaries on the same process clock.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite

from receptionist.brain.ports.call_runtime import Clock


@dataclass
class TurnTimeline:
    turn_index: int
    timestamps_seconds: dict[str, float] = field(default_factory=dict)

    def record(self, milestone: str, at_seconds: float) -> None:
        if not isfinite(at_seconds):
            raise ValueError(f"{milestone}: expected finite monotonic seconds")
        self.timestamps_seconds.setdefault(milestone, at_seconds)


class VoiceTimeline:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.turns: dict[int, TurnTimeline] = {}
        self.utterance_turns: dict[str, int] = {}

    def record(self, turn_index: int, milestone: str, at_seconds: float | None = None) -> None:
        if turn_index < 1:
            return
        turn = self.turns.setdefault(turn_index, TurnTimeline(turn_index))
        turn.record(milestone, self.clock.monotonic_seconds() if at_seconds is None else at_seconds)

    def begin_reply(self, utterance_id: str, turn_index: int, *, meaningful: bool = True) -> None:
        if turn_index > 0:
            self.utterance_turns[utterance_id] = turn_index
            self.record(turn_index, "reply_dispatched" if meaningful else "waiting_dispatched")

    def playback(self, utterance_id: str, *, meaningful: bool) -> None:
        turn_index = self.utterance_turns.get(utterance_id, 0)
        self.record(turn_index, "server_first_playback")
        if meaningful:
            self.record(turn_index, "server_first_reply_playback")

    def snapshot(self) -> tuple[Mapping[str, object], ...]:
        return tuple(
            {"turn_index": turn.turn_index, "timestamps_seconds": dict(turn.timestamps_seconds)}
            for turn in self.turns.values()
        )


_WAITING_LINE = re.compile(
    r"(?:(?:sure|okay|ok|hmm|अच्छा|हम्म)[,.]?\s*)?"
    r"(?:(?:just\s+)?(?:one|a)\s+(?:moment|second|minute|sec)(?:,?\s+please)?"
    r"|please\s+(?:hold|wait)(?:\s+(?:a|one)\s+(?:moment|second))?"
    r"|let me (?:check(?: that| on that| that for you)?|see)"
    r"|sure|okay|ok|hmm|mm-hmm|i understand"
    r"|ठीक है|जी|अच्छा|ओके|हम्म|देखते हैं|एक पल|एक मिनट|एक क्षण|एक सेकंड)"
)


def is_waiting_sentence(sentence: str) -> bool:
    """Exclude known standalone waits/backchannels, including model-generated variants.

    This is a measurement label, never a speech decision or semantic correctness check.
    """
    return _WAITING_LINE.fullmatch(sentence.casefold().strip().rstrip(".!?।… ")) is not None
