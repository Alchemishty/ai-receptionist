from dataclasses import replace

import pytest
from pydantic import ValidationError

from receptionist.adapters.fakes.call_runtime import FakeClock
from receptionist.adapters.fakes.directory import InMemoryDirectorySource
from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.system_notices import RecordingSystemNotices
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.directory import Directory
from receptionist.brain.llm_schemas import (
    Adjudication,
    ClaimEdit,
    ExtractedClaims,
    SparseClaimEdits,
    SparseClaimUpdate,
)
from receptionist.brain.ports.models import (
    InvalidModelOutput,
    ModelError,
    ModelFailure,
    ModelRefusal,
    ModelRole,
    ModelTimeout,
)
from receptionist.brain.ports.storage import (
    Contact,
    ContactImportRow,
    Speaker,
)
from receptionist.brain.prompts import load_prompt
from receptionist.brain.screener import Screener, ScreenerError
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call import events as ev
from receptionist.core.config import TimeoutConfig
from receptionist.core.identity.canonical import NameConfirmation
from receptionist.core.ids import NumberE164
from receptionist.core.models import (
    IdentityStatus,
    PurposeCategory,
    RuleAction,
    RuleScope,
    Verification,
)
from receptionist.core.triage.types import Urgency
from tests.core.factories import CONFIG, OWNER, caller_file, rule


def extracted(**overrides: object) -> ExtractedClaims:
    base = {
        "name": None,
        "surname": None,
        "relationship": None,
        "org_name": None,
        "context_details": [],
        "requests": [],
        "purpose": PurposeCategory.PERSONAL,
        "purpose_summary": "catch up",
        "purpose_confidence": 0.9,
        "language": "en",
        "mentions_emergency": False,
        "callback_digits": None,
        "name_confirmation": "none",
        "urgency": "none",
        "needs_owner": False,
        "is_closing_acknowledgement": False,
        "request_resolved": False,
        "message_requested": False,
        "emergency_severity": "none",
        "has_concrete_reason": True,
        "sales_pitch": False,
        "abuse_or_threat_only": False,
        "identity_refused": False,
        "reason_refused": False,
        "company_category": None,
        "requested_person": None,
        "requested_person_known": False,
        "asked_to_be_connected": False,
        "declined_message": False,
        "wants_callback": False,
        "caller_said_goodbye": False,
    }
    return ExtractedClaims.model_validate({**base, **overrides})


def screened(**overrides: object) -> SparseClaimEdits:
    """Turn a fully specified fixture into explicit edits, including cleared facts."""
    claims = extracted(**overrides)
    fields = claims.model_dump(include=set(SparseClaimUpdate.model_fields))
    fields.update(SparseClaimUpdate.stored_facts(claims.to_claims()))
    fields["signals"] = [
        signal
        for signal in ("is_closing_acknowledgement", "caller_said_goodbye", "request_resolved")
        if getattr(claims, signal)
    ]
    for name, value in fields.items():
        if value is None:
            fields[name] = SparseClaimUpdate.model_fields[name].get_default()
    return SparseClaimEdits.from_update(SparseClaimUpdate.model_validate(fields))


async def _stores() -> InMemoryStores:
    stores = in_memory_stores()
    await stores.contacts.upsert_contacts(
        [
            ContactImportRow(name, (NumberE164(f"+9199900001{i:02d}"),), rel, (), False, None)
            for i, (name, rel) in enumerate(
                [("Rahul Sharma", "friend"), ("Rahul Verma", "colleague")]
            )
        ]
    )
    return stores


async def loaded_directory(stores: InMemoryStores) -> Directory:
    """A directory loaded once from the stores as they are now (with the test owner saved)."""
    await stores.owner.save_profile(OWNER)
    directory = Directory(
        InMemoryDirectorySource(stores), FakeClock(), TimeoutConfig(), RecordingSystemNotices()
    )
    assert await directory.refresh_once()
    return directory


async def _screener(model: FakeChatModel, stores: InMemoryStores) -> Screener:
    return Screener(
        model,
        await loaded_directory(stores),
        CONFIG,
        TimeoutConfig(),
        RecordingTracer(),
    )


def _turn(text: str) -> list[TranscriptLine]:
    return [TranscriptLine(Speaker.CALLER, text, "en")]


async def test_screener_skips_adjudication_when_unambiguous() -> None:
    """Fails if a clear claim pays for a second, slower model call."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(name="Rahul", surname="Verma")]}
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("Rahul Verma here"), caller_file()
    )
    assert len(model.structured_calls) == 1
    assert result.identity.status is IdentityStatus.SINGLE_STRONG


async def test_screener_adjudicates_ambiguous() -> None:
    """Fails if an ambiguous claim is never reasoned over."""
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                screened(name="Rahul"),
                Adjudication(verdict="ambiguous", chosen_display_name=None, reason="no surname"),
            ]
        }
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("it's Rahul"), caller_file()
    )
    assert len(model.structured_calls) == 2
    assert result.identity.status is IdentityStatus.AMBIGUOUS


async def test_adjudication_can_resolve_from_context() -> None:
    """Fails if the adjudicator's choice of candidate isn't applied."""
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                screened(name="Rahul", context_details=["we work together"]),
                Adjudication(
                    verdict="chosen", chosen_display_name="Rahul Verma", reason="works with"
                ),
            ]
        }
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("Rahul from office"), caller_file()
    )
    assert result.identity.status is IdentityStatus.SINGLE_STRONG
    assert result.identity.candidates[0].contact.display_name == "Rahul Verma"


async def test_failed_adjudication_keeps_scored_identity() -> None:
    """Fails if a broken adjudication call throws away the whole screening."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(name="Rahul"), ModelTimeout("slow")]}
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("Rahul"), caller_file()
    )
    assert result.identity.status is IdentityStatus.AMBIGUOUS


async def test_invalid_output_raises_instead_of_empty_claims() -> None:
    """Fails if malformed structured output is turned into empty, unknown claims (which read
    as a real answer) instead of a typed screening failure (runtime design §7.7)."""
    tracer = RecordingTracer()
    model = FakeChatModel(structured={ModelRole.SCREENER: [InvalidModelOutput("bad json")]})
    stores = await _stores()
    screener = Screener(model, await loaded_directory(stores), CONFIG, TimeoutConfig(), tracer)
    with pytest.raises(ScreenerError) as raised:
        await screener.screen(1, _turn("asdf"), caller_file())
    assert raised.value.stage is ev.ScreenerStage.INVALID_OUTPUT
    assert tracer.named("screener.extract")[0].errors


@pytest.mark.parametrize(
    ("failure", "stage"),
    [
        (ModelTimeout("slow"), ev.ScreenerStage.TIMEOUT),
        (ModelError("down"), ev.ScreenerStage.EXTRACT),
        (ModelRefusal("no"), ev.ScreenerStage.EXTRACT),
    ],
)
async def test_extract_failure_names_its_stage(
    failure: ModelFailure, stage: ev.ScreenerStage
) -> None:
    """Fails if a failed claim extraction is reported without its typed stage, so the
    ScreeningFailed event can't say whether the model was slow or broken."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [failure]})
    with pytest.raises(ScreenerError) as raised:
        await (await _screener(model, await _stores())).screen(1, _turn("hi"), caller_file())
    assert raised.value.stage is stage


async def test_screener_timeout_raises_screener_error() -> None:
    """Fails if a slow screener is silently ignored instead of surfacing as a failure event."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [ModelTimeout("slow")]})
    with pytest.raises(ScreenerError, match="timeout"):
        await (await _screener(model, await _stores())).screen(1, _turn("hi"), caller_file())


async def test_screener_canonicalises_the_claimed_company_exactly() -> None:
    """Fails if a saved company the caller names exactly isn't recognised on the canonical
    claim, or an unconfirmed variant is (spec §7.8: no fuzzy matching while a call is
    decided). The claimed company's words are what word rules match."""
    stores = await _stores()
    acme = await stores.orgs.get_or_create("Acme Finance")
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                screened(org_name="Acme Finance Pvt Ltd", purpose=PurposeCategory.SALES),
                screened(org_name="Acme", purpose=PurposeCategory.SALES),
            ]
        }
    )
    screener = await _screener(model, stores)
    matched = await screener.screen(1, _turn("Acme Finance here"), caller_file())
    assert matched.claim.org is not None and matched.claim.org.org_id == acme.org_id
    variant = await screener.screen(2, _turn("Acme here"), caller_file())
    assert variant.claim.org is not None and variant.claim.org.org_id is None
    assert variant.claim.org.surface == "Acme"


async def test_spoken_callback_number_extracted_as_fallback() -> None:
    """Fails if a callback number spoken in Hindi digits is lost when the model misses it."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened()]})
    text = "mera number nau aath saat chhe paanch chaar teen do ek shunya"
    result = await (await _screener(model, await _stores())).screen(1, _turn(text), caller_file())
    assert result.claim.intent.callback_digits == "9876543210"


async def test_screener_returns_the_call_state_machine_event() -> None:
    """Fails if the screener returns anything but the call state machine's event type, which
    `transition` wouldn't match, so a completed screening would be rejected as illegal."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened()]})
    result = await (await _screener(model, await _stores())).screen(1, _turn("hi"), caller_file())
    assert isinstance(result, ev.ScreeningCompleted)


async def test_screener_makes_no_contact_query() -> None:
    """Fails if candidate search goes back to a database query on the speaking path
    (design §3.4): the screener must take no `ContactDirectory` and still find the caller
    from the directory snapshot."""
    import inspect

    stores = await _stores()
    directory = await loaded_directory(stores)

    async def _raise(name: str, limit: int = 10) -> list[Contact]:
        raise AssertionError("the screener queried contacts by name")

    stores.contacts.find_by_name = _raise  # type: ignore[method-assign]  # a tripwire
    parameters = inspect.signature(Screener.__init__).parameters.values()
    assert "ContactDirectory" not in {str(p.annotation) for p in parameters}
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(name="Rahul", surname="Verma")]}
    )
    screener = Screener(model, directory, CONFIG, TimeoutConfig(), RecordingTracer())
    result = await screener.screen(1, _turn("Rahul Verma here"), caller_file())
    assert result.identity.status is IdentityStatus.SINGLE_STRONG
    assert result.identity.candidates[0].contact.display_name == "Rahul Verma"


async def test_screener_uses_prompt_v4_and_keeps_script() -> None:
    """Fails if the screener asks for romanised names (prompt v1) or isn't on v4, or if a Devanagari
    name the model returns is romanised or dropped before canonicalisation (design §3.9)."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened(name="राहुल", surname="शर्मा")]})
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("राहुल शर्मा बोल रहा हूँ"), caller_file()
    )
    assert model.structured_calls[0].prompt_version == "extract_claim_updates_v1"
    assert "romanise" not in model.structured_calls[0].system.casefold()
    assert result.claim.raw.name == "राहुल"
    assert result.identity.status is IdentityStatus.SINGLE_STRONG
    assert result.identity.candidates[0].contact.display_name == "Rahul Sharma"


async def test_stray_confirmation_ignored_without_pending() -> None:
    """Fails if a "yes" with no confirmation pending can resolve a name pair (review I12):
    `name_confirmation` must be NONE unless a confirmation was asked."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(name="Rahul", name_confirmation="yes")]}
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("yes, Rahul"), caller_file()
    )
    assert result.claim.name_confirmation is NameConfirmation.NONE


@pytest.mark.parametrize(
    ("text", "pending", "model_answer", "name", "expected"),
    [
        ("haan", "Rohit", "yes", None, NameConfirmation.YES),
        ("ji, Rohit", "Rohit", "yes", "Rohit", NameConfirmation.YES),
        ("nahi, Rahul", "Rohit", "no", "Rahul", NameConfirmation.NO),
        ("नहीं, राहुल", "Rohit", "no", "राहुल", NameConfirmation.NO),
        ("no", "Rohit", "no", None, NameConfirmation.NO),
        ("yes", None, "yes", None, NameConfirmation.NONE),
    ],
)
async def test_confirmation_answer_transcripts(
    text: str,
    pending: str | None,
    model_answer: str,
    name: str | None,
    expected: NameConfirmation,
) -> None:
    """Fails if the pending confirmation isn't put to the extractor (so "haan" can't be read
    as its answer), if the answer and any corrected name don't reach the canonical claim, or
    if a "yes" with nothing pending resolves anything (design §3.7, review I12)."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(name=name, name_confirmation=model_answer)]}
    )
    screener = await _screener(model, await _stores())
    result = await screener.screen(1, _turn(text), caller_file(), pending)
    sent = model.structured_calls[0].user
    if pending is None:
        assert "Pending name confirmation" not in sent
    else:
        assert sent.endswith(
            f'Pending name confirmation: the receptionist asked "Sorry, was that {pending}?"'
        )
    assert result.claim.name_confirmation is expected
    assert (result.claim.raw.name) == name


async def test_extraction_input_includes_delivery_faq() -> None:
    """Fails if the screener can't see the owner's delivery instructions and FAQ, so it can't
    judge whether a rider's question needs the owner (`needs_owner`, spec §7.5)."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened()]})
    owner = replace(OWNER, delivery_faq="Gate 3 is closed after 9 pm.")
    await (await _screener(model, await _stores())).screen(
        1, _turn("I have a parcel, which gate?"), caller_file(owner=owner)
    )
    user = model.structured_calls[0].user
    assert "Delivery instructions and FAQ (judge needs_owner for delivery calls)" in user
    assert "Leave parcels with security at gate 2." in user
    assert "Gate 3 is closed after 9 pm." in user


async def test_screener_uses_prompt_v4_with_intent_fields() -> None:
    """Fails if the screener isn't on extract_claims_v5, or drops the model's urgency and
    needs_owner on the way to the claims, so every caller's need reads as routine."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(urgency="now", needs_owner=True)]}
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("I'm at the gate, the guard needs an OTP"), caller_file()
    )
    assert model.structured_calls[0].prompt_version == "extract_claim_updates_v1"
    assert (result.claim.raw.urgency, result.claim.raw.needs_owner) == (Urgency.NOW, True)
    assert (result.claim.intent.urgency, result.claim.intent.needs_owner) == (Urgency.NOW, True)


def test_extracted_claims_reject_bad_urgency_and_missing_needs_owner() -> None:
    """Fails if an urgency outside the closed set (or a missing one) is accepted from the model
    instead of failing validation, which the adapter raises as `InvalidModelOutput` and the
    screener as `ScreenerError(INVALID_OUTPUT)` (see
    test_invalid_output_raises_instead_of_empty_claims)."""
    with pytest.raises(ValidationError, match="urgency"):
        extracted(urgency="soon")
    base = extracted().model_dump()
    del base["needs_owner"]
    with pytest.raises(ValidationError, match="needs_owner"):
        ExtractedClaims.model_validate(base)


async def test_screener_passes_closing_acknowledgement_to_the_claim() -> None:
    """Fails if the screener drops the model's `is_closing_acknowledgement` on the way to the
    claim, so a caller's "Yes, that's right. Thanks, bye." after the confirm line never ends
    the call (owner ruling D3(B), vfix2)."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(is_closing_acknowledgement=True)]}
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("Yes, that's right. Thanks, bye."), caller_file()
    )
    assert result.claim.raw.is_closing_acknowledgement is True
    assert result.claim.intent.is_closing_acknowledgement is True


def test_extracted_claims_require_closing_acknowledgement() -> None:
    """Fails if a screener reply without `is_closing_acknowledgement`, or with a non-boolean
    one, is accepted instead of failing validation (raised as `InvalidModelOutput`, then
    `ScreenerError(INVALID_OUTPUT)`); a missing field must never read as "not closing" or
    "closing" silently (data contract)."""
    base = extracted().model_dump()
    del base["is_closing_acknowledgement"]
    with pytest.raises(ValidationError, match="is_closing_acknowledgement"):
        ExtractedClaims.model_validate(base)
    with pytest.raises(ValidationError, match="is_closing_acknowledgement"):
        extracted(is_closing_acknowledgement="maybe")


def test_prompt_v4_defines_closing_acknowledgement_in_three_languages() -> None:
    """Fails if extract_claims_v5 loses the field's definition or its English, Hindi and
    Hinglish examples, or stops saying new content never counts, so the model guesses what
    the field means."""
    system = load_prompt("extract_claims_v9").text
    assert "is_closing_acknowledgement" in system
    for example in (
        "Yes, that's right. Thanks, bye.",
        "हाँ, सही है। धन्यवाद।",
        "Theek hai, Gate 2 pe de deta hoon. Thank you.",
    ):
        assert example in system
    assert "new question, request, correction or information" in system


@pytest.mark.parametrize(
    "field",
    [
        "emergency_severity",
        "has_concrete_reason",
        "sales_pitch",
        "abuse_or_threat_only",
        "identity_refused",
        "reason_refused",
        "company_category",
    ],
)
def test_scoring_signal_is_required(field: str) -> None:
    """Fails if a missing scoring signal silently becomes a confident routing decision."""
    payload = extracted().model_dump()
    del payload[field]
    with pytest.raises(ValidationError, match=field):
        ExtractedClaims.model_validate(payload)


async def test_screener_preserves_severity_as_severity_not_confidence() -> None:
    """Fails if critical severity is dropped or conflated with purpose confidence."""
    from receptionist.core.triage.types import EmergencySeverity

    result = extracted(emergency_severity="critical", purpose_confidence=0.7).to_claims()
    assert result.emergency_severity is EmergencySeverity.CRITICAL
    assert result.purpose_confidence == 0.7


async def test_receptionist_digits_cannot_become_a_callback() -> None:
    """A number echoed by the AI cannot be re-extracted as caller-supplied evidence."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened(callback_digits="9876543210")]})
    transcript = [
        TranscriptLine(Speaker.AGENT, "Your number is 9876543210, correct?", "en"),
        TranscriptLine(Speaker.CALLER, "Yes, please pass on the invoice question.", "en"),
    ]
    result = await (await _screener(model, await _stores())).screen(1, transcript, caller_file())
    assert result.claim.intent.callback_digits is None


async def test_callback_preserves_caller_supplied_number_from_earlier_turn() -> None:
    """Regression: caller-only evidence checks must retain a genuine earlier callback."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened(callback_digits="9876543210")]})
    transcript = [
        TranscriptLine(Speaker.CALLER, "Call me on 9876543210", "en"),
        TranscriptLine(Speaker.AGENT, "Anything else?", "en"),
        TranscriptLine(Speaker.CALLER, "The invoice is due today", "en"),
    ]
    result = await (await _screener(model, await _stores())).screen(2, transcript, caller_file())
    assert result.claim.intent.callback_digits == "9876543210"


async def test_screener_shows_the_owner_and_family_and_passes_v8_fields_on() -> None:
    """Fails if the screener can't see whose phone this is and which family members a caller
    may ask for (so "Aarav ko phone do" can't be told apart from a call for the owner), or
    drops the v8 fields on the way to the claim."""
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                screened(
                    requested_person="आरव",
                    requested_person_known=True,
                    declined_message=True,
                    wants_callback=True,
                    caller_said_goodbye=True,
                )
            ]
        }
    )
    family = replace(caller_file(), family_names=("Aarav Rao (son)",))
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("आरव को phone दो, message नहीं, call back करवाना, bye"), family
    )
    user = model.structured_calls[0].user
    assert f"Phone owner: {OWNER.spoken_name}" in user
    assert "- Aarav Rao (son)" in user
    intent = result.claim.intent
    assert (intent.requested_person, intent.requested_person_known) == ("आरव", True)
    assert (intent.declined_message, intent.wants_callback, intent.caller_said_goodbye) == (
        True,
        True,
        True,
    )


async def test_known_flag_without_a_named_person_is_dropped() -> None:
    """Fails if the model marks "known" without naming anyone and the policy then skips the
    recipient question on the model's word alone."""
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [screened(requested_person=None, requested_person_known=True)]
        }
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("Hello?"), caller_file()
    )
    assert result.claim.intent.requested_person_known is False


@pytest.mark.parametrize(
    "missing",
    [
        "requested_person",
        "requested_person_known",
        "declined_message",
        "wants_callback",
        "caller_said_goodbye",
    ],
)
def test_extracted_claims_require_v8_fields(missing: str) -> None:
    """Fails if a screener reply missing a v8 field is accepted (and read as "no") instead of
    failing validation as `InvalidModelOutput`."""
    base = extracted().model_dump()
    del base[missing]
    with pytest.raises(ValidationError, match=missing):
        ExtractedClaims.model_validate(base)


def test_prompt_v8_defines_the_conversation_fields() -> None:
    """Fails if extract_claims_v8 loses the definitions the policy relies on, or their Hindi
    and Hinglish examples."""
    system = load_prompt("extract_claims_v9").text
    for field in (
        "requested_person:",
        "requested_person_known:",
        "declined_message:",
        "wants_callback:",
        "caller_said_goodbye:",
    ):
        assert field in system
    for example in ("Aarav ko phone do", "कोई message नहीं है", "chalo bye"):
        assert example in system


@pytest.mark.parametrize("named", ["Asha", "asha ji", "Asha Rao", "Rao madam"])
async def test_owner_named_as_the_person_wanted_is_a_call_for_the_owner(named: str) -> None:
    """Fails if the model naming the owner ("is Meera available?") as `requested_person`
    makes the receptionist ask a colleague "you're asking for Meera, right?" before ringing
    (golden run 2026-11-18)."""
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [screened(requested_person=named, requested_person_known=True)]
        }
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn(f"Is {named} available?"), caller_file()
    )
    assert result.claim.intent.requested_person is None
    assert result.claim.intent.requested_person_known is False


async def test_someone_else_sharing_no_owner_name_is_kept() -> None:
    """Fails if the owner-name guard drops a genuinely different person ("Aarav Rao" shares
    only the surname with owner Asha Rao)."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened(requested_person="Aarav Rao")]})
    result = await (await _screener(model, await _stores())).screen(
        1, _turn("Aarav Rao hai?"), caller_file()
    )
    assert result.claim.intent.requested_person == "Aarav Rao"


@pytest.mark.parametrize(
    ("quote", "grounded"),
    [
        ("Where do I leave the order?", True),
        ("Where do I leave these documents?", False),
        (None, False),
    ],
)
async def test_dropoff_needs_current_caller_evidence(quote: str | None, grounded: bool) -> None:
    """A real drop-off request needs no summary; an invented or old quote grants nothing."""
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                screened(
                    name="Ravi",
                    purpose=PurposeCategory.DELIVERY,
                    purpose_summary="",
                    has_concrete_reason=False,
                    delivery_dropoff_quote=quote,
                )
            ]
        }
    )
    transcript = [
        TranscriptLine(Speaker.CALLER, "Where do I leave these documents?", "en"),
        *_turn("I'm Ravi from Swiggy. Where do I leave the order?"),
    ]
    result = await (await _screener(model, await _stores())).screen(1, transcript, caller_file())
    assert result.claim.intent.delivery_dropoff_requested is grounded
    assert result.claim.intent.has_concrete_reason is grounded
    assert len(model.structured_calls) == 1


async def test_ambiguous_rider_needs_no_model_adjudication_for_dropoff() -> None:
    """A first name that matches two contacts must not delay a public drop-off answer."""
    question = "Where do I leave the food delivery?"
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                screened(
                    name="Rahul",
                    purpose=PurposeCategory.DELIVERY,
                    purpose_summary="",
                    has_concrete_reason=False,
                    delivery_dropoff_quote=question,
                    request_resolved=True,
                )
            ]
        }
    )
    result = await (await _screener(model, await _stores())).screen(
        1, _turn(f"I'm Rahul. {question}"), caller_file()
    )
    assert result.identity.status is IdentityStatus.AMBIGUOUS
    assert result.claim.intent.delivery_dropoff_requested
    assert result.identity.verification is Verification.CLAIMED_UNVERIFIED
    assert not result.claim.intent.request_resolved
    assert len(model.structured_calls) == 1


async def test_owner_ring_override_still_adjudicates_ambiguous_rider() -> None:
    """A rule authorizing a ring retains the existing identity path for the handoff."""
    question = "Where do I leave the food delivery?"
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                screened(
                    name="Rahul", purpose=PurposeCategory.DELIVERY, delivery_dropoff_quote=question
                ),
                Adjudication(
                    verdict="ambiguous", chosen_display_name=None, reason="First name only"
                ),
            ]
        }
    )
    file = replace(
        caller_file(), number_rules=(rule(scope=RuleScope.NUMBER, action=RuleAction.ALWAYS_RING),)
    )
    await (await _screener(model, await _stores())).screen(1, _turn(f"I'm Rahul. {question}"), file)
    assert len(model.structured_calls) == 2


async def test_sparse_screener_merges_only_accepted_call_facts() -> None:
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [
                SparseClaimEdits.from_update(update)
                for update in [
                    SparseClaimUpdate(
                        name="Dev",
                        surname="Shah",
                        purpose=PurposeCategory.DELIVERY,
                        requests=["otp_or_code"],
                        urgency="now",
                        flags=["needs_owner", "has_concrete_reason"],
                        signals=["request_resolved"],
                    ),
                    SparseClaimUpdate(),
                    SparseClaimUpdate(
                        surname="",
                        requests=[],
                        urgency=Urgency.NONE,
                        flags=[],
                        delivery_dropoff_quote="Where do I leave the food?",
                    ),
                    SparseClaimUpdate(),
                ]
            ]
        }
    )
    screener = await _screener(model, await _stores())
    first = await screener.screen(1, _turn("Dev Shah. I need the OTP."), caller_file())
    second = await screener.screen(2, _turn("One second."), caller_file(), prior=first.claim.raw)
    assert second.claim.raw.surname == "Shah"
    assert second.claim.raw.needs_owner
    assert not second.claim.raw.request_resolved
    assert '"requests": ["otp_or_code"]' in model.structured_calls[1].user

    corrected = await screener.screen(
        3, _turn("Where do I leave the food?"), caller_file(), prior=second.claim.raw
    )
    assert corrected.claim.raw.surname is None
    assert not corrected.claim.raw.requests
    assert not corrected.claim.raw.needs_owner
    assert corrected.claim.raw.urgency is Urgency.NONE
    assert corrected.claim.raw.delivery_dropoff_requested
    assert corrected.claim.raw.has_concrete_reason

    fresh = await screener.screen(1, _turn("Good morning."), caller_file())
    assert fresh.claim.raw.name is None
    assert fresh.claim.raw.purpose is PurposeCategory.UNKNOWN
    assert model.structured_calls[-1].user.startswith("Stored caller facts: {}")
    assert all(request.schema is SparseClaimEdits for request in model.structured_calls)


@pytest.mark.parametrize(
    "edits",
    [
        [ClaimEdit(field="signals", value=["delivery_dropoff_quote"])],
        [ClaimEdit(field="name", value="Dev"), ClaimEdit(field="name", value="Ravi")],
    ],
)
async def test_invalid_sparse_edits_are_reported_as_invalid_output(edits: list[ClaimEdit]) -> None:
    model = FakeChatModel(structured={ModelRole.SCREENER: [SparseClaimEdits(edits=edits)]})
    screener = await _screener(model, await _stores())
    with pytest.raises(ScreenerError) as failure:
        await screener.screen(1, _turn("Hello"), caller_file())
    assert failure.value.stage is ev.ScreenerStage.INVALID_OUTPUT
