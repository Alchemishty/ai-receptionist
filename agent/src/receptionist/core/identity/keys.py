"""The one key space for names in every script (identity design §3.1).

`name_key` is the only caller of `phonetic_key` outside `core/names.py`: every stored or
compared name key comes from here, so Devanagari and romanised spellings share keys.
"""

from __future__ import annotations

from receptionist.core.identity.translit import has_devanagari, transliterate_devanagari
from receptionist.core.names import phonetic_key

_VOWELS = frozenset("aeiou")


def _is_consonant(character: str) -> bool:
    """A Latin consonant; "y" and "w" count as consonants."""
    return "a" <= character <= "z" and character not in _VOWELS


def _fold_medial_a(key: str) -> str:
    """Drop every "a" after the key's first vowel that sits between two consonants, so
    "kamala" and "kamla" share `kaml` (and schwa variation never splits a pair)."""
    first_vowel = next((i for i, c in enumerate(key) if c in _VOWELS), None)
    if first_vowel is None:
        return key
    return "".join(
        character
        for i, character in enumerate(key)
        if not (
            character == "a"
            and first_vowel < i < len(key) - 1
            and _is_consonant(key[i - 1])
            and _is_consonant(key[i + 1])
        )
    )


def name_key(surface: str) -> str:
    """The canonical key of one name token: to Latin (Devanagari is transliterated), then
    `phonetic_key`, then the medial-"a" fold. Never empty for a non-empty surface."""
    latin = transliterate_devanagari(surface) if has_devanagari(surface) else surface
    key = _fold_medial_a(phonetic_key(latin))
    # Only unmapped characters ("ॐ") transliterate to nothing: key on the surface itself.
    return key or surface.casefold()


def consonant_skeleton(key: str) -> str:
    """The key's first letter, then its remaining consonants ("y" and "w" included)."""
    if not key:
        return key
    return key[0] + "".join(c for c in key[1:] if _is_consonant(c))
