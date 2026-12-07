"""Company identity (spec §7.8): the one normaliser for company names, the index of saved
companies and their confirmed aliases, exact matching, alias suggestions and safety rules,
and near misses for alias questions after a call. `normalise_org_name` is the only
implementation of the company key."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import StrEnum

from receptionist.core.config import PolicyConfig
from receptionist.core.ids import OrgId

__all__ = ["OrgId"]  # defined in core/ids.py (so models can name it); re-exported here

STOPWORDS = frozenset({"of", "the", "and", "&"})
GENERIC_ORG_WORDS = frozenset(
    {
        "bank",
        "services",
        "india",
        "company",
        "co",
        "group",
        "solutions",
        "technologies",
        "enterprises",
        "pvt",
        "private",
        "ltd",
        "limited",
    }
)
LEGAL_SUFFIXES = ("private limited", "pvt ltd", "limited", "ltd", "llp", "inc", "india")
_NOT_LETTER_DIGIT_OR_SPACE = re.compile(r"[^\w\s]|_")


def normalise_org_name(name: str) -> str:
    """The company key: NFKC, casefold, punctuation to spaces, whitespace collapsed, then
    trailing legal suffixes stripped repeatedly (a trailing "india" stays after "of")."""
    folded = unicodedata.normalize("NFKC", name).casefold()
    words = _NOT_LETTER_DIGIT_OR_SPACE.sub(" ", folded).split()
    stripped = True
    while stripped and words:
        stripped = False
        for suffix in LEGAL_SUFFIXES:
            suffix_words = suffix.split()
            if words[-len(suffix_words) :] != suffix_words:
                continue
            if suffix == "india" and len(words) >= 2 and words[-2] == "of":
                continue
            words = words[: -len(suffix_words)]
            stripped = True
            break
    return " ".join(words)


@dataclass(frozen=True)
class Org:
    """A saved company: its name, the aliases the owner confirmed, the variants the owner
    rejected, and whether alias questions may still be asked about it (spec §7.8)."""

    org_id: OrgId
    name: str
    aliases: tuple[str, ...]
    rejected_aliases: tuple[str, ...]
    alias_questions_enabled: bool


@dataclass(frozen=True)
class OrgIndex:
    by_key: Mapping[str, OrgId]
    """`normalise_org_name` of every company name and confirmed alias."""
    orgs: Mapping[OrgId, Org]


def build_org_index(orgs: Iterable[Org]) -> OrgIndex:
    """Index companies by the key of their name and of each confirmed alias. An empty key is
    never indexed; on a key clash the first company (in row order) keeps it."""
    by_key: dict[str, OrgId] = {}
    by_id: dict[OrgId, Org] = {}
    for org in orgs:
        by_id[org.org_id] = org
        for text in (org.name, *org.aliases):
            key = normalise_org_name(text)
            if key:
                by_key.setdefault(key, org.org_id)
    return OrgIndex(by_key, by_id)


def match_org(name: str | None, index: OrgIndex) -> OrgId | None:
    """The saved company whose name or confirmed alias has exactly this key, if any. There is
    no fuzzy matching while a call is being decided (spec §7.8)."""
    if not name:
        return None
    key = normalise_org_name(name)
    return index.by_key.get(key) if key else None


def name_tokens(key: str) -> tuple[str, ...]:
    """The words of a company key, without stopwords."""
    return tuple(word for word in key.split() if word not in STOPWORDS)


def _acronym(key: str) -> str | None:
    tokens = name_tokens(key)
    return "".join(token[0] for token in tokens) if len(tokens) >= 2 else None


def code_alias_suggestions(name: str) -> tuple[str, ...]:
    """Aliases code can suggest when the owner adds a company: the acronym (two or more
    words) and the name without its generic words, when that differs from the name."""
    key = normalise_org_name(name)
    suggestions: list[str] = []
    acronym = _acronym(key)
    if acronym:
        suggestions.append(acronym)
    specific = [token for token in name_tokens(key) if token not in GENERIC_ORG_WORDS]
    if specific and " ".join(specific) != key:
        suggestions.append(" ".join(specific))
    return tuple(dict.fromkeys(suggestions))


class AliasRejection(StrEnum):
    TOO_SHORT = "too_short"
    GENERIC = "generic"
    TAKEN = "taken"
    PREVIOUSLY_REJECTED = "previously_rejected"


_REJECTION_TEXT = {
    AliasRejection.TOO_SHORT: "is too short to be a company alias",
    AliasRejection.GENERIC: "is too generic to be a company alias",
    AliasRejection.TAKEN: "is already a name or alias of another company",
    AliasRejection.PREVIOUSLY_REJECTED: "was rejected for this company before",
}


class AliasRejectedError(ValueError):
    """An alias the safety rules refuse (spec §7.8), in plain language for the owner."""

    def __init__(self, alias: str, reason: AliasRejection) -> None:
        super().__init__(f"{alias!r} {_REJECTION_TEXT[reason]}")
        self.alias = alias
        self.reason = reason


def validate_alias(
    alias: str, org_id: OrgId | None, index: OrgIndex, config: PolicyConfig
) -> AliasRejection | None:
    """Why an alias is unsafe, or None. A missing org_id checks a prospective company."""
    key = normalise_org_name(alias)
    if len(key) < config.alias_min_chars:
        return AliasRejection.TOO_SHORT
    if all(token in GENERIC_ORG_WORDS for token in name_tokens(key)):
        return AliasRejection.GENERIC
    holder = index.by_key.get(key)
    if holder is not None and holder != org_id:
        return AliasRejection.TAKEN
    org = index.orgs.get(org_id) if org_id is not None else None
    if org is not None and key in {normalise_org_name(a) for a in org.rejected_aliases}:
        return AliasRejection.PREVIOUSLY_REJECTED
    return None


_NEAR_MISS_RATIO_MIN = 0.85
_NEAR_MISS_KEY_CHARS_MIN = 5


def _is_near(claimed_key: str, org: Org) -> bool:
    org_key = normalise_org_name(org.name)
    specific = set(name_tokens(claimed_key)) - GENERIC_ORG_WORDS
    if specific and specific < set(name_tokens(org_key)):
        return True
    if claimed_key == _acronym(org_key):
        return True
    return (
        len(claimed_key) >= _NEAR_MISS_KEY_CHARS_MIN
        and len(org_key) >= _NEAR_MISS_KEY_CHARS_MIN
        and SequenceMatcher(None, claimed_key, org_key).ratio() >= _NEAR_MISS_RATIO_MIN
    )


def near_miss(claimed_name: str, index: OrgIndex, candidates: frozenset[OrgId]) -> OrgId | None:
    """The one candidate company the claimed name is close to but doesn't match exactly, for
    an alias question after the call (spec §7.8 narrow learning). None on an exact match, on
    no match, and on a tie between companies. A variant the owner rejected for a company is
    never near it again."""
    key = normalise_org_name(claimed_name)
    if not key or match_org(claimed_name, index) is not None:
        return None
    near = [
        org_id
        for org_id in sorted(candidates)
        if (org := index.orgs.get(org_id)) is not None
        and key not in {normalise_org_name(a) for a in org.rejected_aliases}
        and _is_near(key, org)
    ]
    return near[0] if len(near) == 1 else None
