"""A caller turn's language from its text, for voice and text mode alike (owner rulings D1, D5).

Devanagari script, or two or more Hinglish marker words, signal Hindi. Anything else carries no
signal, and the turn keeps the caller's language from their previous turn (English for the
first). The STT vendor's label is only a hint."""

from __future__ import annotations

_HINGLISH_MARKERS = frozenset(
    {
        "haan",
        "han",
        "ji",
        "nahi",
        "nahin",
        "kya",
        "hai",
        "hain",
        "mera",
        "meri",
        "aap",
        "aapka",
        "bhai",
        "bhaiya",
        "kahan",
        "kaha",
        "rakhun",
        "rakh",
        "boliye",
        "bataiye",
        "accha",
        "achha",
        "theek",
        "thik",
        "kaun",
        "kab",
        "kyun",
        "abhi",
        "matlab",
        "aaya",
        "aayi",
        "gaya",
        # vfix2: verb forms of Latin-script Hinglish lines ("main Swiggy se bol raha hoon")
        "hoon",
        "hun",
        "raha",
        "rahi",
        "bol",
        "deta",
        "deti",
        "karna",
        # 2026-11-18: asking for someone ("Aarav hai? Usse bulao na", "phone lagao")
        "mujhe",
        "baat",
        "karni",
        "karo",
        "bulao",
        "usse",
        "usko",
        "unse",
        "unko",
        "bolo",
        "batao",
        "lagao",
        "dijiye",
        "chahiye",
        "ko",
        "ghar",
        "wo",
    }
)


HINDI = "hi"
ENGLISH = "en"  # the call's language before the caller's first signal


def language_signal(text: str) -> str | None:
    """`HINDI` when the text is Devanagari or Hinglish (two or more markers), else None: no
    signal, so the call keeps its language ("Haan", "Kya?", "Yes" after a Hindi turn)."""
    if any("ऀ" <= character <= "ॿ" for character in text):
        return HINDI
    words = {w.strip(".,!?;:").casefold() for w in text.split()}
    return HINDI if len(words & _HINGLISH_MARKERS) >= 2 else None


def turn_language(signal: str | None, previous: str) -> str:
    """The language a caller turn is handled in: its signal, else the previous turn's."""
    return signal if signal is not None else previous
