"""Name tokenisation and phonetic keys for Indian names in romanised or Devanagari script."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

LABEL_STOPLIST = frozenset(
    {
        "dr",
        "mr",
        "mrs",
        "ms",
        "mom",
        "mummy",
        "papa",
        "dad",
        "bhaiya",
        "bhai",
        "didi",
        "uncle",
        "aunty",
        "ji",
        "sir",
        "madam",
        "office",
        "work",
        "home",
        "new",
        "old",
    }
)


@dataclass(frozen=True)
class NameTokens:
    name_tokens: tuple[str, ...]
    label_tokens: tuple[str, ...]


def _is_word_character(character: str) -> bool:
    category = unicodedata.category(character)
    return category.startswith("L") or category.startswith("M")


def tokenize_name(display_name: str) -> NameTokens:
    """Split a display name into name tokens and label tokens (titles, relationships)."""
    cleaned = "".join(c if _is_word_character(c) else " " for c in display_name.casefold())
    names: list[str] = []
    labels: list[str] = []
    for token in cleaned.split():
        (labels if token in LABEL_STOPLIST else names).append(token)
    return NameTokens(tuple(names), tuple(labels))


def surface_name_tokens(display_name: str) -> tuple[str, ...]:
    """The name tokens of `tokenize_name`, as written (case kept), labels removed. A spoken
    confirmation says the name the way it was heard."""
    cleaned = "".join(c if _is_word_character(c) else " " for c in display_name)
    return tuple(token for token in cleaned.split() if token.casefold() not in LABEL_STOPLIST)


_VOWELS = set("aeiou")
_REPLACEMENTS = (
    ("aa", "a"),
    ("ee", "i"),
    ("ii", "i"),
    ("oo", "u"),
    ("uu", "u"),
    ("w", "v"),
    ("ph", "f"),
    ("z", "j"),
    ("q", "k"),
    ("ck", "k"),
    ("sh", "s"),
)


def phonetic_key(token: str) -> str:
    """Fold common romanisation variants of a name to one key (spec rules, Plan 1 Task 4)."""
    latin = re.sub(r"[^a-z]", "", token.casefold())
    if not latin:
        return token.casefold()
    for old, new in _REPLACEMENTS:
        latin = latin.replace(old, new)
    latin = re.sub(r"(?<=[^aeiouh])h", "", latin)
    latin = re.sub(r"(.)\1+", r"\1", latin)
    latin = re.sub(r"(?<=[^aeiou])y(?=[^aeiou])", "i", latin)
    if len(latin) > 2 and latin.endswith("a"):
        latin = latin[:-1]
    return latin
