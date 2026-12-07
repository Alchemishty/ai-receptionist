import pytest

from receptionist.core.names import NameTokens, phonetic_key, tokenize_name


def test_labels_split_from_name_tokens() -> None:
    """Fails if relationship labels are sent for transliteration as names."""
    assert tokenize_name("Rahul Bhaiya (Work) 🎉") == NameTokens(("rahul",), ("bhaiya", "work"))


def test_devanagari_tokens_kept() -> None:
    """Fails if Devanagari names are stripped to nothing during tokenisation."""
    assert tokenize_name("राहुल शर्मा").name_tokens == ("राहुल", "शर्मा")


@pytest.mark.parametrize(
    ("a", "b"), [("rahul", "raahul"), ("shweta", "sweta"), ("vikas", "wikas"), ("priya", "preeya")]
)
def test_romanisation_variants_share_key(a: str, b: str) -> None:
    """Fails if common Hindi romanisation variants don't match phonetically."""
    assert phonetic_key(a) == phonetic_key(b)


def test_distinct_names_differ() -> None:
    """Fails if phonetic folding is so aggressive that Rohit matches Rahul."""
    assert phonetic_key("rohit") != phonetic_key("rahul")


def test_non_latin_token_never_gets_empty_key() -> None:
    """Fails if Devanagari tokens all share an empty key and match every contact."""
    assert phonetic_key("राहुल") != phonetic_key("सुरेश")
    assert phonetic_key("राहुल") != ""
