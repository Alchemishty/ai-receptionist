import pytest

from receptionist.core.identity.keys import consonant_skeleton, name_key
from receptionist.core.identity.translit import has_devanagari, transliterate_devanagari


@pytest.mark.parametrize(
    ("devanagari", "romanised"),
    [
        ("राहुल", "Rahul"),
        ("राहुल", "Raahul"),
        ("शर्मा", "Sharma"),
        ("प्रिया", "Priya"),
        ("अमित", "Amit"),
        ("लक्ष्मी", "Lakshmi"),
        ("सुनीता", "Sunita"),
        ("संजय", "Sanjay"),
        ("मोहन", "Mohan"),
        ("किरण", "Kiran"),
        ("सुरेश", "Suresh"),
        ("अनिल", "Anil"),
        ("कमला", "Kamla"),
        ("कमला", "Kamala"),
        ("ऐश्वर्या", "Aishwarya"),
        ("गौरव", "Gaurav"),
        ("ज्ञान", "Gyan"),
    ],
)
def test_name_key_matches_across_scripts(devanagari: str, romanised: str) -> None:
    """Fails if a name spoken in Devanagari can't match the same name saved in Latin script,
    so a caller is treated as a stranger (or a changed story) because of our STT's script."""
    assert name_key(devanagari) == name_key(romanised)


@pytest.mark.parametrize(
    ("a", "b"), [("Rahul", "Rohit"), ("Rahul", "Rohan"), ("Amit", "Ankit"), ("Sunil", "Sunita")]
)
def test_name_key_separates_different_names(a: str, b: str) -> None:
    """Fails if the key folds so aggressively that different people share one name key."""
    assert name_key(a) != name_key(b)


def test_nukta_folds_precomposed_and_decomposed() -> None:
    """Fails if a nukta letter (precomposed U+095B or ज + U+093C) reads as a different name
    from its base letter, so the same caller gets two keys depending on the STT's encoding."""
    precomposed = "ज़ोया"
    decomposed = "ज़ोया"
    plain = "जोया"
    assert transliterate_devanagari(precomposed) == transliterate_devanagari(plain)
    assert transliterate_devanagari(decomposed) == transliterate_devanagari(plain)
    assert name_key(precomposed) == name_key(decomposed) == name_key(plain)


def test_skeletons() -> None:
    """Fails if the consonant skeleton (used to judge a possible mishearing) drops the first
    letter or keeps vowels."""
    assert consonant_skeleton(name_key("Rahul")) == "rhl"
    assert consonant_skeleton(name_key("Rohit")) == "rht"
    assert consonant_skeleton(name_key("Amit")) == "amt"


def test_skeleton_counts_y_as_consonant() -> None:
    """Fails if "y" is dropped from the skeleton, so Sanjay and Sanjiv look further apart."""
    assert consonant_skeleton(name_key("Sanjay")) == "snjy"
    assert consonant_skeleton(name_key("Sanjiv")) == "snjv"


def test_transliteration_keeps_inherent_vowel() -> None:
    """Fails if schwa deletion creeps in (review I8): संजय would read "sanjy" and lose Sanjay."""
    assert transliterate_devanagari("संजय") == "sanjaya"
    assert transliterate_devanagari("मोहन") == "mohana"


def test_transliteration_marks() -> None:
    """Fails if the anusvara, visarga, diphthongs or the ज्ञ conjunct are mapped wrongly."""
    assert transliterate_devanagari("गौरव") == "gaurava"
    assert transliterate_devanagari("ऐश्वर्या") == "aishvarya"
    assert transliterate_devanagari("ज्ञान") == "gyana"
    assert transliterate_devanagari("दुःख") == "duhkha"
    assert transliterate_devanagari("चाँद") == "chanda"


def test_mixed_script_text_keeps_latin() -> None:
    """Fails if Latin text next to Devanagari is dropped or altered by transliteration."""
    assert transliterate_devanagari("राहुल Sharma") == "rahula Sharma"


def test_has_devanagari() -> None:
    """Fails if the script check misses Devanagari or reports it in Latin text."""
    assert has_devanagari("राहुल")
    assert has_devanagari("Rahul शर्मा")
    assert not has_devanagari("Rahul Sharma")


def test_medial_a_fold_merges_kamala_kamla() -> None:
    """Fails if the medial-"a" fold doesn't apply, so Kamala and Kamla stay different keys."""
    assert name_key("Kamala") == name_key("Kamla") == "kaml"


def test_name_key_of_other_script_is_never_empty() -> None:
    """Fails if a token in another script gets an empty key and so matches every token."""
    assert name_key("ராகுல்") != ""


def test_unmapped_devanagari_key_never_empty() -> None:
    """Fails if a token made only of unmapped Devanagari ("ॐ") gets an empty key, which would
    match every other such token (id-1 review)."""
    assert name_key("ॐ") == "ॐ"
