"""The event codec: every call event survives the event log, and post-call's keys stay put."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import get_args

import pytest

from receptionist.core.call import events as ev
from receptionist.core.event_codec import decode_event, encode_event
from receptionist.core.identity.canonical import NameConfirmation, canonicalise
from receptionist.core.identity.name_index import NameTokenRow, TokenId, build_name_index
from receptionist.core.ids import NumberE164
from receptionist.core.models import (
    Candidate,
    IdentityRecord,
    IdentityStatus,
    NumberMemory,
    PurposeCategory,
    Resolution,
    RestrictedRequest,
    RuleAction,
    RuleScope,
    Verification,
)
from receptionist.core.orgs import Org, OrgId, build_org_index
from tests.core.factories import RAHUL_SHARMA, caller_file, raw_claims, rule

_FULL_CALLER_FILE = replace(
    caller_file(RAHUL_SHARMA),
    memory=NumberMemory(
        NumberE164("+919990000001"), 3, ("Rahul",), "HDFC", Resolution.MESSAGE_SAVED
    ),
    number_rules=(rule(RuleScope.NUMBER, RuleAction.ALWAYS_RING, "+919990000001", "r-n"),),
    word_rules=(rule(RuleScope.WORD, RuleAction.DECLINE, "acme loans", "r-w"),),
    keyterms=("Rahul", "Sharma"),
    is_degraded=True,
)
_CLAIMS = canonicalise(
    raw_claims(
        name="Rahul",
        surname="Sharma",
        org_name="HDFC",
        context_details=("college",),
        requests=frozenset({RestrictedRequest.OTP_OR_CODE, RestrictedRequest.ADDRESS}),
        purpose=PurposeCategory.BUSINESS_SERVICE,
        purpose_confidence=0.75,
    ),
    build_name_index([NameTokenRow(TokenId("rahul"), "राहुल", "Rahul")], [], []),
    build_org_index([Org(OrgId("o-hdfc"), "HDFC Bank", ("HDFC",), (), True)]),
    NameConfirmation.YES,
)
_IDENTITY = IdentityRecord(
    IdentityStatus.SINGLE_STRONG,
    Verification.CLAIMED_UNVERIFIED,
    (Candidate(RAHUL_SHARMA, 0.9, ("first name", "college")),),
    1,
)

ONE_OF_EACH: tuple[ev.Event, ...] = (
    ev.CallerFileReady(_FULL_CALLER_FILE),
    ev.CallerSpeechStarted(),
    ev.CallerSpeechEnded(),
    ev.CallerTurnFinal(2, "Rahul here, from college", "en"),
    ev.CallerHungUp(),
    ev.OwnerAnswered("c1:r1"),
    ev.OwnerDeclined("c1:r1"),
    ev.UtteranceStarted("c1:u1", 640),
    ev.UtteranceEnded("c1:u1", ev.Finished("Hi Rahul.")),
    ev.UtteranceEnded("c1:u2", ev.Interrupted("Okay,", final_sentence_played=True)),
    ev.UtteranceEnded("c1:u3", ev.Failed(ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN), "")),
    ev.UtteranceEnded(
        "c1:u4",
        ev.Failed(ev.TtsFailure(ev.TtsFailureKind.SPEAK_DEADLINE), "Hi.", True),
    ),
    ev.ScreeningCompleted(2, _CLAIMS, _IDENTITY),
    ev.ScreeningFailed(3, ev.ScreenerFailure(ev.ScreenerStage.INVALID_OUTPUT)),
    ev.OwnerRung("c1:r1", 2),
    ev.OwnerRingFailed("c1:r1", 1, 3, ev.ChannelFailure(ev.ChannelFailureKind.TIMEOUT)),
    ev.OwnerRingCancelled("c1:r1"),
    ev.OwnerNotified("c1:e1"),
    ev.OwnerNotifyFailed("c1:e1", ev.ChannelFailure(ev.ChannelFailureKind.UNAVAILABLE)),
    ev.TimerFired(ev.TimerName.RING_RETRY, 7),
    ev.CallAborted("transition_crashed: KeyError"),
)


_STORED_AT = datetime(2026, 11, 14, 9, 30, 15, 250000, tzinfo=UTC)


def decode(kind: str, payload: Mapping[str, object]) -> ev.Event:
    return decode_event(kind, payload, event_id="stored-id", occurred_at=_STORED_AT)


def test_round_trip_cases_cover_every_event_type() -> None:
    """Fails if an event type is added without a codec round-trip case below."""
    assert {type(e) for e in ONE_OF_EACH} == set(get_args(ev.Event.__value__))


@pytest.mark.parametrize("event", ONE_OF_EACH, ids=lambda e: type(e).__name__)
def test_codec_round_trips_every_event(event: ev.Event) -> None:
    """Fails if the event log can't be replayed: a decoded event differs from the original,
    including nested reasons, failure causes, the caller file and claims."""
    kind, payload = encode_event(event)
    assert decode(kind, payload) == event


def test_codec_keeps_post_call_degraded_key() -> None:
    """Fails if post-call stops seeing a degraded caller file (`brain/post_call.py` reads the
    `CallerFileReady` kind and `caller_file.is_degraded`)."""
    kind, payload = encode_event(ev.CallerFileReady(_FULL_CALLER_FILE))
    assert kind == "CallerFileReady"
    caller_file_payload = payload["caller_file"]
    assert isinstance(caller_file_payload, dict)
    assert caller_file_payload["is_degraded"] is True


def test_decode_unknown_kind_names_it() -> None:
    """Fails if an unknown event kind in the log is decoded as something else or silently
    skipped, instead of failing loudly with the kind named."""
    with pytest.raises(ValueError, match="NoSuchEvent"):
        decode("NoSuchEvent", {})


def test_decode_bad_field_names_event_and_field() -> None:
    """Fails if a payload with a wrong-typed field decodes into a corrupt event instead of
    failing loudly with the event kind and the field named."""
    kind, payload = encode_event(ev.TimerFired(ev.TimerName.SILENCE_END, 3))
    with pytest.raises(ValueError, match=r"TimerFired.*generation"):
        decode(kind, {**payload, "generation": "three"})


def test_decode_restores_stored_event_id_and_time() -> None:
    """Fails if a replayed event gets a new id or loses its time, so a replay's decisions
    (e.g. `CallEnded.ended_at`) and id-keyed writes differ from the original call. Equality
    ignores both fields, so the round-trip test can't catch this."""
    original = ev.CallerHungUp(event_id="e-42", occurred_at=_STORED_AT)
    kind, payload = encode_event(original)
    decoded = decode_event(kind, payload, event_id="e-42", occurred_at=_STORED_AT)
    assert (decoded.event_id, decoded.occurred_at) == ("e-42", _STORED_AT)


def _ended_payload(reason: dict[str, object]) -> dict[str, object]:
    return {"utterance_id": "c1:u1", "reason": reason}


def test_decode_missing_type_tag_names_field() -> None:
    """Fails if an end reason without its `type` tag is guessed (e.g. as `Finished`) instead
    of failing loudly with the field named."""
    with pytest.raises(ValueError, match=r"UtteranceEnded.*reason.*'type' tag"):
        decode("UtteranceEnded", _ended_payload({"spoken_text": "Hi."}))


def test_decode_unknown_type_tag_names_tag() -> None:
    """Fails if an end reason with an unknown `type` tag decodes as some other reason
    instead of failing loudly with the tag named."""
    with pytest.raises(ValueError, match=r"UtteranceEnded.*reason.*'Exploded'"):
        decode("UtteranceEnded", _ended_payload({"type": "Exploded", "spoken_text": ""}))


def test_decode_unexpected_field_names_it() -> None:
    """Fails if a payload field the event doesn't have is silently dropped instead of
    failing loudly with the field named."""
    kind, payload = encode_event(ev.OwnerAnswered("c1:r1"))
    with pytest.raises(ValueError, match=r"OwnerAnswered.*unexpected.*attempt"):
        decode(kind, {**payload, "attempt": 2})


def test_old_claims_payload_fails_loudly() -> None:
    """Fails if a screening recorded before extract_claims_v3 (no `urgency`/`needs_owner`)
    decodes with silent defaults, so a replay decides a different need than the call did
    (replay supports calls recorded with the same prompt version only)."""
    screening = next(e for e in ONE_OF_EACH if isinstance(e, ev.ScreeningCompleted))
    kind, payload = encode_event(screening)
    claim = dict(payload["claim"])  # type: ignore[arg-type]  # payload values are JSON; this one is the claim object
    for nested in ("raw", "intent"):  # a real v2 event lacks the fields in both objects
        stripped = dict(claim[nested])  # type: ignore[arg-type]  # the nested claim object
        del stripped["urgency"], stripped["needs_owner"]
        claim[nested] = stripped
    with pytest.raises(ValueError, match=r"urgency.*extract_claims_v3"):
        decode(kind, {**payload, "claim": claim})
    only_intent = dict(payload["claim"])  # type: ignore[arg-type]  # the claim object
    intent = dict(only_intent["intent"])  # type: ignore[arg-type]  # the nested intent object
    del intent["urgency"], intent["needs_owner"]
    only_intent["intent"] = intent
    with pytest.raises(ValueError, match=r"intent.*urgency.*extract_claims_v3"):
        decode(kind, {**payload, "claim": only_intent})


def test_claims_payload_before_prompt_v4_fails_loudly() -> None:
    """Fails if a screening recorded before extract_claims_v4 (no `is_closing_acknowledgement`)
    decodes with a silent default, so a replay could close, or not close, a wrap-up the call
    handled differently; or if an event missing both v3 and v4 fields names v4 instead of the
    older prompt it predates."""
    screening = next(e for e in ONE_OF_EACH if isinstance(e, ev.ScreeningCompleted))
    kind, payload = encode_event(screening)
    claim = dict(payload["claim"])  # type: ignore[arg-type]  # payload values are JSON; this one is the claim object
    for nested in ("raw", "intent"):
        stripped = dict(claim[nested])  # type: ignore[arg-type]  # the nested claim object
        del stripped["is_closing_acknowledgement"]
        claim[nested] = stripped
    with pytest.raises(ValueError, match=r"is_closing_acknowledgement.*extract_claims_v4"):
        decode(kind, {**payload, "claim": claim})
    for nested in ("raw", "intent"):  # a real v2 event lacks every later field
        stripped = dict(claim[nested])  # type: ignore[arg-type]  # the nested claim object
        del stripped["urgency"], stripped["needs_owner"]
        claim[nested] = stripped
    with pytest.raises(ValueError, match=r"urgency.*extract_claims_v3"):
        decode(kind, {**payload, "claim": claim})


@pytest.mark.parametrize("timer", [ev.TimerName.CALL_LIMIT_GOODBYE, ev.TimerName.CALL_LIMIT_HARD])
def test_call_limit_timer_fires_round_trip(timer: ev.TimerName) -> None:
    """Fails if a stored time-limit fire (Plan 3d) can't be replayed from the event log,
    while older payloads keep decoding unchanged (they never name these timers)."""
    kind, payload = encode_event(ev.TimerFired(timer, 4))
    assert payload["timer"] == timer.value
    assert decode(kind, payload) == ev.TimerFired(timer, 4)


def test_claims_payload_before_prompt_v8_fails_loudly() -> None:
    """Fails if a screening recorded before extract_claims_v8 decodes with silent defaults, so
    a replay never sees the caller refuse a message, ask for someone else or say goodbye."""
    screening = next(e for e in ONE_OF_EACH if isinstance(e, ev.ScreeningCompleted))
    kind, payload = encode_event(screening)
    claim = dict(payload["claim"])  # type: ignore[arg-type]  # payload values are JSON; this one is the claim object
    for nested in ("raw", "intent"):
        stripped = dict(claim[nested])  # type: ignore[arg-type]  # the nested claim object
        del stripped["declined_message"]
        claim[nested] = stripped
    with pytest.raises(ValueError, match=r"declined_message.*extract_claims_v8"):
        decode(kind, {**payload, "claim": claim})


def test_speech_end_stored_before_without_words_decodes_with_its_default() -> None:
    """Fails if calls stored before `CallerSpeechEnded.without_words` existed can no longer
    be read back (trace view, replays), or if the new field is lost on a round trip."""
    old = decode_event("CallerSpeechEnded", {}, event_id="e-old", occurred_at=None)
    assert old == ev.CallerSpeechEnded(without_words=False)
    kind, payload = encode_event(ev.CallerSpeechEnded(without_words=True))
    new = decode_event(kind, payload, event_id="e-new", occurred_at=None)
    assert new == ev.CallerSpeechEnded(without_words=True)


def test_defaulted_field_allowance_is_only_for_listed_fields() -> None:
    """Fails if the allowance for older speech-end rows lets any other event's missing field
    decode silently to a default."""
    with pytest.raises(ValueError, match="missing"):
        decode_event(
            "CallerTurnFinal", {"turn_index": 0, "text": "hi"}, event_id="e", occurred_at=None
        )
