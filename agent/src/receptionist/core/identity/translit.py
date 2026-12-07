"""Deterministic Devanagari → Latin transliteration for names (identity design §3.1).

A consonant carries an inherent "a"; a vowel sign replaces it and a virama removes it. There
is no schwa deletion (review I8): `name_key`'s medial-"a" fold absorbs that variation in both
scripts alike. Nukta forms fold to their base consonant. Text outside the Devanagari block
passes through unchanged.
"""

from __future__ import annotations

import unicodedata

_DEVANAGARI_FIRST = 0x0900
_DEVANAGARI_LAST = 0x097F
_VIRAMA = "्"
_NUKTA = "़"
_JA = "ज"
_NYA = "ञ"
_JNYA = "gy"  # ज्ञ, the one conjunct that doesn't follow from its parts

_CONSONANTS: dict[str, str] = {
    "क": "k",
    "ख": "kh",
    "ग": "g",
    "घ": "gh",
    "ङ": "n",
    "च": "ch",
    "छ": "chh",
    "ज": "j",
    "झ": "jh",
    "ञ": "n",
    "ट": "t",
    "ठ": "th",
    "ड": "d",
    "ढ": "dh",
    "ण": "n",
    "त": "t",
    "थ": "th",
    "द": "d",
    "ध": "dh",
    "न": "n",
    "प": "p",
    "फ": "ph",
    "ब": "b",
    "भ": "bh",
    "म": "m",
    "य": "y",
    "र": "r",
    "ल": "l",
    "ळ": "l",
    "व": "v",
    "श": "sh",
    "ष": "sh",
    "स": "s",
    "ह": "h",
}
_VOWEL_SIGNS: dict[str, str] = {
    "ा": "a",
    "ि": "i",
    "ी": "i",
    "ु": "u",
    "ू": "u",
    "ृ": "ri",
    "ॄ": "ri",
    "े": "e",
    "ै": "ai",
    "ो": "o",
    "ौ": "au",
    "ॉ": "o",
    "ॅ": "e",
    "ॆ": "e",
    "ॊ": "o",
}
_INDEPENDENT_VOWELS: dict[str, str] = {
    "अ": "a",
    "आ": "a",
    "इ": "i",
    "ई": "i",
    "उ": "u",
    "ऊ": "u",
    "ऋ": "ri",
    "ॠ": "ri",
    "ए": "e",
    "ऐ": "ai",
    "ओ": "o",
    "औ": "au",
    "ऑ": "o",
    "ऍ": "e",
    "ऎ": "e",
    "ऒ": "o",
}
_MARKS: dict[str, str] = {
    "ं": "n",  # anusvara
    "ँ": "n",  # chandrabindu
    "\u0903": "h",  # visarga (written as an escape: ruff reads it as a colon)
}


def _is_devanagari(character: str) -> bool:
    return _DEVANAGARI_FIRST <= ord(character) <= _DEVANAGARI_LAST


def has_devanagari(text: str) -> bool:
    """Whether any character of `text` is in the Devanagari block."""
    return any(_is_devanagari(character) for character in text)


def _fold_nukta(text: str) -> str:
    """NFC, then every nukta form (precomposed U+0958 to U+095F or base + U+093C) to its base."""
    decomposed = unicodedata.normalize("NFD", unicodedata.normalize("NFC", text))
    return unicodedata.normalize("NFC", decomposed.replace(_NUKTA, ""))


def transliterate_devanagari(text: str) -> str:
    """Romanise the Devanagari in `text` with the fixed table; other characters are kept.
    Devanagari outside the table (digits, danda, signs) is dropped."""
    characters = _fold_nukta(text)
    out: list[str] = []
    index = 0
    while index < len(characters):
        character = characters[index]
        if character == _JA and characters[index + 1 : index + 3] == _VIRAMA + _NYA:
            consonant: str | None = _JNYA
            index += 3
        else:
            consonant = _CONSONANTS.get(character)
            index += 1 if consonant is not None else 0
        if consonant is not None:
            out.append(consonant)
            following = characters[index] if index < len(characters) else ""
            if following == _VIRAMA:
                index += 1
            elif following in _VOWEL_SIGNS:
                out.append(_VOWEL_SIGNS[following])
                index += 1
            else:
                out.append("a")
            continue
        index += 1
        if character in _INDEPENDENT_VOWELS:
            out.append(_INDEPENDENT_VOWELS[character])
        elif character in _MARKS:
            out.append(_MARKS[character])
        elif not _is_devanagari(character):
            out.append(character)
    return "".join(out)
