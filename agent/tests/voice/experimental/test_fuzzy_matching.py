"""Fuzzy speculation matching: allow partial-transcript speculations to hit.

Production uses exact ResponderInput.__eq__ for speculation reuse. If the
caller adds one word after speculation fired, the entire response is discarded.
Fuzzy matching relaxes this to prefix-match on the last transcript line.
"""

from receptionist.brain.call.speech_supervisor import ResponderInput
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.directive import Directive, Goal
from tests.voice.experimental.optimizations import fuzzy_match, normalize_text

_DIRECTIVE = Directive(Goal.TAKE_MESSAGE, "", frozenset(), frozenset())
_OTHER_DIRECTIVE = Directive(Goal.LEARN_PURPOSE, "", frozenset(), frozenset())


def _directive() -> Directive:
    return _DIRECTIVE


def _line(text: str, speaker: Speaker = Speaker.CALLER, language: str = "en") -> TranscriptLine:
    return TranscriptLine(speaker=speaker, text=text, language=language)


def _input(
    *texts: str,
    version: str = "v1",
    directive: Directive | None = None,
    language: str = "en",
    is_final: bool = True,
) -> ResponderInput:
    transcript = tuple(_line(t) for t in texts)
    return ResponderInput(
        caller_file_version=version,
        transcript=transcript,
        directive=directive or _directive(),
        is_final_line=is_final,
        language=language,
    )


class TestNormalizeText:
    def test_strips_punctuation(self) -> None:
        assert normalize_text("Hello, world!") == "hello world"

    def test_collapses_whitespace(self) -> None:
        assert normalize_text("  hello   world  ") == "hello world"

    def test_preserves_devanagari(self) -> None:
        assert normalize_text("नमस्ते, hello!") == "नमस्ते hello"

    def test_lowercases(self) -> None:
        assert normalize_text("HELLO WORLD") == "hello world"


class TestFuzzyMatch:
    def test_exact_match(self) -> None:
        """Fails if exact equality isn't recognized — the baseline case."""
        a = _input("Hello, this is Rahul.")
        assert fuzzy_match(a, a)

    def test_prefix_match(self) -> None:
        """Fails if speculation with partial text is discarded when the caller
        just added more words. This is the primary hit-rate improvement."""
        prepared = _input("Hello this is Rahul")
        actual = _input("Hello this is Rahul calling about dinner")
        assert fuzzy_match(prepared, actual)

    def test_punctuation_difference(self) -> None:
        """Fails if punctuation differences between STT segments cause a miss."""
        prepared = _input("Hello, this is Rahul")
        actual = _input("Hello this is Rahul.")
        assert fuzzy_match(prepared, actual)

    def test_different_meaning_no_match(self) -> None:
        """Fails if completely different text is treated as a match — a false positive
        would serve the wrong response to the caller."""
        prepared = _input("Hello this is Rahul")
        actual = _input("I need to cancel my order")
        assert not fuzzy_match(prepared, actual)

    def test_different_directive_no_match(self) -> None:
        """Fails if a different directive is ignored — the response would be for
        the wrong conversation phase."""
        prepared = _input("Hello", directive=_DIRECTIVE)
        actual = _input("Hello", directive=_OTHER_DIRECTIVE)
        assert not fuzzy_match(prepared, actual)

    def test_different_language_no_match(self) -> None:
        """Fails if language mismatch is ignored — the response would be in the
        wrong language."""
        prepared = _input("Hello", language="en")
        actual = _input("Hello", language="hi")
        assert not fuzzy_match(prepared, actual)

    def test_different_version_no_match(self) -> None:
        """Fails if a stale caller file version is reused — the caller's context
        may have changed (new identity data, rule changes)."""
        prepared = _input("Hello", version="v1")
        actual = _input("Hello", version="v2")
        assert not fuzzy_match(prepared, actual)

    def test_multi_turn_transcript_prefix(self) -> None:
        """Fails if multi-line transcripts where the speculated response has
        fewer turns are rejected. The speculation may have been prepared after
        the first turn; the actual includes both turns."""
        prepared = _input("Hello, this is Rahul")
        actual = ResponderInput(
            caller_file_version="v1",
            transcript=(
                _line("Hello, this is Rahul"),
                _line("How can I help you?", Speaker.AGENT),
                _line("I need to speak to the owner"),
            ),
            directive=_directive(),
            is_final_line=True,
            language="en",
        )
        # prepared only has 1 line, actual has 3 — this should NOT match because
        # they're at different points in the conversation
        assert not fuzzy_match(prepared, actual)

    def test_same_history_different_last_turn(self) -> None:
        """Fails if the last turn's text doesn't use prefix matching."""
        history = (
            _line("Hello, this is Rahul"),
            _line("How can I help you?", Speaker.AGENT),
        )
        prepared = ResponderInput(
            caller_file_version="v1",
            transcript=(*history, _line("Tell Asha")),
            directive=_directive(),
            is_final_line=True,
            language="en",
        )
        actual = ResponderInput(
            caller_file_version="v1",
            transcript=(*history, _line("Tell Asha I'll be late for dinner")),
            directive=_directive(),
            is_final_line=True,
            language="en",
        )
        assert fuzzy_match(prepared, actual)

    def test_same_history_unrelated_last_turn(self) -> None:
        """Fails if an unrelated last turn matches just because history is the same."""
        history = (
            _line("Hello, this is Rahul"),
            _line("How can I help you?", Speaker.AGENT),
        )
        prepared = ResponderInput(
            caller_file_version="v1",
            transcript=(*history, _line("Tell Asha about dinner")),
            directive=_directive(),
            is_final_line=True,
            language="en",
        )
        actual = ResponderInput(
            caller_file_version="v1",
            transcript=(*history, _line("I want to cancel")),
            directive=_directive(),
            is_final_line=True,
            language="en",
        )
        assert not fuzzy_match(prepared, actual)

    def test_too_short_prefix_no_match(self) -> None:
        """Fails if a very short prefix (< 3 chars normalized) matches — a one-word
        'Hi' shouldn't count as a valid prefix for 'Hi cancel my order'."""
        prepared = _input("Hi")
        actual = _input("Hi cancel my entire order immediately")
        assert not fuzzy_match(prepared, actual)

    def test_empty_transcripts_match(self) -> None:
        """Fails if two empty transcripts don't match."""
        a = ResponderInput("v1", (), _directive(), True, "en")
        assert fuzzy_match(a, a)

    def test_prepared_longer_than_actual_no_match(self) -> None:
        """Fails if a speculation with more transcript lines than the actual
        request is accepted — the actual caller said less than expected."""
        prepared = ResponderInput(
            "v1",
            (_line("Hello"), _line("How are you?", Speaker.AGENT), _line("Fine")),
            _directive(),
            True,
            "en",
        )
        actual = _input("Hello")
        assert not fuzzy_match(prepared, actual)

    def test_added_filler_word(self) -> None:
        """Fails if 'please' added at the end prevents a match — common in real calls."""
        prepared = _input("Tell Asha to call me")
        actual = _input("Tell Asha to call me please")
        assert fuzzy_match(prepared, actual)

    def test_hinglish_text_match(self) -> None:
        """Fails if Devanagari text isn't handled by the normalizer."""
        prepared = _input("नमस्ते, मैं Rahul बोल रहा हूँ")
        actual = _input("नमस्ते, मैं Rahul बोल रहा हूँ, please call me")
        assert fuzzy_match(prepared, actual)
