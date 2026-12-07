"""Guard the causes found in ordinary reactive calls, plus their safety boundaries."""

from dataclasses import replace

import pytest
from pydantic import ValidationError

from receptionist.brain.llm_schemas import ExtractedClaims
from receptionist.brain.responder import directive_note
from receptionist.core import directives
from receptionist.core.call import events as ev
from receptionist.core.directive import Goal
from receptionist.core.event_codec import decode_event, encode_event
from receptionist.core.identity.canonical import canonicalise
from receptionist.core.models import OwnerMode, PurposeCategory, Resolution, RestrictedRequest
from receptionist.core.policy import decide
from receptionist.core.policy_input import EndCallAction, RingOwnerAction, SaveMessageAction
from receptionist.core.speech_guard import check_sentence
from receptionist.core.triage.types import EmergencySeverity, Route
from tests.brain.test_screener import extracted
from tests.core.call.driver import Call
from tests.core.factories import CONFIG, EMPTY_NAMES, EMPTY_ORGS, OWNER, caller_file, claims
from tests.core.test_policy import NONE_ID, policy_input


def test_completion_requires_explicit_boolean_from_model() -> None:
    """Missing or guessed completion must not become a successful delivery."""
    payload = extracted().model_dump()
    del payload["request_resolved"]
    with pytest.raises(ValidationError, match="request_resolved"):
        ExtractedClaims.model_validate(payload)
    with pytest.raises(ValidationError, match="request_resolved"):
        extracted(request_resolved="yes")


def test_completion_survives_boundary_and_event_log() -> None:
    """Do not lose completion evidence between extraction, canonical intent and replay."""
    raw = extracted(request_resolved=True).to_claims()
    claim = canonicalise(raw, EMPTY_NAMES, EMPTY_ORGS)
    event = ev.ScreeningCompleted(1, claim, NONE_ID)
    kind, payload = encode_event(event)
    decoded = decode_event(kind, payload, event_id=event.event_id, occurred_at=event.occurred_at)
    assert isinstance(decoded, ev.ScreeningCompleted)
    assert decoded.claim.intent.request_resolved
    assert decoded.claim.raw.request_resolved


def test_old_payload_reports_required_prompt_version() -> None:
    """Do not invent completion evidence when replaying a pre-v10 event."""
    event = ev.ScreeningCompleted(1, claims(), NONE_ID)
    kind, payload = encode_event(event)
    nested = payload["claim"]
    assert isinstance(nested, dict)
    intent = nested["intent"]
    assert isinstance(intent, dict)
    del intent["request_resolved"]
    with pytest.raises(ValueError, match="extract_claims_v10"):
        decode_event(kind, payload, event_id=event.event_id, occurred_at=event.occurred_at)


def test_real_completion_closes_handle_with_resolved_outcome() -> None:
    """The rider's completed action must become delivery_resolved rather than Unresolved."""
    claim = claims(purpose=PurposeCategory.DELIVERY)
    claim = replace(claim, intent=replace(claim.intent, request_resolved=True))
    result = decide(policy_input(claims=claim, outcome=Route.HANDLE), CONFIG)
    assert result.actions == (EndCallAction(Resolution.DELIVERY_RESOLVED),)
    assert result.directive.goal is Goal.END_CALL


def test_intention_or_thanks_does_not_complete_delivery() -> None:
    """The acknowledgement flag accepts 'I will leave it there'; that is not completion."""
    claim = claims(purpose=PurposeCategory.DELIVERY, is_closing_acknowledgement=True)
    result = decide(policy_input(claims=claim, outcome=Route.HANDLE), CONFIG)
    assert result.resolution_score == 0.9
    assert result.actions == ()
    assert result.directive.goal is Goal.GIVE_DELIVERY_INSTRUCTIONS


def test_new_otp_problem_cannot_complete_an_old_handle() -> None:
    """A completion flag must not hide an outstanding owner-only OTP request."""
    claim = claims(
        purpose=PurposeCategory.DELIVERY,
        needs_owner=True,
        requests=frozenset({RestrictedRequest.OTP_OR_CODE}),
    )
    claim = replace(claim, intent=replace(claim.intent, request_resolved=True))
    result = decide(policy_input(claims=claim, outcome=Route.HANDLE), CONFIG)
    assert EndCallAction(Resolution.DELIVERY_RESOLVED) not in result.actions
    assert result.route is not Route.HANDLE


def test_emergency_after_handle_still_rings_in_dnd() -> None:
    """A stale completion signal cannot swallow new concrete danger."""
    claim = claims(
        purpose=PurposeCategory.EMERGENCY,
        emergency_severity=EmergencySeverity.EXTREME,
        purpose_summary="Father collapsed and not breathing",
    )
    claim = replace(claim, intent=replace(claim.intent, request_resolved=True))
    inp = policy_input(
        claims=claim,
        caller_file=caller_file(owner=replace(OWNER, mode=OwnerMode.DND)),
        outcome=Route.HANDLE,
    )
    assert decide(inp, CONFIG).actions == (RingOwnerAction(),)


@pytest.mark.parametrize(
    "summary",
    [
        "Caller says she reached Chennai safely; please tell the owner",
        "Technician proposes tomorrow at two; please relay",
        "Anonymous caller gives a useful update",
    ],
)
def test_actionable_relay_does_not_require_trusted_identity(summary: str) -> None:
    """A generic relay-only gate must not rely on caller-specific names or relationships."""
    claim = claims(purpose_summary=summary, has_concrete_reason=True, needs_owner=False)
    claim = replace(claim, intent=replace(claim.intent, message_requested=True))
    result = decide(policy_input(claims=claim), CONFIG)
    assert result.route is Route.MESSAGE
    assert result.directive.goal is Goal.MESSAGE_SAVED
    assert len(result.actions) == 1
    assert isinstance(result.actions[0], SaveMessageAction)
    assert result.actions[0].brief.who == "An unknown caller"


def test_live_connection_still_gets_identity_gate() -> None:
    """Skipping relay-only questions must not grant trust for a live connection."""
    claim = claims(name="Rahul", purpose_summary="Wants to speak about lunch", needs_owner=True)
    claim = replace(claim, intent=replace(claim.intent, asked_to_be_connected=True))
    result = decide(policy_input(claims=claim), CONFIG)
    assert result.directive.goal in {Goal.LEARN_IDENTITY, Goal.DISAMBIGUATE_IDENTITY}
    assert result.actions == ()


def test_missing_purpose_does_not_become_a_saved_message() -> None:
    """An unknown greeting is not an actionable relay."""
    claim = claims(has_concrete_reason=False, purpose_summary="")
    result = decide(policy_input(claims=claim), CONFIG)
    assert result.directive.goal in {
        Goal.LEARN_IDENTITY,
        Goal.DISAMBIGUATE_IDENTITY,
        Goal.LEARN_PURPOSE,
    }
    assert result.actions == ()


def test_callback_directive_preserves_timing_answer_and_authority() -> None:
    """The callback builder must not erase timing guidance or grant callback authority."""
    directive = directives.callback_request(
        "Adarsh", None, person_known=False, saved=True, wants_callback=True, declined_message=False
    )
    note = directive_note(caller_file(), directive, "hi", False)
    assert "cannot promise a time" in directive.say_hint
    assert "not a statement about their schedule" in note
    assert not directive.questions
    assert not directive.offers
    assert check_sentence("कॉल का समय पक्का नहीं बता सकती।", directive).ok
    assert not check_sentence("He will call you back tomorrow.", directive).ok


def test_call_state_persists_confirmed_delivery_as_resolved() -> None:
    """The resolved decision must actually survive the state machine and closing speech."""
    call = Call()
    call.answer(caller_file())
    first = claims(purpose=PurposeCategory.DELIVERY, purpose_summary="Where to leave order")
    call.turn("Order kahan rakhun?", "hi")
    call.screen(0, first)
    call.finish_current()
    call.turn("Haan, rakh diya reception pe. Ho gaya.", "hi")
    completed = replace(first, intent=replace(first.intent, request_resolved=True))
    call.screen(1, completed)
    call.finish_current()
    assert call.state.phase.resolution is Resolution.DELIVERY_RESOLVED


def test_historical_connection_request_does_not_block_a_current_relay() -> None:
    """A historical opener must not keep identity screening alive after an actionable relay."""
    claim = claims(purpose_summary="Please tell the owner I arrived safely", needs_owner=False)
    claim = replace(
        claim, intent=replace(claim.intent, asked_to_be_connected=True, message_requested=True)
    )
    result = decide(policy_input(claims=claim), CONFIG)
    assert result.directive.goal is Goal.MESSAGE_SAVED
    assert any(isinstance(a, SaveMessageAction) for a in result.actions)
    assert not result.directive.questions


@pytest.mark.parametrize(
    "text",
    [
        "Main nahi kah sakti ki kab tak call karenge, par main unhe bata dungi.",
        "Main nahin bata sakta ki kab call karenge.",
        "नहीं कह सकती कि कब कॉल करेंगे।",
    ],
)
def test_guard_allows_scoped_callback_uncertainty(text: str) -> None:
    """A clear no-guarantee answer must not be replaced by a generic non-answer."""
    assert check_sentence(text, directives.message_followup()).ok


@pytest.mark.parametrize(
    "text",
    [
        "I cannot promise a time, but he will call you tomorrow.",
        "Main nahi kah sakti kab call karenge, lekin woh call karenge.",
        "I cannot promise anything. He will call you tomorrow.",
    ],
)
def test_uncertainty_does_not_authorize_a_separate_promise(text: str) -> None:
    """A disclaimer must not give the rest of the sentence permission to guarantee a callback."""
    assert not check_sentence(text, directives.message_followup()).ok


def test_saved_operational_question_still_gets_a_response() -> None:
    """A first save must not force the generic template over an outstanding question."""
    claim = claims(
        purpose=PurposeCategory.DELIVERY,
        purpose_summary="Caller asks which delivery location to use",
        needs_owner=True,
    )
    inp = policy_input(
        claims=claim,
        outcome=Route.HANDLE,
        caller_file=caller_file(owner=replace(OWNER, mode=OwnerMode.DND)),
    )
    result = decide(inp, CONFIG)
    assert result.route is Route.MESSAGE
    assert result.directive.goal is Goal.MESSAGE_FOLLOWUP
    assert any(isinstance(a, SaveMessageAction) for a in result.actions)
    assert RingOwnerAction() not in result.actions


def test_ai_identity_question_is_not_treated_as_a_relay_request() -> None:
    """Being able to answer without the owner must not mean the caller requested a message."""
    claim = claims(
        purpose_summary="Caller says Mummy and asks what an AI assistant is",
        needs_owner=False,
        has_concrete_reason=True,
    )
    result = decide(policy_input(claims=claim), CONFIG)
    assert result.directive.goal is not Goal.MESSAGE_SAVED
    assert not any(isinstance(a, SaveMessageAction) for a in result.actions)


def test_explicit_relay_signal_is_required_at_the_model_boundary() -> None:
    """An omitted relay-intent signal must not silently enable the identity shortcut."""
    payload = extracted().model_dump()
    del payload["message_requested"]
    with pytest.raises(ValidationError, match="message_requested"):
        ExtractedClaims.model_validate(payload)


def test_old_screening_event_without_dropoff_evidence_replays() -> None:
    """Replay pre-v11 claims without inventing a typed drop-off request."""
    event = ev.ScreeningCompleted(1, claims(purpose=PurposeCategory.DELIVERY), NONE_ID)
    kind, payload = encode_event(event)
    claim = payload["claim"]
    assert isinstance(claim, dict)
    for name in ("intent", "raw"):
        fields = claim[name]
        assert isinstance(fields, dict)
        del fields["delivery_dropoff_requested"]
    restored = decode_event(kind, payload, event_id=event.event_id, occurred_at=event.occurred_at)
    assert restored == event
