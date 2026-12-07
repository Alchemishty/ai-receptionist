"""Five latency optimizations, tested without modifying production source code.

1. Dynamic endpointing — adapts min_delay to caller pause rhythm via EMA.
2. VAD-onset speculation — fires Responder prep at silence onset, ~114 ms earlier.
3. Cross-commit turn merging — buffers turns within a window, merges split sentences.
4. Fuzzy speculation matching — allows partial-transcript speculations to hit.
5. speech_final early commit — uses Deepgram's speech_final as an early turn gate.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from receptionist.brain.call.speech_supervisor import ResponderInput
from receptionist.core.call.events import CallerTurnFinal

# ---------------------------------------------------------------------------
# 1. Dynamic endpointing config builder
# ---------------------------------------------------------------------------


def dynamic_endpointing_options(
    min_delay: float = 0.5,
    max_delay: float = 3.0,
    alpha: float = 0.9,
) -> dict[str, object]:
    """Build a TurnHandlingOptions endpointing dict with mode='dynamic'.

    Production uses mode='fixed'; this switches to LiveKit's DynamicEndpointing
    which learns the caller's pause rhythm via an exponential moving average and
    adapts min_delay per-call.
    """
    return {
        "mode": "dynamic",
        "min_delay": min_delay,
        "max_delay": max_delay,
        "alpha": alpha,
    }


# ---------------------------------------------------------------------------
# 2. VAD-onset speculation
# ---------------------------------------------------------------------------


@dataclass
class VadOnsetSpeculator:
    """Fires speculative Responder prep at the moment VAD detects silence.

    Production waits for an is_final transcript before preparing. This fires
    at the speaking→listening transition (VAD silence onset, ~256 ms after
    speech ends), using whatever is_final text has accumulated so far.
    Saves ~114 ms of Responder head start on average.
    """

    prepare: Callable[[str, str | None], None]
    _pending_text: list[str] = field(default_factory=list)
    _pending_language: str | None = None
    _speculation_count: int = 0

    def on_final_transcript(self, text: str, language: str | None) -> None:
        """Accumulate is_final segments (same as production event_bridge)."""
        if text.strip():
            self._pending_text.append(text)
            self._pending_language = language

    def on_user_state_changed(self, new_state: str) -> None:
        """Fire speculation at silence onset, before endpointing wait starts."""
        if new_state == "listening" and self._pending_text:
            joined = " ".join(self._pending_text)
            self.prepare(joined, self._pending_language)
            self._speculation_count += 1

    def on_turn_committed(self) -> None:
        """Clear pending text after a turn commits."""
        self._pending_text.clear()
        self._pending_language = None

    @property
    def speculation_count(self) -> int:
        return self._speculation_count


# ---------------------------------------------------------------------------
# 3. Cross-commit turn merging
# ---------------------------------------------------------------------------


@dataclass
class TurnMerger:
    """Buffers CallerTurnFinal events and merges those within a time window.

    When multi-sentence caller speech triggers split turns (because TTS pauses
    exceed the endpointing threshold), consecutive CallerTurnFinals arrive
    within ~300-500 ms. This merger holds a turn for up to merge_window_ms;
    if another arrives within that window, they're merged into one logical turn.
    """

    merge_window_ms: float = 600.0
    _buffered: CallerTurnFinal | None = None
    _buffered_at_ms: float = 0.0
    _merged_count: int = 0

    def submit(self, turn: CallerTurnFinal, now_ms: float | None = None) -> CallerTurnFinal | None:
        """Submit a turn. Returns a merged turn if the window expired, else None (buffered)."""
        if now_ms is None:
            now_ms = time.monotonic() * 1000

        if self._buffered is None:
            self._buffered = turn
            self._buffered_at_ms = now_ms
            return None

        elapsed = now_ms - self._buffered_at_ms
        if elapsed <= self.merge_window_ms:
            merged_text = f"{self._buffered.text} {turn.text}"
            merged_language = turn.language or self._buffered.language
            self._buffered = CallerTurnFinal(
                self._buffered.turn_index,
                merged_text,
                merged_language,
            )
            self._merged_count += 1
            return None

        # Window expired: emit the buffered turn and buffer the new one.
        ready = self._buffered
        self._buffered = turn
        self._buffered_at_ms = now_ms
        return ready

    def flush(self) -> CallerTurnFinal | None:
        """Emit the buffered turn (on hang-up or silence timeout)."""
        ready, self._buffered = self._buffered, None
        return ready

    @property
    def merged_count(self) -> int:
        return self._merged_count


# ---------------------------------------------------------------------------
# 4. Fuzzy speculation matching
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    cleaned = []
    for char in text.lower():
        if char.isalnum() or char == " " or "ऀ" <= char <= "ॿ":
            cleaned.append(char)
        else:
            cleaned.append(" ")
    return " ".join("".join(cleaned).split())


def fuzzy_match(prepared: ResponderInput, actual: ResponderInput) -> bool:
    """True if a speculative reply prepared for `prepared` is usable for `actual`.

    Relaxes the exact equality check in production (ResponderInput.__eq__) to
    allow:
    - Prefix transcript match (caller added words after speculation fired)
    - Whitespace/punctuation normalization
    - caller_file_version, directive, and language must still match exactly
    """
    if prepared.caller_file_version != actual.caller_file_version:
        return False
    if prepared.directive != actual.directive:
        return False
    if prepared.language != actual.language:
        return False

    if len(prepared.transcript) != len(actual.transcript):
        return False
    if len(prepared.transcript) == 0:
        return True

    # All transcript lines except the last must match exactly.
    for prep_line, act_line in zip(prepared.transcript[:-1], actual.transcript[:-1], strict=True):
        if prep_line != act_line:
            return False

    prep_last = prepared.transcript[-1]
    act_last = actual.transcript[-1]

    if prep_last.speaker != act_last.speaker:
        return False
    if prep_last.language != act_last.language:
        return False

    prep_norm = normalize_text(prep_last.text)
    act_norm = normalize_text(act_last.text)

    if prep_norm == act_norm:
        return True

    # Prefix: the prepared text is a prefix of the actual text.
    return act_norm.startswith(prep_norm) and len(prep_norm) >= 3


# ---------------------------------------------------------------------------
# 5. speech_final early commit
# ---------------------------------------------------------------------------


@dataclass
class SpeechFinalCommitter:
    """Uses Deepgram's speech_final (END_OF_SPEECH) as an early turn commit signal.

    Deepgram sends speech_final ~25 ms after detecting silence (configurable
    via endpointing_ms). LiveKit converts this to END_OF_SPEECH but we
    currently ignore it. This handler uses it to commit turns ~130 ms before
    the endpointing timer would fire, provided the transcript has enough content
    to be meaningful.

    The commit is "soft": it fires prepare_reply and submits the turn event,
    but the endpointing timer's commit is still the authoritative one. If the
    soft commit fires and then more speech arrives, the endpointing timer handles
    the full turn as usual.
    """

    min_words: int = 2
    min_chars: int = 5
    _committed: bool = False
    _commit_count: int = 0

    def on_speech_final(self, text: str) -> bool:
        """Returns True if the text qualifies for early commit."""
        if self._committed:
            return False
        text = text.strip()
        if not text:
            return False
        words = text.split()
        if len(words) < self.min_words or len(text) < self.min_chars:
            return False
        self._committed = True
        self._commit_count += 1
        return True

    def on_turn_committed(self) -> None:
        """Reset after the authoritative commit (endpointing timer)."""
        self._committed = False

    def on_speech_started(self) -> None:
        """Reset when the caller starts speaking again."""
        self._committed = False

    @property
    def commit_count(self) -> int:
        return self._commit_count
