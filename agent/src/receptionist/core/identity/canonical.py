"""Claims canonicalised once, straight after extraction (screener step ①½; identity design
§3.3). Scoring, risk, consistency, the policy and the handoff card take `CanonicalClaim`;
its `raw` claims are for display only (the transcript, quoted text, post-call input)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from receptionist.core.identity.name_index import NameIndex, TokenId, lookup_token
from receptionist.core.ids import ContactId
from receptionist.core.models import Claims, PurposeCategory, RestrictedRequest
from receptionist.core.names import surface_name_tokens
from receptionist.core.orgs import OrgId, OrgIndex, match_org, normalise_org_name
from receptionist.core.rule_words import word_text
from receptionist.core.triage.types import CompanyCategory, EmergencySeverity, Urgency

RELATIONSHIP_GROUPS: dict[str, str] = {
    **dict.fromkeys(
        (
            "uncle",
            "aunty",
            "aunt",
            "mom",
            "mother",
            "dad",
            "father",
            "brother",
            "sister",
            "cousin",
            "family",
            # How Indian phonebooks name family (owner, 2026-11-18: saved names carry the
            # real context, e.g. "Aai", "Sayali Tai", "Nikhil Jiju").
            "aai",
            "aaji",
            "aji",
            "baba",
            "papa",
            "mummy",
            "mumma",
            "maa",
            "mavshi",
            "mausi",
            "mama",
            "mami",
            "kaka",
            "kaku",
            "chacha",
            "chachi",
            "tai",
            "didi",
            "dada",
            "dadi",
            "nana",
            "nani",
            "bhaiya",
            "bhai",
            "jiju",
            "vahini",
            "bhabhi",
            "आजी",
            "बाबा",
            "मावशी",
        ),
        "family",
    ),
    **dict.fromkeys(("friend", "college", "school", "classmate", "flatmate"), "friend"),
    **dict.fromkeys(
        ("colleague", "office", "boss", "client", "work", "manager", "reception"), "work"
    ),
}
CONTEXT_LABELS = frozenset(
    {
        *RELATIONSHIP_GROUPS,
        "delivery",
        "society",
        "security",
        "landlord",
        "maid",
        "cook",
        "driver",
        "plumber",
        "electrician",
        "doctor",
        "clinic",
        "dentist",
        "gym",
        "coach",
        "agent",
        "bank",
    }
)
"""Words in a saved contact's name that say who they are. A match is an inferred label,
never an owner-provided fact."""
_STOPWORDS = frozenset({"the", "and", "from", "his", "her", "my", "a", "an", "of"})


class NameConfirmation(StrEnum):
    """The caller's answer to a pending "Sorry, was that Rohit?" (design §3.7)."""

    YES = "yes"
    NO = "no"
    NONE = "none"


@dataclass(frozen=True)
class NameToken:
    surface: str  # as heard, case kept
    ids: frozenset[TokenId]  # empty for a token the name table doesn't know
    key: str  # always set (`name_key`)


@dataclass(frozen=True)
class CanonicalName:
    tokens: tuple[NameToken, ...]


@dataclass(frozen=True)
class OrgRef:
    org_id: OrgId | None  # set when the claim matches a saved company exactly
    key: str  # `normalise_org_name`
    surface: str  # the company as said (whitespace collapsed)


@dataclass(frozen=True)
class Intent:
    purpose: PurposeCategory
    purpose_summary: str
    purpose_confidence: float
    requests: frozenset[RestrictedRequest]
    mentions_emergency: bool
    callback_digits: str | None
    language: str
    urgency: Urgency = Urgency.NONE
    needs_owner: bool = False
    is_closing_acknowledgement: bool = False  # of the latest turn (extract_claims_v4)
    emergency_severity: EmergencySeverity = EmergencySeverity.NONE
    has_concrete_reason: bool = False
    sales_pitch: bool = False
    abuse_or_threat_only: bool = False
    identity_refused: bool = False
    reason_refused: bool = False
    company_category: CompanyCategory | None = None
    requested_person: str | None = None  # extract_claims_v8 (see `Claims`)
    requested_person_known: bool = False
    asked_to_be_connected: bool = False  # extract_claims_v9
    declined_message: bool = False
    wants_callback: bool = False
    caller_said_goodbye: bool = False
    request_resolved: bool = False  # explicit completion, not an intention or acknowledgement
    message_requested: bool = False  # explicit request to relay, not an ordinary question
    delivery_dropoff_requested: bool = False


@dataclass(frozen=True)
class CanonicalClaim:
    name: CanonicalName | None
    surname: CanonicalName | None
    org: OrgRef | None
    relationship_group: str | None
    context_words: frozenset[str]
    intent: Intent
    name_confirmation: NameConfirmation
    raw: Claims


def words(text: str | None) -> frozenset[str]:
    """The meaningful words of a free-text field: longer than two letters, no stopwords."""
    if not text:
        return frozenset()
    return frozenset(w for w in text.casefold().split() if len(w) > 2 and w not in _STOPWORDS)


def inferred_labels(texts: Iterable[str]) -> frozenset[str]:
    """The label words in a saved contact's names ("Rahul Office" → {"office"}): exact,
    casefolded whole words from `CONTEXT_LABELS`, no synonyms."""
    return frozenset(w for text in texts for w in word_text(text).split() if w in CONTEXT_LABELS)


def relationship_group(text: str | None) -> str | None:
    """family, friend or work, from the first relationship word in `text`."""
    for word in sorted(words(text)):
        if word in RELATIONSHIP_GROUPS:
            return RELATIONSHIP_GROUPS[word]
    return None


def _canonical_name(text: str | None, names: NameIndex) -> CanonicalName | None:
    if not text:
        return None
    tokens = []
    for surface in surface_name_tokens(text):
        ids, key = lookup_token(surface, names)
        tokens.append(NameToken(surface, ids, key))
    return CanonicalName(tuple(tokens)) if tokens else None


def _org_ref(org_name: str | None, orgs: OrgIndex) -> OrgRef | None:
    if not org_name:
        return None
    key = normalise_org_name(org_name)
    if not key:
        return None
    return OrgRef(match_org(org_name, orgs), key, " ".join(org_name.split()))


def canonicalise(
    claims: Claims,
    names: NameIndex,
    orgs: OrgIndex,
    name_confirmation: NameConfirmation = NameConfirmation.NONE,
) -> CanonicalClaim:
    """Resolve the extracted claims against the name and company indexes. Pure."""
    context = words(claims.relationship).union(*(words(d) for d in claims.context_details))
    return CanonicalClaim(
        name=_canonical_name(claims.name, names),
        surname=_canonical_name(claims.surname, names),
        org=_org_ref(claims.org_name, orgs),
        relationship_group=relationship_group(claims.relationship),
        context_words=context,
        intent=Intent(
            claims.purpose,
            claims.purpose_summary,
            claims.purpose_confidence,
            claims.requests,
            claims.mentions_emergency,
            claims.callback_digits,
            claims.language,
            claims.urgency,
            claims.needs_owner,
            claims.is_closing_acknowledgement,
            claims.emergency_severity,
            claims.has_concrete_reason,
            claims.sales_pitch,
            claims.abuse_or_threat_only,
            claims.identity_refused,
            claims.reason_refused,
            claims.company_category,
            claims.requested_person,
            claims.requested_person_known,
            claims.asked_to_be_connected,
            claims.declined_message,
            claims.wants_callback,
            claims.caller_said_goodbye,
            claims.request_resolved,
            claims.message_requested,
            claims.delivery_dropoff_requested,
        ),
        name_confirmation=name_confirmation,
        raw=claims,
    )


def _claimed_tokens(*parts: CanonicalName | None) -> Iterable[NameToken]:
    return (token for part in parts if part is not None for token in part.tokens)


def find_candidates(
    name: CanonicalName | None,
    surname: CanonicalName | None,
    names: NameIndex,
    limit: int,
) -> tuple[ContactId, ...]:
    """Contacts sharing a token id or key with the claimed name or surname, ranked by how
    many claimed tokens they share, then by `contact_id`. Synchronous (design §3.4)."""
    overlap: Counter[ContactId] = Counter()
    for token in _claimed_tokens(name, surname):
        matched: set[ContactId] = set(names.contacts_by_key.get(token.key, frozenset()))
        for token_id in token.ids:
            matched |= names.contacts_by_token.get(token_id, frozenset())
        overlap.update(matched)
    ranked = sorted(overlap, key=lambda contact_id: (-overlap[contact_id], contact_id))
    return tuple(ranked[:limit])
