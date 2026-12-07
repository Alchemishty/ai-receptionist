"""The in-memory name index: the name-token table as the single authority for name identity
(identity design §3.2, spec §7.9).

Built when the directory snapshot loads. Keys are computed here with `name_key`, never read
from stored columns, so a change to the key needs no data migration (review I14). Row types
are core types; the adapters map their rows into them.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import NewType

from receptionist.core.identity.keys import name_key
from receptionist.core.identity.translit import has_devanagari, transliterate_devanagari
from receptionist.core.ids import ContactId
from receptionist.core.models import Contact
from receptionist.core.names import tokenize_name

__all__ = [
    "ContactTokenRow",
    "NameIndex",
    "NameTokenRow",
    "TokenId",
    "build_name_index",
    "keys_of",
    "lookup_token",
    "normalise_form",
    "romanised_keyterm",
]

TokenId = NewType("TokenId", str)
"""The `name_tokens.token` primary key: the normalised (casefolded) token."""


@dataclass(frozen=True)
class NameTokenRow:
    token: TokenId
    devanagari: str | None
    spoken_form: str


@dataclass(frozen=True)
class ContactTokenRow:
    contact_id: ContactId
    position: int
    token: TokenId


@dataclass(frozen=True)
class NameIndex:
    by_form: Mapping[str, frozenset[TokenId]]
    """Each token's own text, its Devanagari form and its spoken form (`normalise_form`)."""
    by_key: Mapping[str, frozenset[TokenId]]
    """The `name_key` of each of those forms; a set, because homophones share a key."""
    contact_tokens: Mapping[ContactId, tuple[TokenId, ...]]
    """Each contact's name tokens in order (`contact_name_tokens`, else its display name)."""
    contact_alias_tokens: Mapping[ContactId, tuple[TokenId, ...]]
    """Tokens of `Contact.aliases`, built in memory."""
    contacts_by_token: Mapping[TokenId, frozenset[ContactId]]
    contacts_by_key: Mapping[str, frozenset[ContactId]]
    """Covers tokens with no `name_tokens` row yet (their own text's key)."""
    keys_by_token: Mapping[TokenId, frozenset[str]]
    """Every token's keys: its own text's key and the keys of its known forms."""


def normalise_form(surface: str) -> str:
    """The lookup form of a surface: NFC, casefolded, inner whitespace collapsed."""
    return " ".join(unicodedata.normalize("NFC", surface).casefold().split())


def _tokens_of(text: str) -> tuple[TokenId, ...]:
    return tuple(TokenId(token) for token in tokenize_name(text).name_tokens)


def build_name_index(
    token_rows: Iterable[NameTokenRow],
    contact_token_rows: Iterable[ContactTokenRow],
    contacts: Sequence[Contact],
) -> NameIndex:
    """Index the token table and every contact's tokens. A contact without token rows (written
    outside the import) is indexed by its display name's tokens. Empty keys are never indexed."""
    by_form: dict[str, set[TokenId]] = {}
    by_key: dict[str, set[TokenId]] = {}
    token_keys: dict[TokenId, set[str]] = {}
    for row in token_rows:
        forms = {row.token, row.spoken_form, *([row.devanagari] if row.devanagari else [])}
        for form in forms:
            normalised = normalise_form(form)
            if not normalised:
                continue  # a blank form would match an empty surface (id-2 review)
            by_form.setdefault(normalised, set()).add(row.token)
            key = name_key(form)
            by_key.setdefault(key, set()).add(row.token)
            token_keys.setdefault(row.token, set()).add(key)

    positioned: dict[ContactId, list[tuple[int, TokenId]]] = {}
    for contact_row in contact_token_rows:
        positioned.setdefault(contact_row.contact_id, []).append(
            (contact_row.position, contact_row.token)
        )
    contact_tokens: dict[ContactId, tuple[TokenId, ...]] = {}
    alias_tokens: dict[ContactId, tuple[TokenId, ...]] = {}
    for contact in contacts:
        rows = positioned.get(contact.contact_id)
        contact_tokens[contact.contact_id] = (
            tuple(token for _, token in sorted(rows)) if rows else _tokens_of(contact.display_name)
        )
        alias_tokens[contact.contact_id] = tuple(
            token for alias in contact.aliases for token in _tokens_of(alias)
        )

    contacts_by_token: dict[TokenId, set[ContactId]] = {}
    contacts_by_key: dict[str, set[ContactId]] = {}
    for contact_id in contact_tokens:
        for token in (*contact_tokens[contact_id], *alias_tokens[contact_id]):
            contacts_by_token.setdefault(token, set()).add(contact_id)
            own_key = name_key(token)
            if own_key:
                token_keys.setdefault(token, set()).add(own_key)
            for key in token_keys.get(token, set()):
                contacts_by_key.setdefault(key, set()).add(contact_id)

    return NameIndex(
        by_form={form: frozenset(ids) for form, ids in by_form.items()},
        by_key={key: frozenset(ids) for key, ids in by_key.items()},
        contact_tokens=contact_tokens,
        contact_alias_tokens=alias_tokens,
        contacts_by_token={t: frozenset(ids) for t, ids in contacts_by_token.items()},
        contacts_by_key={k: frozenset(ids) for k, ids in contacts_by_key.items()},
        keys_by_token={t: frozenset(keys) for t, keys in token_keys.items()},
    )


def keys_of(token: TokenId, index: NameIndex) -> frozenset[str]:
    """A token's keys; a token the index has never seen keys on its own text."""
    known = index.keys_by_token.get(token)
    return known if known is not None else frozenset({name_key(token)})


def lookup_token(surface: str, index: NameIndex) -> tuple[frozenset[TokenId], str]:
    """The token ids a spoken surface names (its exact form first, then its key) and its key."""
    key = name_key(surface)
    ids = index.by_form.get(normalise_form(surface))
    if ids is None:
        ids = index.by_key.get(key, frozenset()) if key else frozenset()
    return ids, key


def romanised_keyterm(term: str, index: NameIndex) -> str:
    """`term` for a speech recogniser's keyterms, in Latin script: each Devanagari word is
    transliterated deterministically ("अंजलि शर्मा" → "anjali sharma").
    Unchanged when any Devanagari word transliterates to empty."""
    words: list[str] = []
    for word in term.split():
        if not has_devanagari(word):
            words.append(word)
            continue
        latin = transliterate_devanagari(word)
        if not latin or has_devanagari(latin):
            return term
        words.append(latin.capitalize())
    return " ".join(words)
