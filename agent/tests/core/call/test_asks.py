from receptionist.core.call.asks import AskCounts, ask_counts
from receptionist.core.call.state import Ask, AskStatus
from receptionist.core.directive import Goal


def test_ask_counts_by_kind() -> None:
    """Fails if made and unheard asks aren't counted per kind (purpose, identity) from the
    ledger, or a name confirmation is counted (spec §7.5 ask ledger)."""
    asks = (
        Ask(Goal.LEARN_PURPOSE, "u1", AskStatus.UNANSWERED, 0, delivered=True),
        Ask(Goal.LEARN_PURPOSE, "u2", AskStatus.NOT_MADE, 1),
        Ask(Goal.DISAMBIGUATE_IDENTITY, "u3", AskStatus.ANSWERED, 2, delivered=True),
        Ask(Goal.LEARN_IDENTITY, "u4", AskStatus.NOT_MADE, 3),
        Ask(Goal.CONFIRM_NAME, "u6", AskStatus.ANSWERED, 5, delivered=True),
    )
    assert ask_counts(asks) == AskCounts(
        purpose_made=1, identity_made=1, purpose_unheard=1, identity_unheard=1
    )
    assert ask_counts(()) == AskCounts(0, 0, 0, 0)


def test_question_still_playing_counts_toward_its_limit() -> None:
    """Fails if a question that is still playing doesn't count toward its limit, so another
    decision or reply can ask the same kind again and the caller hears three identity
    questions (tr-8 review: `limits_count_made_asks` at 3000 examples)."""
    asks = (
        Ask(Goal.LEARN_IDENTITY, "u1", AskStatus.UNANSWERED, 0, delivered=True),
        Ask(Goal.DISAMBIGUATE_IDENTITY, "u2", AskStatus.PENDING, 1),
        Ask(Goal.LEARN_PURPOSE, "u3", AskStatus.PENDING, 1),
    )
    assert ask_counts(asks) == AskCounts(
        purpose_made=1, identity_made=2, purpose_unheard=0, identity_unheard=0
    )
