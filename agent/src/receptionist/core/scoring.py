"""Score contacts against a caller's canonical claim by token overlap (identity design §3.4).
Pure; no I/O."""

from __future__ import annotations

from collections.abc import Sequence

from receptionist.core.config import PolicyConfig
from receptionist.core.identity.canonical import (
    CanonicalClaim,
    NameToken,
    inferred_labels,
    relationship_group,
    words,
)
from receptionist.core.identity.name_index import NameIndex, TokenId, keys_of
from receptionist.core.models import (
    Candidate,
    Contact,
    IdentityRecord,
    IdentityStatus,
    Verification,
)

NAME_MATCH_SCORE = 0.5
SURNAME_MATCH_SCORE = 0.3
SURNAME_MISMATCH_PENALTY = 0.3
CONTEXT_MATCH_SCORE = 0.2


def _shares(claimed: NameToken, tokens: Sequence[TokenId], names: NameIndex) -> bool:
    """Whether a claimed token shares an id or a key with any of these contact tokens."""
    return any(t in claimed.ids or claimed.key in keys_of(t, names) for t in tokens)


def _split(claim: CanonicalClaim) -> tuple[NameToken | None, tuple[NameToken, ...]]:
    """The claimed first name, and the surname tokens: the surname field, else the name's
    later tokens."""
    if claim.name is None:
        surname = claim.surname.tokens if claim.surname else ()
        return None, surname
    first, *rest = claim.name.tokens
    surname = claim.surname.tokens if claim.surname else tuple(rest)
    return first, surname


def _score_one(claim: CanonicalClaim, contact: Contact, names: NameIndex) -> Candidate:
    first_name, surname = _split(claim)
    tokens = names.contact_tokens.get(contact.contact_id, ())
    aliases = names.contact_alias_tokens.get(contact.contact_id, ())
    score, evidence = 0.0, []
    if first_name and _shares(first_name, (*tokens[:1], *aliases), names):
        score += NAME_MATCH_SCORE
        evidence.append("first name")
    if surname:
        # Later display-name tokens, or any alias token (a contact saved by nickname).
        if any(_shares(token, (*tokens[1:], *aliases), names) for token in surname):
            score += SURNAME_MATCH_SCORE
            evidence.append("surname")
        else:
            score -= SURNAME_MISMATCH_PENALTY
            evidence.append("surname mismatch")
    # Owner-provided facts first; label words in the saved name are inferred, and say so.
    owner_words = words(contact.relationship).union(
        *(words(t) for t in contact.tags), words(contact.notes)
    )
    shared_words = claim.context_words & owner_words
    inferred = claim.context_words & inferred_labels((contact.display_name, *contact.aliases))
    inferred -= shared_words
    if shared_words or inferred:
        score += CONTEXT_MATCH_SCORE
    if shared_words:
        evidence.append("context: " + ", ".join(sorted(shared_words)))
    if inferred:
        evidence.append("context inferred from saved name: " + ", ".join(sorted(inferred)))
    contact_group = relationship_group(contact.relationship)
    claimed_group = claim.relationship_group
    if claimed_group and contact_group and claimed_group != contact_group:
        evidence.append(f"contradiction: claimed {claimed_group}, contact is {contact_group}")
    return Candidate(contact, max(0.0, min(1.0, score)), tuple(evidence))


def _status(candidates: Sequence[Candidate], config: PolicyConfig) -> IdentityStatus:
    if not candidates or candidates[0].score < config.candidate_min:
        return IdentityStatus.NONE
    top = candidates[0]
    if any(e.startswith("contradiction") for e in top.evidence):
        return IdentityStatus.CONTRADICTED
    second_score = candidates[1].score if len(candidates) > 1 else 0.0
    if (
        top.score >= config.strong_match_min
        and top.score - second_score >= config.strong_margin_min
    ):
        return IdentityStatus.SINGLE_STRONG
    if sum(1 for c in candidates if c.score >= config.candidate_min) >= 2:
        return IdentityStatus.AMBIGUOUS
    return IdentityStatus.UNRESOLVED


def score_candidates(
    claim: CanonicalClaim,
    candidates: Sequence[Contact],
    names: NameIndex,
    config: PolicyConfig,
) -> IdentityRecord:
    """Rank contacts against the claim and classify how resolved the identity is."""
    scored = sorted((_score_one(claim, c, names) for c in candidates), key=lambda c: -c.score)
    ranked = tuple(c for c in scored if c.score > 0)
    verification = Verification.CLAIMED_UNVERIFIED if claim.name else Verification.ANONYMOUS
    return IdentityRecord(_status(ranked, config), verification, ranked, 0)
