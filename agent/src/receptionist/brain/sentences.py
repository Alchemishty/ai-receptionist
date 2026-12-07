"""Split a token stream into sentences so speech can start on the first one.

A sentence ends at `.`, `?`, `!` or `।` followed by whitespace. `?`, `!` and `।` always end
one. A `.` doesn't after a title ("Dr."), an initial ("A."), "Rs."/"No."/"Mt." before a
digit, or "etc."/"vs."/"e.g."/"i.e." before a lowercase word (review S12). A `.` between
digits ("2.5") has no whitespace after it, so it never ends one. Only after "Rs.", "No.",
"Mt.", "etc.", "vs.", "e.g." or "i.e." does the answer depend on the next character, and
only then does the chunker wait for it: feeding text one character at a time gives the same
sentences as feeding it whole.
"""

from __future__ import annotations

import re

_CANDIDATE_END = re.compile(r"[.?!।]\s+")
_WORD_BEFORE = re.compile(r"([^\W\d_]+(?:\.[^\W\d_]+)*)$")
_TITLES = frozenset({"dr", "mr", "mrs", "ms", "prof", "jr", "sr", "st", "shri", "smt"})
_BEFORE_A_NUMBER = frozenset({"rs", "no", "mt"})
_BEFORE_LOWERCASE = frozenset({"etc", "vs", "e.g", "i.e"})


def _period_ends_sentence(before: str, next_character: str | None) -> bool | None:
    """Whether the `.` after `before` ends a sentence; None when it depends on a next
    character that hasn't arrived yet."""
    match = _WORD_BEFORE.search(before)
    if match is None:
        return True
    word = match.group(1)
    folded = word.casefold()
    if folded in _TITLES:
        return False
    if len(word) == 1 and word.isupper():  # an initial
        return False
    if folded in _BEFORE_A_NUMBER or folded in _BEFORE_LOWERCASE:
        if next_character is None:
            return None
        if folded in _BEFORE_A_NUMBER:
            return not next_character.isdigit()
        return not next_character.islower()
    return True


class SentenceChunker:
    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, text: str) -> list[str]:
        self._buffer += text
        sentences: list[str] = []
        start = 0
        for candidate in _CANDIDATE_END.finditer(self._buffer):
            end, after = candidate.start() + 1, candidate.end()
            if self._buffer[candidate.start()] == ".":
                next_character = self._buffer[after] if after < len(self._buffer) else None
                ends = _period_ends_sentence(
                    self._buffer[start : candidate.start()], next_character
                )
                if ends is None:
                    break  # "No. " or "etc. ": the next character decides; wait for it
                if not ends:
                    continue
            sentence = self._buffer[start:end].strip()
            if sentence:
                sentences.append(sentence)
            start = after
        self._buffer = self._buffer[start:]
        return sentences

    def flush(self) -> list[str]:
        rest, self._buffer = self._buffer.strip(), ""
        return [rest] if rest else []
