"""Whether a caller transcript is the receptionist's own words coming back (echo).

A browser's echo canceller needs a moment to adapt, so the start of the greeting can come
back through the caller's microphone and be transcribed as a caller turn (owner, 2026-11-18:
"This is", "Hai!", "Miras", "Hi. The Mira's AI", "This is Mira"). STT garbles echo, so the
match is loose: every word matches a said word closely, or most words do and the rest are
short, or most of the letters run in order through what was said.
"""

from __future__ import annotations

from difflib import SequenceMatcher

_WORD_EDGE = ".,!?…।॥\"'()-:;"
_WORD_SIMILARITY = 0.7  # "hai" ~ "hi" 0.8, "miras" ~ "meeras" 0.73; "hello" ~ "help" 0.67
_MATCHED_SHARE = 0.7  # with only short words unmatched ("the", "is")
_SHORT_WORD_LETTERS = 3
_LETTER_COVERAGE = 0.7  # "This is Mira" 0.7; "This is Rahul" against the greeting 0.55
_MIN_RUN_LETTERS = 3


def repeats(heard: str, said: str) -> bool:
    """Whether `heard` could be `said` coming back. A transcript with no words: True."""
    heard_words, said_words = _words(heard), _words(said)
    if not heard_words:
        return True
    spoken = set(said_words)
    unmatched = [w for w in heard_words if not _close_to_any(w, spoken)]
    if not unmatched:
        return True
    matched_share = 1 - len(unmatched) / len(heard_words)
    if matched_share >= _MATCHED_SHARE and all(len(w) <= _SHORT_WORD_LETTERS for w in unmatched):
        return True
    return _coverage(_letters(heard_words), _letters(said_words)) >= _LETTER_COVERAGE


def _close_to_any(word: str, spoken: set[str]) -> bool:
    return word in spoken or any(
        SequenceMatcher(None, word, other).ratio() >= _WORD_SIMILARITY for other in spoken
    )


def _coverage(heard: str, said: str) -> float:
    """The share of `heard` matched, in order, by runs of 3+ characters of `said`."""
    if not heard or not said:
        return 0.0
    blocks = SequenceMatcher(None, heard, said, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks if b.size >= _MIN_RUN_LETTERS) / len(heard)


def _letters(words: list[str]) -> str:
    return "".join(ch for w in words for ch in w if ch.isalnum())


def _words(text: str) -> list[str]:
    """Lower-case words without edge punctuation or apostrophes ("meera's" -> "meeras")."""
    words = (raw.strip(_WORD_EDGE).replace("'", "") for raw in text.casefold().split())
    return [w for w in words if w]
