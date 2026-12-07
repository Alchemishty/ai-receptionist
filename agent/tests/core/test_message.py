from dataclasses import replace

from receptionist.core.message import brief_from, is_complete
from receptionist.core.triage.types import MessageBrief
from tests.core.factories import CONFIG, RAHUL_SHARMA, caller_file, claims


def test_brief_names_the_caller() -> None:
    """Fails if the brief's "who" isn't, in order: the saved contact, the claimed name with
    the company, the company, or "An unknown caller"."""
    assert brief_from(caller_file(RAHUL_SHARMA), (claims(name="Ravi"),), CONFIG).who == (
        "Rahul Sharma"
    )
    named = (claims(name="Ravi", org_name="HDFC Bank"),)
    assert brief_from(caller_file(), named, CONFIG).who == "Ravi from HDFC Bank"
    assert brief_from(caller_file(), (claims(org_name="Blue Dart"),), CONFIG).who == "Blue Dart"
    assert brief_from(caller_file(), (), CONFIG).who == "An unknown caller"


def test_brief_takes_latest_confident_purpose() -> None:
    """Fails if a guessed purpose replaces a confident earlier one in the message, or the
    newest confident purpose isn't used."""
    history = (
        claims(purpose_summary="the invoice", purpose_confidence=0.9),
        claims(purpose_summary="something", purpose_confidence=0.2),
    )
    assert brief_from(caller_file(), history, CONFIG).what == "the invoice"
    later = (*history, claims(purpose_summary="the revised invoice", purpose_confidence=0.8))
    assert brief_from(caller_file(), later, CONFIG).what == "the revised invoice"
    assert brief_from(caller_file(), (), CONFIG).what == ""


def test_brief_callback_number() -> None:
    """Fails if a spoken callback number isn't preferred over the calling number, an invalid
    spoken number is used (it would be read back wrong), or a withheld caller gets one."""
    assert brief_from(caller_file(), (), CONFIG).callback_e164 == "+919990000001"
    spoken = (claims(callback_digits="9876543210"),)
    assert brief_from(caller_file(), spoken, CONFIG).callback_e164 == "+919876543210"
    garbled = (claims(callback_digits="12"),)
    assert brief_from(caller_file(), garbled, CONFIG).callback_e164 == "+919990000001"
    withheld = replace(caller_file(), number_e164=None)
    assert brief_from(withheld, (), CONFIG).callback_e164 is None


def test_message_can_be_saved_even_when_number_is_withheld() -> None:
    """Fails if a brief with no reason or no number to call back counts as complete, so the
    receptionist promises a message it can't deliver."""
    assert is_complete(MessageBrief("Ravi", "the invoice", "+919876543210"))
    assert not is_complete(MessageBrief("Ravi", "", "+919876543210"))
    assert is_complete(MessageBrief("Ravi", "the invoice", None))
