"""The pre-speech guard: a Responder sentence must keep to the decision's response contract.

The policy decides what a reply may ask, offer and promise (`Directive.questions`,
`Directive.offers`, `Directive.allowed_commitments`); the Responder only words it. Live evals
(2026-11-18) showed the Responder overriding correct decisions: promising "she'll call you",
re-offering a refused message, asking for a name in a closing line. This guard checks each
sentence before it is spoken. Pure and lexical (English, Hindi, Hinglish), so it adds no model
call and no latency on the speaking path. It errs towards letting a sentence through: a miss
is caught by the evals; a false block only swaps in the goal's fixed line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from receptionist.core.directive import Directive, Offer, Question


class Violation(StrEnum):
    CALLBACK_PROMISE = "callback_promise"  # "she'll call you back": never authorised
    UNAUTHORISED_OFFER = "unauthorised_offer"  # offering a message/call back not in the contract
    PROHIBITED_NAME_ASK = "prohibited_name_ask"  # asking for a name the contract doesn't allow


@dataclass(frozen=True)
class GuardResult:
    violation: Violation | None
    offer: Offer | None = None  # which offer, for an unauthorised offer

    @property
    def ok(self) -> bool:
        return self.violation is None


OK = GuardResult(None)

# A question: a question mark, or a Hindi/Hinglish interrogative or request-to-tell.
_QUESTION = re.compile(
    r"\?|\bक्या\b|\bkya\b|बताइए|बताएँगे|बताएंगे|बता दीजिए|बताइये|\bbataiye\b|\bbatao\b|\bbata do\b"
)
_NAME_WORD = re.compile(r"\bname\b|\bnaam\b|नाम")
_NAME_ASK_CUE = re.compile(
    r"\byour\b|\bmay i\b|\bcould i\b|\bcan i\b|आपका|आपकी|\baapka\b|तुम्हारा|\btumhara\b"
)
# An offer: asking whether to take or pass something on, or saying it can.
_OFFER_ASK = re.compile(  # an offer on its own
    r"\bwould you like\b|\bdo you want\b|\bshall i\b|\bshould i\b|\bcan i\b|\bmay i\b|"
    r"\bwant me to\b|क्या मैं|\bkya main\b|\bkya mai\b"
)
_OFFER_CAN = re.compile(  # "I can …": an offer when about a message or call back
    r"\bi can(?!'t|not| not)\b|(?:सकती|सकता|\bsakti|\bsakta)\s*(?:हूँ|हूं|\bhoon\b|\bhun\b)"
)
_NEGATED_HI = re.compile(r"नहीं|\bnahi\b|\bnahin\b|\bnhi\b")
_OFFER_WANT = re.compile(  # "(would) you want …": an offer only in a question
    r"चाहेंगे|चाहेंगी|चाहते|चाहती|\bchahenge\b|\bchahte\b|\bchahti\b"
)
_MESSAGE_WORD = re.compile(r"\bmessage\b|मैसेज|संदेश|\bsandesh\b")
_CALLBACK_WORD = re.compile(r"call ?back|callback|कॉल ?बैक|वापस कॉल|\bwapas call\b")
# Promising that someone will call: future "will call / get back / contact".
_PROMISE = re.compile(
    r"(?:'ll|\bwill)\s+(?:call|ring|phone|contact)\s+you\b|\bcall you back\b|"
    r"\bget back to you\b|"
    r"(?:कॉल|फ़ोन|फोन|संपर्क)\s*(?:कर\s*)?(?:करेंगी|करेंगे|करेगी|करेगा|कर लेंगी|कर लेंगे)|"
    r"\bcall (?:karegi|karenge|karega|kar legi|kar lenge)\b|\bcontact (?:karegi|karenge)\b"
)
_NEGATION = re.compile(
    r"\bcan't promise\b|\bcannot promise\b|\bnot sure\b|\bno guarantee\b|वादा नहीं|"
    r"नहीं कह सकती|नहीं कह सकता|\bpromise nahi\b|"
    r"\b(?:nahi|nahin|nhi)\s+(?:keh|kah|bata)\s+(?:sakti|sakta)\b"
)


# A disclaimer in one clause must not excuse an affirmative promise in another.
_PROMISE_CLAUSE = re.compile(r"[.!?।;\n]|\bbut\b|\blekin\b|लेकिन|,\s*\bpar\b")


def check_sentence(sentence: str, directive: Directive) -> GuardResult:
    """Whether `sentence` keeps to `directive`'s response contract (first violation found)."""
    text = sentence.casefold().replace("\u2019", "'")
    if any(
        _PROMISE.search(clause) and not _NEGATION.search(clause)
        for clause in _PROMISE_CLAUSE.split(text)
    ):
        return GuardResult(Violation.CALLBACK_PROMISE)
    is_question = bool(_QUESTION.search(text))
    if (
        is_question
        and _NAME_WORD.search(text)
        and _NAME_ASK_CUE.search(text)
        and Question.NAME not in directive.questions
    ):
        return GuardResult(Violation.PROHIBITED_NAME_ASK)
    can = _OFFER_CAN.search(text)
    # "नहीं दे सकती हूँ" / "nahi de sakti hoon" states a limit, not an offer.
    negated_can = can is not None and bool(_NEGATED_HI.search(text[: can.start()][-25:]))
    is_offer = bool(
        _OFFER_ASK.search(text)
        or (can and not negated_can)
        or (is_question and _OFFER_WANT.search(text))
    )
    if is_offer:
        for offer, words in ((Offer.CALLBACK, _CALLBACK_WORD), (Offer.MESSAGE, _MESSAGE_WORD)):
            if words.search(text) and offer not in directive.offers:
                return GuardResult(Violation.UNAUTHORISED_OFFER, offer)
    return OK


_UNPERFORMED_ACTION = re.compile(
    r"\b(?:i'll|i will|i've|i have)\s+(?:now\s+)?"
    r"(?:put you through|connect you|ring (?:her|him|them|the owner)|"
    r"pass (?:that|it|this|your message|the message) (?:on|along)|"
    r"save(?:d)? (?:your|the) message)\b|"
    r"मैसेज\s*(?:पहुँचा|पहुंचा|भेज)\s*(?:देंगे|दूंगी|दूँगी|दूंगा|दूँगा)|"
    r"आपको\s*(?:अभी\s*)?जोड़\s*(?:रहे|रही|देंगे|दूँगी)"
)
_UNAPPROVED_DROPOFF = re.compile(
    r"\b(?:leave|drop off|hand) (?:it|the food|the order|the (?:parcel|package)) "
    r"(?:at|with|to|in|outside|by)\b|"
    r"(?:पर|के पास|को)\s*(?:रख|छोड़|दे)\s*(?:दीजिए|दें|दो)",
)


def allows_continuation(speech: str, *, delivery_location_blocked: bool) -> bool:
    """Reject common claims of effects that a continue turn cannot perform."""
    text = speech.casefold().replace("\u2019", "'")
    if _UNPERFORMED_ACTION.search(text) or any(
        _PROMISE.search(clause) and not _NEGATION.search(clause)
        for clause in _PROMISE_CLAUSE.split(text)
    ):
        return False
    return not (delivery_location_blocked and _UNAPPROVED_DROPOFF.search(text))
