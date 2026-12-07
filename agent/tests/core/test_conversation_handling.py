"""Conversation handling from the 2026-11-18 Aarav call: a caller who asks for someone other
than the owner, refuses a message, asks for a call back and says goodbye."""

from dataclasses import replace

import pytest

from receptionist.core.call.asks import AskCounts
from receptionist.core.directive import Commitment, Goal
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.models import PurposeCategory, Resolution, RuleAction, RuleScope
from receptionist.core.policy import decide
from receptionist.core.policy_input import EndCallAction, PolicyInput, SaveMessageAction
from receptionist.core.triage.types import MessageBrief, Route, SavedMessage
from tests.core.factories import CONFIG, claims
from tests.core.test_policy import AT, policy_input

PLAY = "Wants Aarav to come and play"
ASKED = AskCounts(0, 0, 0, 0, recipient_made=1)  # "who are you trying to reach?" was asked


def _said(claim: CanonicalClaim, **intent: object) -> CanonicalClaim:
    """The claim with the extract_claims_v8 fields set on its intent."""
    return replace(claim, intent=replace(claim.intent, **intent))  # type: ignore[arg-type]  # Intent fields as kwargs


def _kid(**intent: object) -> CanonicalClaim:
    """An unnamed caller asking for Aarav to play (the real call's first content turn)."""
    return _said(
        claims(purpose=PurposeCategory.PERSONAL, purpose_summary=PLAY, identity_refused=True),
        **intent,
    )


def _input(claim: CanonicalClaim, **overrides: object) -> PolicyInput:
    return policy_input(claims=claim, **overrides)


def _saved(what: str = PLAY) -> SavedMessage:
    return SavedMessage(MessageBrief("An unknown caller", what, None), AT)


def _ends(decision: object) -> list[EndCallAction]:
    return [a for a in decision.actions if isinstance(a, EndCallAction)]  # type: ignore[attr-defined]  # a PolicyDecision


def _saves(decision: object) -> list[SaveMessageAction]:
    return [a for a in decision.actions if isinstance(a, SaveMessageAction)]  # type: ignore[attr-defined]  # a PolicyDecision


# --- Recipient ------------------------------------------------------------------------------


def test_unknown_person_asked_for_is_clarified_before_any_message() -> None:
    """Fails if a caller asking for an unknown "Aarav" gets a message saved for the owner (and
    the call closed) instead of being told whose phone this is and asked who they want."""
    decision = decide(_input(_kid(requested_person="आरव")), CONFIG)
    assert decision.directive.goal is Goal.CLARIFY_RECIPIENT
    assert "Asha's phone" in decision.directive.say_hint
    assert "आरव" in decision.directive.say_hint
    assert _saves(decision) == []
    assert decision.route is None  # asked before routing, like any clarification


def test_recipient_is_asked_about_only_once() -> None:
    """Fails if "who are you trying to reach?" repeats once it has been asked."""
    asked = AskCounts(0, 0, 0, 0, recipient_made=1)
    decision = decide(_input(_kid(requested_person="Aarav"), asks=asked), CONFIG)
    assert decision.directive.goal is not Goal.CLARIFY_RECIPIENT


def test_after_clarifying_an_unknown_person_nothing_is_saved_for_the_owner() -> None:
    """Fails if, once asked, a caller who still wants an unknown "Aarav" gets a message saved
    for the owner (the owner ruled: no message for an unknown name; a live run confirmed a
    message to Meera after the caller said "kuch mat batao"), or is told to stop calling."""
    asked = AskCounts(0, 0, 0, 0, recipient_made=1)
    claim = _kid(requested_person="Aarav", wants_callback=True)
    decision = decide(_input(claim, asks=asked, outcome=Route.MESSAGE, outcome_claim=claim), CONFIG)
    assert decision.directive.goal is Goal.DECLINE_POLITELY
    assert "Asha's phone, not Aarav's" in decision.directive.say_hint
    assert "stop calling" not in decision.directive.say_hint.replace(
        "don't ask them to stop calling", ""
    )
    assert _saves(decision) == []
    assert [e.resolution for e in _ends(decision)] == [Resolution.DECLINED]


def test_family_name_gets_the_same_first_reply_as_an_unknown_name() -> None:
    """Fails if the first reply to "Aarav ko phone do" differs between a family Aarav and an
    unknown one, letting a caller probe which names are the owner's family (owner ruling
    2026-11-18: same opener for every name)."""
    family = decide(_input(_kid(requested_person="Aarav", requested_person_known=True)), CONFIG)
    unknown = decide(_input(_kid(requested_person="Aarav")), CONFIG)
    assert family.directive == unknown.directive
    assert family.directive.goal is Goal.CLARIFY_RECIPIENT
    assert _saves(family) == _saves(unknown) == []


def test_after_the_opener_family_is_told_the_limit() -> None:
    """Fails if, once asked, a caller who wants the owner's son isn't told he can't be put
    on the line, or is quizzed again."""
    decision = decide(
        _input(_kid(requested_person="Aarav", requested_person_known=True), asks=ASKED), CONFIG
    )
    assert decision.directive.goal is Goal.CALLBACK_REQUEST
    hint = decision.directive.say_hint
    assert "can't connect them to Aarav" in hint
    assert "call-back request or a message for Aarav" in hint
    assert _saves(decision) == []  # nothing saved on an offer the caller may refuse


def test_recipient_question_never_delays_a_decline() -> None:
    """Fails if a sales call that names someone gets a recipient question instead of the
    decline the owner's scoring chose."""
    pitch = _said(
        claims(
            purpose=PurposeCategory.SALES,
            purpose_summary="Credit card offer",
            sales_pitch=True,
            org_name="Acme Bank",
        ),
        requested_person="the manager",
    )
    decision = decide(_input(pitch, outcome=Route.DECLINE, outcome_claim=pitch), CONFIG)
    assert decision.directive.goal is not Goal.CLARIFY_RECIPIENT


# --- Refused message, callback ---------------------------------------------------------------


def test_refused_message_is_not_asked_for_again() -> None:
    """Fails if, after "message nahi, call lagao", the reply is the message follow-up that
    asked "what message do you want to give?" in the real call."""
    claim = _kid(declined_message=True)
    decision = decide(
        _input(claim, outcome=Route.MESSAGE, outcome_claim=claim, message=_saved()), CONFIG
    )
    assert decision.directive.goal is Goal.CALLBACK_REQUEST
    hint = decision.directive.say_hint
    assert "Asha can't take calls right now" in hint
    assert "whether they'd like a call back instead" in hint
    assert "don't ask for one" in hint


def test_refused_message_without_a_saved_one_offers_a_callback_only() -> None:
    """Fails if a caller who refused a message (and gave nothing to save) is offered a message
    again rather than a call back."""
    claim = _said(
        claims(purpose=PurposeCategory.UNKNOWN, purpose_summary="", identity_refused=True),
        declined_message=True,
    )
    decision = decide(_input(claim, outcome=Route.MESSAGE, outcome_claim=claim), CONFIG)
    assert decision.directive.goal is Goal.CALLBACK_REQUEST
    assert "don't ask for one again" in decision.directive.say_hint
    assert Commitment.PASS_MESSAGE_ON not in decision.directive.allowed_commitments


def test_callback_request_is_confirmed_without_a_guarantee() -> None:
    """Fails if a saved callback request isn't confirmed with the closing message line, or the
    line may promise a time or that the call will happen."""
    claim = _kid(declined_message=True, wants_callback=True)
    decision = decide(
        _input(claim, outcome=Route.MESSAGE, outcome_claim=claim, message=_saved()), CONFIG
    )
    assert decision.directive.goal is Goal.MESSAGE_FOLLOWUP
    hint = decision.directive.say_hint
    assert "want a call back" in hint
    assert "don't promise when" in hint
    assert Commitment.PASS_MESSAGE_ON in decision.directive.allowed_commitments


def test_ordinary_message_flow_is_unchanged() -> None:
    """Fails if a caller who never refused, asked for anyone else or for a call back stops
    getting the usual saved-message acknowledgement."""
    claim = claims(
        purpose=PurposeCategory.PERSONAL, purpose_summary="Dinner", identity_refused=True
    )
    decision = decide(_input(claim, outcome=Route.MESSAGE, outcome_claim=claim), CONFIG)
    assert decision.directive.goal is Goal.MESSAGE_SAVED


# --- Goodbye ---------------------------------------------------------------------------------


def test_goodbye_after_a_saved_message_closes_at_once() -> None:
    """Fails if "Bye." gets another content line and the call waits for one more caller turn
    (the real call ended only after the caller said "Ok")."""
    claim = _kid(caller_said_goodbye=True)
    decision = decide(
        _input(claim, outcome=Route.MESSAGE, outcome_claim=claim, message=_saved()), CONFIG
    )
    assert decision.directive.goal is Goal.MESSAGE_SAVED  # the fixed thanks, then hang up
    assert [e.resolution for e in _ends(decision)] == [Resolution.MESSAGE_SAVED]


def test_goodbye_with_a_last_detail_saves_it_before_closing() -> None:
    """Fails if "tell him I called, bye" closes without saving what the caller said."""
    claim = _said(
        claims(purpose=PurposeCategory.PERSONAL, purpose_summary="Rohit called", name="Rohit Rao"),
        caller_said_goodbye=True,
    )
    decision = decide(_input(claim, outcome=Route.MESSAGE, outcome_claim=claim), CONFIG)
    assert [s.brief.what for s in _saves(decision)] == ["Rohit called"]
    assert [e.resolution for e in _ends(decision)] == [Resolution.MESSAGE_SAVED]


def test_goodbye_with_nothing_said_ends_unresolved() -> None:
    """Fails if a caller who says bye before saying anything is asked another question, or
    the call records a message that was never given."""
    claim = _said(
        claims(purpose=PurposeCategory.UNKNOWN, purpose_summary=""), caller_said_goodbye=True
    )
    decision = decide(_input(claim), CONFIG)
    assert decision.directive.goal is Goal.END_CALL
    assert _saves(decision) == []
    assert [e.resolution for e in _ends(decision)] == [Resolution.UNRESOLVED]


def test_goodbye_never_closes_a_concrete_emergency() -> None:
    """Fails if "bye" alongside a concrete emergency ends the call instead of routing it."""
    claim = _said(
        claims(purpose=PurposeCategory.EMERGENCY, mentions_emergency=True, purpose_summary="Fire"),
        caller_said_goodbye=True,
    )
    decision = decide(_input(claim), CONFIG)
    assert decision.directive.goal is not Goal.END_CALL


# --- Found by the conversation evals (2026-11-18 live runs) ----------------------------------


def test_scored_decline_does_not_skip_the_recipient_question() -> None:
    """Fails if a first turn that scores Decline asks "your full name?" (or declines) before
    the caller is told whose phone this is and asked who they want (live run: identity was
    asked first, then the recipient)."""
    claim = _said(claims(purpose=PurposeCategory.UNKNOWN), requested_person="Aarav")
    decision = decide(_input(claim), CONFIG)
    assert decision.directive.goal is Goal.CLARIFY_RECIPIENT


def test_call_for_family_skips_caller_identity_questions() -> None:
    """Fails if a child asking for the owner's son is asked for a full name (twice, in the
    live run) before being told the son can't be put on the line."""
    claim = _said(
        claims(purpose=PurposeCategory.PERSONAL, purpose_summary="Wants Aarav to play"),
        requested_person="Aarav",
        requested_person_known=True,
    )
    decision = decide(_input(claim, asks=ASKED), CONFIG)
    assert decision.directive.goal is Goal.CALLBACK_REQUEST


def test_call_for_family_is_never_declined() -> None:
    """Fails if scoring's Decline tells the owner's son's friend to stop calling instead of
    passing a call-back request or message on for the son."""
    claim = _said(
        claims(purpose=PurposeCategory.UNKNOWN, has_concrete_reason=True, purpose_summary="x"),
        requested_person="Aarav",
        requested_person_known=True,
    )
    decision = decide(_input(claim, outcome=Route.DECLINE, outcome_claim=claim), CONFIG)
    assert decision.route is Route.MESSAGE
    assert decision.directive.goal is Goal.CALLBACK_REQUEST


def test_family_sales_pitch_is_still_declined() -> None:
    """Fails if naming a family member lets a sales pitch past the decline."""
    pitch = _said(
        claims(purpose=PurposeCategory.SALES, sales_pitch=True, purpose_summary="Loan offer"),
        requested_person="Aarav",
        requested_person_known=True,
    )
    decision = decide(_input(pitch, outcome=Route.DECLINE, outcome_claim=pitch), CONFIG)
    assert decision.route is Route.DECLINE


def test_declined_wrong_recipient_is_told_whose_phone_it_is_not_to_stop_calling() -> None:
    """Fails if a caller who asked for someone not on the owner's contacts is told to stop
    calling, or promised that something will reach that person."""
    asked = AskCounts(0, 0, 0, 0, recipient_made=1)
    claim = _said(claims(purpose=PurposeCategory.UNKNOWN), requested_person="Aarav")
    decision = decide(_input(claim, asks=asked, outcome=Route.DECLINE, outcome_claim=claim), CONFIG)
    assert decision.directive.goal is Goal.DECLINE_POLITELY
    hint = decision.directive.say_hint
    assert "Asha's phone, not Aarav's" in hint
    assert "don't ask them to stop calling" in hint
    assert [e.resolution for e in _ends(decision)] == [Resolution.DECLINED]


def test_unwanted_caller_naming_someone_gets_no_recipient_question() -> None:
    """Fails if a sales caller asking for "the manager" gets a recipient question instead of
    being declined on the spot."""
    pitch = _said(
        claims(purpose=PurposeCategory.SALES, sales_pitch=True, purpose_summary="Card offer"),
        requested_person="the manager",
    )
    decision = decide(_input(pitch), CONFIG)
    assert decision.directive.goal is not Goal.CLARIFY_RECIPIENT


def test_callback_is_offered_only_once() -> None:
    """Fails if a caller who keeps insisting is offered a call back (or a message) every
    turn, which the live evals judged as soliciting a refused option again."""
    offered = AskCounts(0, 0, 0, 0, recipient_made=1, callback_offered=1)
    claim = _kid(requested_person="Aarav", requested_person_known=True)  # insists, no refusal
    decision = decide(
        _input(claim, asks=offered, outcome=Route.MESSAGE, outcome_claim=claim, message=_saved()),
        CONFIG,
    )
    assert decision.directive.goal is Goal.MESSAGE_FOLLOWUP  # closes once heard
    hint = decision.directive.say_hint
    assert "don't offer a call back or a message again" in hint


def test_refused_message_and_callback_promise_nothing() -> None:
    """Fails if a caller who refused a message and turned down the offered call back is told
    "I'll pass on that you called" (a live eval run judged that as overriding the refusal)."""
    offered = AskCounts(0, 0, 0, 0, recipient_made=1, callback_offered=1)
    claim = _kid(requested_person="Aarav", requested_person_known=True, declined_message=True)
    decision = decide(
        _input(claim, asks=offered, outcome=Route.MESSAGE, outcome_claim=claim, message=_saved()),
        CONFIG,
    )
    assert decision.directive.goal is Goal.OPTIONS_DECLINED  # a fixed ending
    assert decision.directive.disclosable == frozenset()  # e.g. no delivery instructions
    assert [e.resolution for e in _ends(decision)] == [Resolution.MESSAGE_SAVED]


@pytest.mark.parametrize(
    "action", [RuleAction.DECLINE, RuleAction.ALWAYS_RING, RuleAction.TAKE_MESSAGE]
)
def test_owner_rule_is_never_deferred_by_the_recipient_question(action: RuleAction) -> None:
    """Fails if an owner rule on the caller's number waits behind "who are you trying to
    reach?" (review 2026-11-18: a Decline rule must end the call at once, a ring rule ring).
    Never ring sets no outcome (it only removes Ring), so it doesn't skip the question."""
    from dataclasses import replace as _replace

    from tests.core.factories import caller_file, rule

    ruled = _replace(caller_file(), number_rules=(rule(RuleScope.NUMBER, action),))
    decision = decide(_input(_kid(requested_person="Aarav"), caller_file=ruled), CONFIG)
    assert decision.directive.goal is not Goal.CLARIFY_RECIPIENT


def test_refusing_everything_with_nothing_saved_ends_the_call() -> None:
    """Fails if a caller who refused a message and the offered call back (nothing saved) is
    told goodbye while the call stays open, or the goodbye line is treated as a question."""
    offered = AskCounts(0, 0, 0, 0, recipient_made=1, callback_offered=1)
    claim = _said(
        claims(purpose=PurposeCategory.UNKNOWN, purpose_summary=""),
        requested_person="Aarav",
        requested_person_known=True,
        declined_message=True,
    )
    decision = decide(
        _input(claim, asks=offered, outcome=Route.MESSAGE, outcome_claim=claim), CONFIG
    )
    assert decision.directive.goal is Goal.OPTIONS_DECLINED
    assert [e.resolution for e in _ends(decision)] == [Resolution.UNRESOLVED]
    assert _saves(decision) == []


# --- Completion: a saved message doesn't end a call with an outstanding request -------------


def _connect_me(**intent: object) -> CanonicalClaim:
    """A saved colleague's complete message who also asked to be put through."""
    return _said(
        claims(
            name="Sneha Rao",
            purpose=PurposeCategory.BUSINESS_SERVICE,
            purpose_summary="Next week's team planning",
        ),
        asked_to_be_connected=True,
        **intent,
    )


def test_saved_message_does_not_end_a_call_that_asked_to_be_connected() -> None:
    """Fails if a caller who asked to be put through gets the saved-message thanks and a
    hang-up without being told she can't be connected (extended-20 live runs)."""
    claim = _connect_me()
    decision = decide(_input(claim, outcome=Route.MESSAGE, outcome_claim=claim), CONFIG)
    assert decision.directive.goal is Goal.CALLBACK_REQUEST  # an offer: it waits for the answer
    assert len(_saves(decision)) == 1  # the record is still saved at once
    hint = decision.directive.say_hint
    assert "Asha can't take calls right now" in hint
    assert "Acknowledge in a few words what they need" in hint
    assert "add anything" in hint
    assert "such as an OTP" in hint


def test_handled_request_closes_after_the_callers_answer() -> None:
    """Fails if, once the limit was explained and the offer answered, the call keeps going
    instead of closing with the message line (the close is state, not a turn count)."""
    offered = AskCounts(0, 0, 0, 0, callback_offered=1)
    claim = _connect_me()
    decision = decide(
        _input(claim, asks=offered, outcome=Route.MESSAGE, outcome_claim=claim, message=_saved()),
        CONFIG,
    )
    assert decision.directive.goal is Goal.MESSAGE_FOLLOWUP  # closes once heard
    assert "acknowledge anything they added" in decision.directive.say_hint


def test_plain_complete_message_still_closes_at_once() -> None:
    """Fails if a caller who only left a message (no other request) no longer gets the
    immediate saved-message thanks and close."""
    claim = claims(
        name="Sneha Rao",
        purpose=PurposeCategory.BUSINESS_SERVICE,
        purpose_summary="The meeting moved to Tuesday",
    )
    decision = decide(_input(claim, outcome=Route.MESSAGE, outcome_claim=claim), CONFIG)
    assert decision.directive.goal is Goal.MESSAGE_SAVED


def test_acknowledgement_close_keeps_what_the_caller_added() -> None:
    """Fails if "move it to Tuesday 11, thanks, bye" closes the call through the
    acknowledgement path without updating the saved message (live run: the suggestion was
    lost and the record said only "called about planning")."""
    added = claims(
        name="Sneha Rao",
        purpose=PurposeCategory.BUSINESS_SERVICE,
        purpose_summary="Next week's planning: move the meeting to Tuesday 11 am",
        is_closing_acknowledgement=True,
    )
    decision = decide(
        _input(
            added,
            outcome=Route.MESSAGE,
            outcome_claim=added,
            message=SavedMessage(MessageBrief("Sneha Rao", "Next week's planning", None), AT),
            wrap_up=Resolution.MESSAGE_SAVED,
            caller_acknowledged=True,
        ),
        CONFIG,
    )
    assert [s.brief.what for s in _saves(decision)] == [
        "Next week's planning: move the meeting to Tuesday 11 am"
    ]
    assert [e.resolution for e in _ends(decision)] == [Resolution.MESSAGE_SAVED]


def test_courier_who_needs_the_owner_is_not_given_delivery_instructions() -> None:
    """Fails if a courier who can't leave the parcel without the owner's OTP is told to leave
    it at the front desk (or given the FAQ) on a message reply, contradicting him (live run)."""
    otp = _said(
        claims(
            purpose=PurposeCategory.DELIVERY,
            purpose_summary="Courier needs the OTP for a parcel",
            needs_owner=True,
        ),
        asked_to_be_connected=True,
    )
    decision = decide(
        _input(otp, outcome=Route.MESSAGE, outcome_claim=otp, message=_saved("Courier needs OTP")),
        CONFIG,
    )
    assert decision.directive.disclosable == frozenset()
