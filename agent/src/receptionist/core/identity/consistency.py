"""The consistency check: is the caller still telling the same story? (identity design §3.6)

Only a difference that perception can't explain is a change. A difference our side might have
caused (script, spelling, a mishearing) is either the same name (`same_name`), or one to
confirm back once (`confusable`) instead of flagging. Pure; the phase calls it after resolving
any open confirmation (design §3.5).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from receptionist.core.config import PolicyConfig
from receptionist.core.identity.canonical import CanonicalClaim, CanonicalName, NameToken, OrgRef
from receptionist.core.identity.keys import consonant_skeleton, name_key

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
_ORG_STOPWORDS = frozenset({"of", "the", "and", "&"})
_SAME_SOUND = str.maketrans("m", "n")  # nasals: the classic mishearing (Amit / Anil)


class ConfirmField(StrEnum):
    NAME = "name"
    ORG = "org"


class PairResolution(StrEnum):
    """How a confirmed pair was settled (design §3.7)."""

    HEARD = "heard"  # "yes": the newer mention
    EARLIER = "earlier"  # "no" without a name
    OTHER = "other"  # "no, it's Rahul": the name given
    UNANSWERED = "unanswered"  # made, then not answered: the newer mention, unconfirmed


type PairKey = tuple[str, str]  # (earlier key, heard key)


@dataclass(frozen=True)
class NameConfirmations:
    """Settled pairs, and how many confirmations were made this call."""

    resolved: Mapping[PairKey, tuple[PairResolution, str]] = field(default_factory=dict)
    asked: int = 0


@dataclass(frozen=True)
class Consistent:
    accepted_name: CanonicalName | None
    accepted_org: OrgRef | None
    unconfirmed: bool  # a confusable pair left unsettled (cap reached, or unanswered)


@dataclass(frozen=True)
class NeedsConfirmation:
    field: ConfirmField
    heard: CanonicalName | OrgRef
    earlier: CanonicalName | OrgRef

    @property
    def pair(self) -> PairKey:
        """The key this confirmation is settled under in `NameConfirmations.resolved`."""
        return (_pair_key(self.earlier), _pair_key(self.heard))


@dataclass(frozen=True)
class Changed:
    field: ConfirmField


type Consistency = Consistent | NeedsConfirmation | Changed

NOTHING_SAID = Consistent(None, None, unconfirmed=False)


# --- Names ------------------------------------------------------------------------------


def _tokens_match(a: NameToken, b: NameToken) -> bool:
    return bool(a.ids & b.ids) or a.key == b.key


def same_name(a: CanonicalName, b: CanonicalName) -> bool:
    """Every token of the shorter name shares an id or key with a token of the longer, in
    order: "Rahul" and "Rahul Sharma" are the same; script and spelling never differ."""
    shorter, longer = sorted((a.tokens, b.tokens), key=len)
    position = 0
    for token in shorter:
        while position < len(longer) and not _tokens_match(token, longer[position]):
            position += 1
        if position == len(longer):
            return False
        position += 1
    return True


def _distance(a: str, b: str) -> int:
    """Levenshtein distance, with "m" and "n" counted as one sound."""
    a, b = a.translate(_SAME_SOUND), b.translate(_SAME_SOUND)
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            current.append(
                min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b))
            )
        previous = current
    return previous[-1]


def confusable_keys(a: str, b: str, config: PolicyConfig) -> bool:
    """Two keys that could be one mishearing: their consonant skeletons start with the same
    letter and are at most `name_confusion_max_distance` edits apart (review I9)."""
    skeleton_a, skeleton_b = consonant_skeleton(a), consonant_skeleton(b)
    if not skeleton_a or not skeleton_b or skeleton_a[0] != skeleton_b[0]:
        return False
    return _distance(skeleton_a, skeleton_b) <= config.name_confusion_max_distance


def confusable(a: CanonicalName, b: CanonicalName, config: PolicyConfig) -> bool:
    """The first names could be one mishearing (Rahul / Rohit)."""
    return confusable_keys(a.tokens[0].key, b.tokens[0].key, config)


# --- Companies --------------------------------------------------------------------------


def _org_words(org: OrgRef) -> tuple[str, ...]:
    return tuple(w for w in org.key.split() if w not in _ORG_STOPWORDS)


def _distinctive(org: OrgRef) -> tuple[str, ...]:
    return tuple(w for w in _org_words(org) if w not in GENERIC_ORG_WORDS)


def same_org(a: OrgRef, b: OrgRef) -> bool:
    """The same saved company, the same key, or one key's distinctive words a subset of the
    other's ("HDFC" / "HDFC Bank"). Generic words alone ("Bank") never match another key."""
    if a.org_id is not None and a.org_id == b.org_id:
        return True
    if a.key == b.key:
        return True
    words_a, words_b = set(_distinctive(a)), set(_distinctive(b))
    if not words_a or not words_b:
        return False
    return words_a <= words_b or words_b <= words_a


def confusable_org(a: OrgRef, b: OrgRef, config: PolicyConfig) -> bool:
    """The first distinctive words could be one mishearing (Acme / Akme)."""
    words_a, words_b = _distinctive(a), _distinctive(b)
    if not words_a or not words_b:
        return False
    return confusable_keys(name_key(words_a[0]), name_key(words_b[0]), config)


# --- The fold ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Rules[M: CanonicalName | OrgRef]:
    field: ConfirmField
    same: Callable[[M, M], bool]
    confusable: Callable[[M, M, PolicyConfig], bool]
    fuller: Callable[[M, M], M]
    key: Callable[[M], str]


@dataclass(frozen=True)
class _Folded[M: CanonicalName | OrgRef]:
    accepted: M | None
    unconfirmed: bool
    outcome: NeedsConfirmation | Changed | None


def _name_key(name: CanonicalName) -> str:
    return name.tokens[0].key


def _org_key(org: OrgRef) -> str:
    return org.key


def _fuller_name(a: CanonicalName, b: CanonicalName) -> CanonicalName:
    return b if len(b.tokens) > len(a.tokens) else a


def _fuller_org(a: OrgRef, b: OrgRef) -> OrgRef:
    if a.org_id is None and b.org_id is not None:
        return b
    return b if len(_org_words(b)) > len(_org_words(a)) else a


_NAME_RULES = _Rules(ConfirmField.NAME, same_name, confusable, _fuller_name, _name_key)
_ORG_RULES = _Rules(ConfirmField.ORG, same_org, confusable_org, _fuller_org, _org_key)


def _pair_key(mention: CanonicalName | OrgRef) -> str:
    return mention.key if isinstance(mention, OrgRef) else _name_key(mention)


def _fold[M: CanonicalName | OrgRef](
    mentions: Sequence[M],
    rules: _Rules[M],
    confirmations: NameConfirmations,
    config: PolicyConfig,
) -> _Folded[M]:
    """Fold the mentions against the accepted one (design §3.6). Stops at the first mention
    that needs a confirmation or is a change."""
    accepted: M | None = None
    unconfirmed = False
    for mention in mentions:
        if accepted is None:
            accepted = mention
        elif rules.same(accepted, mention):
            accepted = rules.fuller(accepted, mention)
        elif not rules.confusable(accepted, mention, config):
            return _Folded(accepted, unconfirmed, Changed(rules.field))
        elif settled := confirmations.resolved.get((rules.key(accepted), rules.key(mention))):
            resolution, accepted_key = settled
            match resolution:
                case PairResolution.HEARD:
                    accepted = mention
                case PairResolution.UNANSWERED:
                    accepted, unconfirmed = mention, True
                case PairResolution.EARLIER:
                    pass
                case PairResolution.OTHER:
                    # The name given with "no": the newest mention with its key, which may
                    # be a third name (D2). Matching by mention, not key, keeps a surname-
                    # only pair (both keyed "rahul") on the right one (id-4 review M3).
                    given = (m for m in reversed(mentions) if rules.key(m) == accepted_key)
                    accepted = next(given, accepted)
        elif confirmations.asked < config.max_confirmations_per_call:
            needs = NeedsConfirmation(rules.field, heard=mention, earlier=accepted)
            return _Folded(accepted, unconfirmed, needs)
        else:
            unconfirmed = True  # the per-call cap is reached: the accepted mention stays
    return _Folded(accepted, unconfirmed, None)


def spoken_of(mention: CanonicalName | OrgRef) -> str:
    """How a confirmation says the mention: exactly as the caller was heard, never a saved
    form, which could hint that a contact by that name exists (owner, 2026-11-15)."""
    if isinstance(mention, OrgRef):
        return mention.surface
    return " ".join(token.surface for token in mention.tokens)


def check_consistency(
    history: Sequence[CanonicalClaim], confirmations: NameConfirmations, config: PolicyConfig
) -> Consistency:
    """The fold over the call's claims (design §3.6). Turns without a name (or company) are
    skipped. A change outranks a confirmation; names are checked before companies."""
    names = _fold(
        [n for c in history if (n := _full_name(c)) is not None], _NAME_RULES, confirmations, config
    )
    orgs = _fold([c.org for c in history if c.org is not None], _ORG_RULES, confirmations, config)
    outcomes = (names.outcome, orgs.outcome)
    changed = next((o for o in outcomes if isinstance(o, Changed)), None)
    if changed is not None:
        return changed
    needs = next((o for o in outcomes if isinstance(o, NeedsConfirmation)), None)
    if needs is not None:
        return needs
    return Consistent(names.accepted, orgs.accepted, names.unconfirmed or orgs.unconfirmed)


def _full_name(claim: CanonicalClaim) -> CanonicalName | None:
    """The name with its surname, as one mention."""
    if claim.name is None:
        return None
    surname = claim.surname.tokens if claim.surname else ()
    return CanonicalName((*claim.name.tokens, *surname))
