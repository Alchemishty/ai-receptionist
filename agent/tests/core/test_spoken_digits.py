from receptionist.core.phone import Parsed, digits_from_speech, normalize_number


def test_spoken_hindi_digits_normalise() -> None:
    """Fails if a callback number spoken in Hindi digit words is lost."""
    text = "nau aath saat chhe paanch chaar teen do ek shunya"
    assert normalize_number(digits_from_speech(text) or "") == Parsed("+919876543210")


def test_double_and_triple_expand() -> None:
    """Fails if 'double five' style numbers are mis-transcribed."""
    assert digits_from_speech("nine eight double five triple zero one two three") == "9855000123"


def test_mixed_script_digits() -> None:
    """Fails if Devanagari digit words or numerals in a Hinglish turn are ignored."""
    assert digits_from_speech("मेरा नंबर ९८७६५ 43210 है") == "9876543210"


def test_short_number_returns_none() -> None:
    """Fails if a time or amount ('five hundred') is mistaken for a phone number."""
    assert digits_from_speech("I'll come at five") is None


def test_hindi_word_digits_in_devanagari() -> None:
    """Fails if digits spoken as Devanagari words are not recognised."""
    text = "नौ आठ सात छह पांच चार तीन दो एक शून्य"
    assert digits_from_speech(text) == "9876543210"


import pytest  # noqa: E402

from receptionist.core.phone import callback_e164  # noqa: E402


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("my phone no 9876543210", "+919876543210"),
        ("nau aath saat chhe paanch chaar teen do one zero do baje ke baad", "+919876543210"),
        ("9876543210 ek baar call kar lena", "+919876543210"),
        ("नौ आठ सात छे पांच चार तीन दो एक जीरो", "+919876543210"),
        ("call me on 098765 43210", "+919876543210"),
        ("+91 98765 43210 pe call karna", "+919876543210"),
    ],
)
def test_callback_number_survives_neighbouring_words(text: str, expected: str) -> None:
    """Fails if words next to a spoken number corrupt it into a wrong but 'valid' number (I6)."""
    assert callback_e164(text) == expected


@pytest.mark.parametrize("text", ["I'll come at five", "flat 402, tower 3", "1234567890123"])
def test_no_callback_number_when_none_given(text: str) -> None:
    """Fails if times, flat numbers or garbage are stored as a callback number."""
    assert callback_e164(text) is None


def test_spoken_number_groups() -> None:
    """Fails if a callback number isn't read back as the national number in digit words,
    grouped five and five (so the caller can check it), in the caller's language."""
    from receptionist.core.phone import spoken_number

    assert spoken_number("+919876543210", "en") == (
        "nine eight seven six five, four three two one zero"
    )
    assert spoken_number("+919876543210", "hi") == "नौ आठ सात छह पाँच, चार तीन दो एक शून्य"
