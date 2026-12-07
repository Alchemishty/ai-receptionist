"""A Message call with nothing worth passing on (owner, 2026-11-19), from the 2026-11-18
"Gabbar Singh" call: a named unknown caller who only asked "how is your day". The policy
offered to take a message eight times, asking for name, purpose and a callback number it
already had, and never ended the call."""

from dataclasses import replace

from receptionist.core.call.asks import AskCounts, ask_counts
from receptionist.core.call.state import Ask, AskStatus
from receptionist.core.directive import Commitment, Goal, Question
from receptionist.core.models import PurposeCategory, Resolution
from receptionist.core.policy import decide
from receptionist.core.policy_input import EndCallAction, PolicyInput, SaveMessageAction
from receptionist.core.triage.types import Route
from tests.core.factories import CONFIG, claims
from tests.core.test_policy import policy_input

SMALL_TALK = claims(
    name="गब्बर",
    surname="सिंह",
    purpose=PurposeCategory.UNKNOWN,
    purpose_confidence=0.2,
    purpose_summary="Asked how the day is going; no reason for the call given.",
    has_concrete_reason=False,
)
PURPOSE_ASKED = AskCounts(purpose_made=2, identity_made=0, purpose_unheard=0, identity_unheard=0)


def _message_call(**overrides: object) -> PolicyInput:
    """The call after the bounded purpose asks, with Message already selected."""
    overrides.setdefault("claims", SMALL_TALK)
    overrides.setdefault("asks", PURPOSE_ASKED)
    return policy_input(outcome=Route.MESSAGE, outcome_claim=SMALL_TALK, **overrides)


def _ends(decision: object) -> list[EndCallAction]:
    return [a for a in decision.actions if isinstance(a, EndCallAction)]  # type: ignore[attr-defined]  # a PolicyDecision


def _saves(decision: object) -> list[SaveMessageAction]:
    return [a for a in decision.actions if isinstance(a, SaveMessageAction)]  # type: ignore[attr-defined]  # a PolicyDecision


def test_reply_to_a_heard_offer_without_a_purpose_ends_the_call() -> None:
    """Fails if, after the caller heard the message offer and still gave no confident purpose,
    the policy offers to take a message again (the real call looped on take_message from
    turn 5 until the caller said bye), or saves a message there was no reason for."""
    asks = replace(PURPOSE_ASKED, message_offers_heard=1)
    decision = decide(_message_call(asks=asks), CONFIG)
    assert decision.directive.goal is Goal.NO_MESSAGE_CLOSE
    assert _ends(decision) == [EndCallAction(Resolution.RESOLVED)]
    assert _saves(decision) == []


def test_no_message_close_thanks_and_promises_nothing() -> None:
    """Fails if the closing line may promise to pass a message on when none was saved (the
    real call said "मैं आपका संदेश आदित्य को दे दूंगा" twice with nothing saved), or isn't the
    owner's "thank you for calling, goodbye"."""
    asks = replace(PURPOSE_ASKED, message_offers_heard=1)
    directive = decide(_message_call(asks=asks), CONFIG).directive
    assert "thank you for calling, goodbye" in directive.say_hint
    assert Commitment.PASS_MESSAGE_ON not in directive.allowed_commitments
    assert directive.questions == frozenset()
    assert directive.offers == frozenset()


def test_refused_reason_ends_without_offering_a_message() -> None:
    """Fails if a caller who explicitly refused to say why they called is offered a message
    anyway, keeping a call with nothing to pass on open."""
    refused = replace(SMALL_TALK, intent=replace(SMALL_TALK.intent, reason_refused=True))
    decision = decide(_message_call(claims=refused, asks=PURPOSE_ASKED), CONFIG)
    assert decision.directive.goal is Goal.NO_MESSAGE_CLOSE
    assert _ends(decision) == [EndCallAction(Resolution.RESOLVED)]


def test_first_offer_is_made_before_giving_up() -> None:
    """Fails if Message ends the call before the caller has heard one offer to take a
    message (the caller gets one chance to say what to pass on)."""
    decision = decide(_message_call(), CONFIG)
    assert decision.directive.goal is Goal.TAKE_MESSAGE
    assert _ends(decision) == []


def test_unheard_offers_are_bounded() -> None:
    """Fails if offers the caller keeps talking over are repeated without limit."""
    asks = replace(PURPOSE_ASKED, message_offers_unheard=CONFIG.max_unheard_reasks)
    decision = decide(_message_call(asks=asks), CONFIG)
    assert decision.directive.goal is Goal.NO_MESSAGE_CLOSE


def test_confident_purpose_after_the_offer_is_saved_not_dropped() -> None:
    """Fails if a caller who answers the heard offer with a real reason is cut off instead of
    having the message saved."""
    reason = claims(
        name="गब्बर",
        surname="सिंह",
        purpose=PurposeCategory.PERSONAL,
        purpose_confidence=0.9,
        purpose_summary="Wants to return the borrowed ladder this weekend.",
        has_concrete_reason=True,
    )
    asks = replace(PURPOSE_ASKED, message_offers_heard=1)
    decision = decide(_message_call(claims=reason, asks=asks), CONFIG)
    assert decision.directive.goal is Goal.MESSAGE_SAVED
    assert len(_saves(decision)) == 1


def test_offer_asks_only_for_the_purpose_once_the_name_is_known() -> None:
    """Fails if the message offer may still ask for a callback number (the calling number is
    the callback; the real call asked for it twice) or for a name already given, or if its
    hint lists what isn't missing (the responder then picked from the list)."""
    directive = decide(_message_call(), CONFIG).directive
    assert directive.questions == frozenset({Question.PURPOSE})
    assert "what it's about" in directive.say_hint
    assert "name" not in directive.say_hint
    assert "number" not in directive.say_hint


def test_offer_asks_for_a_name_only_while_it_can_still_be_asked() -> None:
    """Fails if an unnamed caller's offer doesn't ask for the name while identity asks remain,
    or keeps asking for it after they're used up (the brief then says "An unknown caller")."""
    unnamed = replace(SMALL_TALK, name=None, surname=None)
    askable = decide(_message_call(claims=unnamed, claims_history=(unnamed,)), CONFIG).directive
    assert askable.questions == frozenset({Question.NAME, Question.PURPOSE})
    assert "their name" in askable.say_hint
    used_up = replace(PURPOSE_ASKED, identity_made=CONFIG.max_identity_clarifications)
    spent = decide(
        _message_call(claims=unnamed, claims_history=(unnamed,), asks=used_up), CONFIG
    ).directive
    assert spent.questions == frozenset({Question.PURPOSE})


def test_only_a_heard_offer_counts() -> None:
    """Fails if an offer still playing counts as heard, so a decision made meanwhile ends the
    call before the caller could answer it; or an unheard one isn't counted as unheard."""
    asks = (
        Ask(Goal.TAKE_MESSAGE, "u1", AskStatus.UNANSWERED, 2, delivered=True),
        Ask(Goal.TAKE_MESSAGE, "u2", AskStatus.NOT_MADE, 3),
        Ask(Goal.TAKE_MESSAGE, "u3", AskStatus.PENDING, 4),
    )
    counts = ask_counts(asks)
    assert (counts.message_offers_heard, counts.message_offers_unheard) == (1, 1)
    assert counts.purpose_made == 0  # the offer has its own limit, not the purpose asks'
