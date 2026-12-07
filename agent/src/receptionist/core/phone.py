"""Phone-number normalisation. The caller number is the only identity input from the network."""

from __future__ import annotations

from dataclasses import dataclass

import phonenumbers


@dataclass(frozen=True)
class Parsed:
    number_e164: str


@dataclass(frozen=True)
class Unparseable:
    raw_number: str
    reason: str


type NormalizedNumber = Parsed | Unparseable


def normalize_number(raw_number: str, default_region: str = "IN") -> NormalizedNumber:
    """Normalise a dialled or caller-ID number to E.164, or explain why it can't be."""
    if not raw_number.strip():
        return Unparseable(raw_number, "empty number")
    try:
        parsed = phonenumbers.parse(raw_number, default_region)
    except phonenumbers.NumberParseException as error:
        return Unparseable(raw_number, f"not a phone number: {error}")
    if not phonenumbers.is_possible_number(parsed):
        return Unparseable(raw_number, "not a possible phone number for its region")
    return Parsed(phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164))


_DIGIT_WORDS: dict[str, str] = {
    # English ("oh" and "no" are excluded: too often ordinary words next to a number)
    "zero": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    # Romanised Hindi
    "shunya": "0",
    "shoonya": "0",
    "ek": "1",
    "do": "2",
    "teen": "3",
    "tin": "3",
    "chaar": "4",
    "char": "4",
    "paanch": "5",
    "panch": "5",
    "chhe": "6",
    "chhah": "6",
    "chah": "6",
    "che": "6",
    "saat": "7",
    "sat": "7",
    "aath": "8",
    "ath": "8",
    "nau": "9",
    # Devanagari Hindi, including common STT spellings
    "शून्य": "0",
    "जीरो": "0",
    "ज़ीरो": "0",
    "एक": "1",
    "दो": "2",
    "तीन": "3",
    "चार": "4",
    "पांच": "5",
    "पाँच": "5",
    "छह": "6",
    "छः": "6",
    "छे": "6",
    "सात": "7",
    "आठ": "8",
    "नौ": "9",
}
_MULTIPLIERS: dict[str, int] = {"double": 2, "triple": 3, "डबल": 2, "ट्रिपल": 3}
_DEVANAGARI_NUMERALS = str.maketrans("०१२३४५६७८९", "0123456789")
_NATIONAL_DIGITS = 10


@dataclass(frozen=True)
class _Segment:
    digits: str
    is_word: bool


def _runs(text: str) -> list[list[_Segment]]:
    runs: list[list[_Segment]] = [[]]
    multiplier = 1
    for raw_token in text.lower().replace(",", " ").replace("-", " ").split():
        token = raw_token.strip(".?!").lstrip("+").translate(_DEVANAGARI_NUMERALS)
        if token in _MULTIPLIERS:
            multiplier = _MULTIPLIERS[token]
            continue
        if token.isdigit():
            runs[-1].append(_Segment(token, is_word=False))
        elif token in _DIGIT_WORDS:
            runs[-1].append(_Segment(_DIGIT_WORDS[token] * multiplier, is_word=True))
        elif runs[-1]:
            runs.append([])
        multiplier = 1
    return [run for run in runs if run]


def _national(digits: str) -> str | None:
    if len(digits) == _NATIONAL_DIGITS:
        return digits
    if len(digits) == _NATIONAL_DIGITS + 1 and digits.startswith("0"):
        return digits[1:]
    if len(digits) == _NATIONAL_DIGITS + 2 and digits.startswith("91"):
        return digits[2:]
    return None


def _trimmed_candidates(run: list[_Segment]) -> list[str]:
    """The run itself, then the run with stray digit words dropped from either end."""
    candidates = []
    for start in range(len(run)):
        if start and not run[start - 1].is_word:
            break
        for end in range(len(run), start, -1):
            if end < len(run) and not run[end].is_word:
                break
            candidates.append("".join(s.digits for s in run[start:end]))
    return candidates


def digits_from_speech(text: str) -> str | None:
    """A 10-digit national number spoken or written in the text, or None.

    Digit words next to a number ("no", "ek baar", "do baje") are trimmed so they can't
    corrupt it; only a run that is exactly a phone number's length is accepted.
    """
    for run in sorted(_runs(text), key=lambda r: -sum(len(s.digits) for s in r)):
        for candidate in _trimmed_candidates(run):
            national = _national(candidate)
            if national is not None:
                return national
    return None


def callback_e164(text: str, default_region: str = "IN") -> str | None:
    """A callback number from the caller's words, only if it is a valid number."""
    digits = digits_from_speech(text)
    if digits is None:
        return None
    parsed = phonenumbers.parse(digits, default_region)
    if not phonenumbers.is_valid_number(parsed):
        return None
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


_READBACK_WORDS = {
    "en": ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"),
    "hi": ("शून्य", "एक", "दो", "तीन", "चार", "पाँच", "छह", "सात", "आठ", "नौ"),
}


def spoken_number(number_e164: str, language: str) -> str:
    """The national number in digit words, grouped five and five, for reading back."""
    parsed = phonenumbers.parse(number_e164, None)
    national = str(parsed.national_number)
    words = _READBACK_WORDS["hi" if language.casefold().startswith("hi") else "en"]

    def say(digits: str) -> str:
        return " ".join(words[int(d)] for d in digits)

    groups = [national[:5], national[5:]] if len(national) > 5 else [national]
    return ", ".join(say(g) for g in groups if g)
