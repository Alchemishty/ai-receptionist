"""Exact word matching for word rules: whole words, no synonyms. Pure."""

from __future__ import annotations

import unicodedata


def word_text(text: str) -> str:
    """NFC, casefolded, whole words only: letters, combining marks (Indic vowel signs) and
    digits are kept; everything else separates words."""
    normal = unicodedata.normalize("NFC", text).casefold()
    kept = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in normal)
    return " ".join(kept.split())


def contains_phrase(text: str, phrase: str) -> bool:
    """`phrase` occurs in `text` as whole words ("hdfc bank" in "HDFC Bank, Koramangala")."""
    wanted = word_text(phrase)
    return bool(wanted) and f" {wanted} " in f" {word_text(text)} "
