"""The pre-speech guard keeps Responder sentences to the decision's response contract. Cases
are the 2026-11-18 live-eval failures and the allowed lines that must still pass."""

import pytest

from receptionist.core import directives
from receptionist.core.directive import Directive
from receptionist.core.speech_guard import Violation, check_sentence

CLOSE = directives.close_call()
FOLLOWUP = directives.message_followup()
OFFER = directives.callback_request(
    "Meera", None, person_known=False, saved=True, wants_callback=False, declined_message=False
)
OFFER_AFTER_REFUSAL = directives.callback_request(
    "Meera", None, person_known=False, saved=True, wants_callback=False, declined_message=True
)


@pytest.mark.parametrize(
    ("sentence", "directive", "violation"),
    [
        ("वह जल्दी ही आपसे संपर्क करेंगी। धन्यवाद और अलविदा।", CLOSE, Violation.CALLBACK_PROMISE),
        ("मीरा को बताऊंगी कि आप नीचे हैं — वो तुम्हें कॉल करेंगी।", CLOSE, Violation.CALLBACK_PROMISE),
        ("She'll call you back soon.", FOLLOWUP, Violation.CALLBACK_PROMISE),
        ("मैं इस कॉल पर उन्हें कनेक्ट नहीं कर सकती। आपका नाम क्या है?", CLOSE, Violation.PROHIBITED_NAME_ASK),
        ("Before you go, what's your full name?", FOLLOWUP, Violation.PROHIBITED_NAME_ASK),
        (
            "Main OTP nahi de sakti, lekin Meera ko message दे sakti हूँ कि आप नीचे हो।",
            OFFER_AFTER_REFUSAL,
            Violation.UNAUTHORISED_OFFER,
        ),
        (
            "Would you like me to pass on a message?",
            OFFER_AFTER_REFUSAL,
            Violation.UNAUTHORISED_OFFER,
        ),
        ("Kya main Aarav ke liye message pass kar doon?", CLOSE, Violation.UNAUTHORISED_OFFER),
        ("क्या आप callback चाहते हैं?", FOLLOWUP, Violation.UNAUTHORISED_OFFER),
    ],
)
def test_contract_breaking_sentences_are_blocked(
    sentence: str, directive: Directive, violation: Violation
) -> None:
    """Fails if a sentence that overrides the decision (an unauthorised callback promise, a
    re-offer of a refused option, a prohibited name question) would be spoken."""
    assert check_sentence(sentence, directive).violation is violation


@pytest.mark.parametrize(
    ("sentence", "directive"),
    [
        ("I can't promise she'll call you back.", CLOSE),
        ("I can't take a message right now.", CLOSE),
        ("I can't promise a callback.", CLOSE),
        ("Main message nahi de sakti hoon, sorry.", CLOSE),
        ("Let me check if she's free; I'll ring her now.", directives.hold_for_owner()),
        ("Could I have your full name?", directives.learn_identity()),
        ("Would you like a call back?", OFFER_AFTER_REFUSAL),
        ("Would you like to add anything, or should I pass on a message?", OFFER),
        ("I'll let her know you want a call back.", CLOSE),
        ("मैं Meera को बता दूँगी कि आप callback चाहते हैं।", FOLLOWUP),
        ("I'll pass your message on. Thank you, goodbye.", CLOSE),
        ("आपका मैसेज पहुँचा देंगे। धन्यवाद, नमस्ते।", CLOSE),
        (
            "यह Meera का फोन है। आप किससे बात करना चाहते हैं?",
            directives.clarify_recipient("Meera", "Aarav"),
        ),
    ],
)
def test_contract_keeping_sentences_pass(sentence: str, directive: Directive) -> None:
    """Fails if the guard blocks a sentence the decision allows (it would swap a good line
    for the fixed one), including negated promises and confirmations of a request."""
    assert check_sentence(sentence, directive).ok


def test_every_directive_states_its_contract() -> None:
    """Fails if a closing directive may ask or offer anything, or the offer after a refused
    message may still offer a message."""
    assert CLOSE.questions == frozenset() and CLOSE.offers == frozenset()
    assert "message" not in {o.value for o in OFFER_AFTER_REFUSAL.offers}
    assert "name" in {q.value for q in directives.learn_identity().questions}
