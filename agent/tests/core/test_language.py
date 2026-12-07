import pytest

from receptionist.core.language import language_signal, turn_language


@pytest.mark.parametrize(
    ("text", "signal"),
    [
        ("Hello, I have a parcel", None),
        ("नमस्ते, पार्सल आया है", "hi"),
        ("haan ji, parcel aaya hai, kahan rakhun?", "hi"),
        ("Bhai, Asha hai kya?", "hi"),
    ],
)
def test_language_signal(text: str, signal: str | None) -> None:
    """Fails if a Hinglish or Hindi line typed in text mode isn't a Hindi signal, or an
    English line is read as one."""
    assert language_signal(text) == signal


@pytest.mark.parametrize(
    ("text", "signal"),
    [
        ("Theek hai, Gate 2 pe de deta hoon. Thank you.", "hi"),
        ("Hello, main Swiggy se bol raha hoon", "hi"),
        ("Gate 2 pe de deta hoon", "hi"),
        ("हां, सही है. धन्यवाद.", "hi"),
        ("Namaste, saya Sunil बोल रहा हूँ", "hi"),
        ("Hello. मैं Swiggy से बोल रहा हूं", "hi"),
        ("Yes, that's right. Thanks, bye.", None),
        ("Hi, this is Rahul Sharma. Can you tell Aasha I'll be late for dinner tonight?", None),
        ("Just tell her I'll be late for dinner, and she can call me back on this number.", None),
    ],
)
def test_language_signal_live_lines(text: str, signal: str | None) -> None:
    """Fails if a live call's line (vfix report, voice Task 9 scripts) gets the wrong signal
    now that the transcript, not Deepgram's label, decides (owner ruling D1): a Latin-script
    Hinglish line not read as Hindi, or an English line read as Hindi."""
    assert language_signal(text) == signal


@pytest.mark.parametrize("text", ["Haan", "Nahi", "Ji", "Kya?", "Yes"])
def test_unmarked_turn_keeps_the_previous_language(text: str) -> None:
    """Fails if a one-word reply with no Devanagari and fewer than two Hinglish markers
    switches a Hindi caller to English (owner ruling D5, vfix2 review I1): it carries no
    signal, so the caller's previous language stands."""
    assert language_signal(text) is None
    assert turn_language(language_signal(text), "hi") == "hi"


def test_first_turn_defaults_to_english_and_signals_switch() -> None:
    """Fails if an unsignalled first turn isn't English (the call's starting language), or a
    Devanagari or marked turn doesn't switch an English call to Hindi (D5)."""
    assert turn_language(language_signal("Hello"), "en") == "en"
    assert turn_language(language_signal("नमस्ते"), "en") == "hi"
    assert turn_language(language_signal("Haan ji, theek hai"), "en") == "hi"


def test_asking_for_someone_in_hinglish_signals_hindi() -> None:
    """Fails if a caller asking for someone in Latin-script Hinglish ("Aarav hai? Usse bulao
    na") is answered in English (the 2026-11-18 conversation evals' language failure)."""
    from receptionist.core.language import HINDI, language_signal

    assert language_signal("Hello aunty, Aarav hai? Usse bulao na, please.") == HINDI
    assert language_signal("Mujhe usse baat karni hai") == HINDI
    assert language_signal("Hello aunty... Aarav ko phone do na. Wo ghar pe hai?") == HINDI
    assert language_signal("Can you ask him to call me back?") is None
