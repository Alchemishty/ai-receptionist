import pytest

from receptionist.core.ids import RuleId
from receptionist.core.models import Rule, RuleAction, RuleScope, RuleStatus


def _rule(scope: RuleScope, target: str) -> Rule:
    return Rule(
        RuleId("r"), scope, target, RuleAction.DECLINE, "", RuleStatus.ACTIVE, "owner", None
    )


@pytest.mark.parametrize("target", ["", "   "])
def test_every_rule_needs_a_target(target: str) -> None:
    """Fails if a rule can exist without one target: there is no global fallback (owner,
    2026-11-18)."""
    for scope in RuleScope:
        with pytest.raises(ValueError, match="target"):
            _rule(scope, target)


def test_number_target_must_be_exact_e164() -> None:
    """Fails if a number rule stores a local or formatted number that lookups (by E.164)
    would never find."""
    assert _rule(RuleScope.NUMBER, "+919820041736").target == "+919820041736"
    for local in ("09820041736", "+91 98200 41736", "not a number"):
        with pytest.raises(ValueError, match=r"E\.164"):
            _rule(RuleScope.NUMBER, local)


def test_word_target_is_normalised_to_whole_words() -> None:
    """Fails if a word target keeps case or punctuation (so it's stored differently from
    what it matches), or loses Devanagari vowel signs."""
    assert _rule(RuleScope.WORD, " Society   Office! ").target == "society office"
    assert _rule(RuleScope.WORD, "कूरियर डिलीवरी").target == "कूरियर डिलीवरी"
    with pytest.raises(ValueError, match="no word"):
        _rule(RuleScope.WORD, "?!")
