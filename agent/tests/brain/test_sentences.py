import pytest

from receptionist.brain.sentences import SentenceChunker


def test_sentences_emitted_as_they_complete() -> None:
    """Fails if TTS has to wait for the whole reply instead of the first sentence."""
    chunker = SentenceChunker()
    assert chunker.feed("Hello there") == []
    assert chunker.feed(". How can") == ["Hello there."]
    assert chunker.feed(" I help? Ok") == ["How can I help?"]
    assert chunker.flush() == ["Ok"]


def test_hindi_danda_ends_sentence() -> None:
    """Fails if Hindi replies are held until the very end because '।' isn't a sentence end."""
    chunker = SentenceChunker()
    assert chunker.feed("जी, बताइए। आप ") == ["जी, बताइए।"]


def test_decimal_and_initials_not_split() -> None:
    """Fails if '2.5' or 'Dr. Rao' is split into two spoken fragments."""
    chunker = SentenceChunker()
    assert chunker.feed("It's 2.5 km away, ask Dr.Rao") == []
    assert chunker.flush() == ["It's 2.5 km away, ask Dr.Rao"]


FOCUS_5 = "Dr. A. K. Sharma said 2.5 lakh. Is that right?"


def chunk_whole(text: str) -> list[str]:
    chunker = SentenceChunker()
    return chunker.feed(text) + chunker.flush()


def test_chunker_keeps_abbreviations_initials_decimals() -> None:
    """Fails if a title ("Dr."), initials ("A. K.") or a decimal ("2.5") is spoken as its
    own fragment instead of the reply being two sentences (Review Focus 5, review S12)."""
    assert chunk_whole(FOCUS_5) == ["Dr. A. K. Sharma said 2.5 lakh.", "Is that right?"]


@pytest.mark.parametrize(
    "title", ["Dr", "Mr", "Mrs", "Ms", "Prof", "Jr", "Sr", "St", "Shri", "Smt", "dr", "SHRI"]
)
def test_chunker_keeps_titles(title: str) -> None:
    """Fails if a title, in any case, ends a sentence before the name it belongs to."""
    assert chunk_whole(f"Please ask {title}. Verma to call. Thanks.") == [
        f"Please ask {title}. Verma to call.",
        "Thanks.",
    ]


def test_chunker_still_splits_hindi_danda() -> None:
    """Fails if '।' stops ending a sentence, even straight after an initial."""
    assert chunk_whole("जी, बताइए। आप कौन?") == ["जी, बताइए।", "आप कौन?"]
    assert chunk_whole("Is it A? Yes, A। Thanks.") == ["Is it A?", "Yes, A।", "Thanks."]


def test_chunker_splits_spoken_no() -> None:
    """Fails if a spoken "No." stops ending a sentence, or "Rs." before an amount splits."""
    assert chunk_whole("No. I'll call later.") == ["No.", "I'll call later."]
    assert chunk_whole("Rs. 500 is due.") == ["Rs. 500 is due."]
    assert chunk_whole("Flat No. 4 is ours. Mt. 2 is far.") == [
        "Flat No. 4 is ours.",
        "Mt. 2 is far.",
    ]


def test_chunker_latin_abbreviations_need_lowercase_after() -> None:
    """Fails if "etc." / "e.g." always split, or never end a sentence."""
    assert chunk_whole("Bring forms, IDs etc. and photos. Done.") == [
        "Bring forms, IDs etc. and photos.",
        "Done.",
    ]
    assert chunk_whole("Bring forms etc. Then come.") == ["Bring forms etc.", "Then come."]
    assert chunk_whole("Some cases, e.g. loans, i.e. debts. Ok.") == [
        "Some cases, e.g. loans, i.e. debts.",
        "Ok.",
    ]


def test_chunker_feed_granularity() -> None:
    """Fails if feeding the reply one character at a time (as a token stream can) splits it
    differently from feeding it whole."""
    chunker = SentenceChunker()
    pieces: list[str] = []
    for character in FOCUS_5:
        pieces += chunker.feed(character)
    pieces += chunker.flush()
    assert pieces == chunk_whole(FOCUS_5)


def test_chunker_emits_plain_sentence_without_waiting() -> None:
    """Fails if an ordinary sentence ending "...there. " is held back for the next token, so
    speech starts late and a reply that breaks mid-stream loses its first sentence."""
    chunker = SentenceChunker()
    assert chunker.feed("Hello there. ") == ["Hello there."]
    assert chunker.feed("Ask Dr. ") == []  # a title never ends a sentence
    assert chunker.feed("Rao. No. ") == ["Ask Dr. Rao."]  # "No." waits for what follows
    assert chunker.feed("5 is free.") == []
    assert chunker.flush() == ["No. 5 is free."]
