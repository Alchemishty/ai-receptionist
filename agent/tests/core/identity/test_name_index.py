from receptionist.core.identity.keys import name_key
from receptionist.core.identity.name_index import (
    ContactTokenRow,
    NameTokenRow,
    TokenId,
    build_name_index,
    lookup_token,
    romanised_keyterm,
)
from receptionist.core.ids import ContactId
from receptionist.core.models import Contact

RAHUL_ID = ContactId("c-rahul")
BUNTY_ID = ContactId("c-bunty")


def _contact(contact_id: ContactId, display_name: str, aliases: tuple[str, ...] = ()) -> Contact:
    return Contact(contact_id, display_name, aliases, display_name, None, (), False, None)


RAHUL = _contact(RAHUL_ID, "Rahul Sharma")
RAHUL_TOKENS = (
    ContactTokenRow(RAHUL_ID, 0, TokenId("rahul")),
    ContactTokenRow(RAHUL_ID, 1, TokenId("sharma")),
)


def test_devanagari_form_resolves_to_token() -> None:
    """Fails if a caller's Devanagari name doesn't resolve to the saved token's id through its
    stored `devanagari` form, so the name-token table can't drive matching (spec §7.9)."""
    index = build_name_index(
        [NameTokenRow(TokenId("rahul"), "राहुल", "Rahul")], RAHUL_TOKENS, [RAHUL]
    )
    ids, key = lookup_token("राहुल", index)
    assert ids == frozenset({TokenId("rahul")})
    assert key == name_key("राहुल")
    assert index.contacts_by_token[TokenId("rahul")] == frozenset({RAHUL_ID})
    assert index.contact_tokens[RAHUL_ID] == (TokenId("rahul"), TokenId("sharma"))


def test_contact_without_token_row_found_by_key() -> None:
    """Fails if a contact whose transliteration job hasn't run (no `name_tokens` row) can't be
    found by a caller speaking Devanagari: it must match through the key (Review Focus 2)."""
    index = build_name_index([], RAHUL_TOKENS, [RAHUL])
    ids, key = lookup_token("राहुल", index)
    assert ids == frozenset()
    assert index.contacts_by_key[key] == frozenset({RAHUL_ID})


def test_alias_tokens_indexed() -> None:
    """Fails if a contact's alias ("Bunty") isn't indexed, so a caller giving their nickname
    isn't found."""
    bunty = _contact(BUNTY_ID, "Vikram Singh", aliases=("Bunty",))
    rows = (
        ContactTokenRow(BUNTY_ID, 0, TokenId("vikram")),
        ContactTokenRow(BUNTY_ID, 1, TokenId("singh")),
    )
    index = build_name_index([], rows, [bunty])
    assert BUNTY_ID in index.contacts_by_key[name_key("Bunty")]
    assert index.contact_alias_tokens[BUNTY_ID] == (TokenId("bunty"),)
    assert index.contacts_by_token[TokenId("bunty")] == frozenset({BUNTY_ID})


def test_exact_form_wins_over_key() -> None:
    """Fails if lookup prefers the key when the exact form is known, so a homophone token's
    id is returned alongside the one the caller actually said."""
    index = build_name_index(
        [
            NameTokenRow(TokenId("rahul"), "राहुल", "Rahul"),
            NameTokenRow(TokenId("raahul"), None, "Raahul"),
        ],
        RAHUL_TOKENS,
        [RAHUL],
    )
    assert lookup_token("Raahul", index)[0] == frozenset({TokenId("raahul")})
    assert index.by_key[name_key("rahul")] == frozenset({TokenId("rahul"), TokenId("raahul")})


def test_contact_without_contact_token_rows_uses_display_name() -> None:
    """Fails if a contact with no `contact_name_tokens` rows (written outside the import) is
    invisible to name search, so a known caller is screened as a stranger."""
    index = build_name_index([], [], [RAHUL])
    assert index.contact_tokens[RAHUL_ID] == (TokenId("rahul"), TokenId("sharma"))
    assert RAHUL_ID in index.contacts_by_key[name_key("Rahul")]


def test_empty_key_never_indexed() -> None:
    """Fails if an empty form (a blank spoken form) is indexed under the empty key, which would
    match every other empty-keyed surface."""
    index = build_name_index([NameTokenRow(TokenId("x"), None, "")], [], [])
    assert "" not in index.by_key
    assert "" not in index.by_form
    assert "" not in index.contacts_by_key
    assert lookup_token("", index)[0] == frozenset()


ANJALI_ROWS = [
    NameTokenRow(TokenId("अंजलि"), "अंजलि", "Anjali"),
    NameTokenRow(TokenId("शर्मा"), "शर्मा", "Sharma"),
]


def test_romanised_keyterm_transliterates_devanagari() -> None:
    """Fails if a Devanagari-only contact name ("अंजलि शर्मा") isn't transliterated
    deterministically for speech recognition keyterms; or if a Latin-script term is changed."""
    index = build_name_index(ANJALI_ROWS, [], [])
    assert romanised_keyterm("अंजलि शर्मा", index) == "Anjali Sharma"
    assert romanised_keyterm("Dr. शर्मा", index) == "Dr. Sharma"
    assert romanised_keyterm("Rahul Sharma", index) == "Rahul Sharma"


def test_romanised_keyterm_unchanged_for_unmapped_characters() -> None:
    """Fails if a Devanagari term with unmapped characters (transliterating to empty) is
    half-romanised: it must come back unchanged so the voice side drops it."""
    index = build_name_index([], [], [])
    assert romanised_keyterm("ॐ", index) == "ॐ"
