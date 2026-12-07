"""Fixed receptionist lines, in English or Hindi, with the owner's pronouns.

Besides the floor's own lines (silence goodbye, time-limit goodbye, still trying, connecting,
filler), each
`FixedLines` holds a template per `Goal` (spoken when the Responder fails, for the same goal),
closing variants for goals whose template asks a question but can also be a call's final line,
and the AI disclosure sentence. Ask templates end with
their question sentence (design §6.7). No template states an outcome that no decision
produced, such as the owner's availability.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from receptionist.core.directive import Goal
from receptionist.core.identity.consistency import ConfirmField
from receptionist.core.models import OwnerProfile

# Spoken once when a call arrives before onboarding saved an owner profile (L14): no owner name,
# pronouns or screening exist yet, so the line names nobody and promises nothing.
NOT_SET_UP_LINE = (
    "This is an AI assistant. I'm not set up to take calls yet, please try again later."
)


@dataclass(frozen=True)
class FixedLines:
    silence_goodbye: str
    still_trying: str
    connecting: str
    call_limit_goodbye: str  # the call reached its duration limit (Plan 3d)
    # Short waits. They rotate, so a caller hears no single phrase on every turn. Each must
    # read naturally before any reply, including the retry ("Sorry, I couldn't catch that")
    # and a decline, so none agrees or claims understanding ("Sure", "Got it"), and none is an
    # assent backchannel ("Mm-hmm", "जी") that could sound like "yes" to a caller's yes/no
    # question. None pretends to look something up ("Let me see", "Let me check", "देखते
    # हैं"): whatever follows, often a decline or a connection, would then sound scripted or
    # slow. The owner chose the three words (2026-11-19).
    fillers: tuple[str, ...]
    screening_retry: str
    disclosure_sentence: str
    templates: Mapping[Goal, str]
    closing_templates: Mapping[Goal, str] = field(default_factory=dict)

    def for_goal(self, goal: Goal, is_final_line: bool = False) -> str:
        """The fixed template for `goal`; for a call's final line, its closing variant if it
        has one (a template that would ask a question). Raises `KeyError` naming the goal if
        it has no template."""
        if is_final_line and goal in self.closing_templates:
            return self.closing_templates[goal]
        template = self.templates.get(goal)
        if template is None:
            raise KeyError(f"no fixed template for goal {goal.value}")
        return template

    def filler_for(self, index: int) -> str:
        """The filler for `index` (a turn index or a count), rotating through `fillers` so
        that consecutive indexes never repeat a phrase. Raises `ValueError` if there are none."""
        if not self.fillers:
            raise ValueError("FixedLines.fillers is empty")
        return self.fillers[index % len(self.fillers)]


def first_name(spoken_name: str) -> str:
    parts = spoken_name.split()
    return parts[0] if parts else spoken_name


def _english(owner: OwnerProfile) -> FixedLines:
    subject = owner.pronoun_subject.casefold()
    is_plural = subject == "they"
    subject_is = f"{subject}{"'re" if is_plural else "'s"}"
    obj = owner.pronoun_object
    delivery = owner.delivery_instructions.strip()
    templates = {
        Goal.LEARN_IDENTITY: "Could I have your full name?",
        Goal.LEARN_PURPOSE: "May I ask what it's about?",
        Goal.DISAMBIGUATE_IDENTITY: "Sorry, could you tell me your full name?",
        Goal.CONFIRM_NEW_NUMBER: "Is this the best number to reach you on?",
        Goal.GIVE_DELIVERY_INSTRUCTIONS: f"{delivery} Does that work?".strip(),
        Goal.TAKE_MESSAGE: (
            f"{first_name(owner.spoken_name)} is currently busy, but I can take a message "
            f"for {obj} if you want. What would you like to leave?"
        ),
        Goal.MESSAGE_SAVED: message_saved_line("en"),
        Goal.MESSAGE_BUSY: (
            "The owner is busy at the moment. I'll pass your message on. Thank you, goodbye."
        ),
        Goal.MESSAGE_FOLLOWUP: "Okay, I'll pass that on. Thank you, goodbye.",
        Goal.NEUTRAL_CLOSE: "I'll pass your message on. Thank you, goodbye.",
        Goal.HOLD_FOR_OWNER: f"Let me check if {subject_is} free. Please hold.",
        Goal.CONNECTING: "Connecting you now.",
        Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE: (
            f"{first_name(owner.spoken_name)} is currently busy, but I can take a message "
            f"for {obj} if you want. What would you like me to pass on?"
        ),
        Goal.DECLINE_POLITELY: "Thanks for calling, but we'll have to pass. Goodbye.",
        Goal.END_CALL: "Thanks for calling. Goodbye.",
        Goal.HANDLE_SILENCE: "Hello, are you still there?",
        Goal.ACKNOWLEDGE_REPEAT_CALLER: "Thanks for calling again. How can I help?",
        Goal.REJECT_BLOCKED: "Sorry, I can't help with this call. Goodbye.",
        Goal.ACKNOWLEDGE: "Okay, got it.",
        Goal.CONFIRM_NAME: "Sorry, could you say the name once more?",
        Goal.CLARIFY_RECIPIENT: (
            f"This is {first_name(owner.spoken_name)}'s phone. Who are you trying to reach?"
        ),
        Goal.CALLBACK_REQUEST: (
            "I can't put you through on this call, but I can pass on that you'd like a call back."
        ),
        Goal.OPTIONS_DECLINED: (
            "Understood. I can't connect you or do more on this call. Thank you, goodbye."
        ),
        Goal.NO_MESSAGE_CLOSE: "Thank you for calling. Goodbye.",
    }
    return FixedLines(
        silence_goodbye="I'll let you go now. Goodbye.",
        call_limit_goodbye=(
            "We've reached the time limit for this call. Thank you for calling. Goodbye."
        ),
        still_trying=f"Still trying {obj}, one moment please.",
        connecting="Connecting you now.",
        fillers=("Hmm.", "Okay.", "One sec."),
        screening_retry="Sorry, I couldn't catch that. Could you say that again?",
        disclosure_sentence=(
            f"This is {first_name(owner.spoken_name)}'s AI assistant, answering for {obj}."
        ),
        templates=templates,
        closing_templates={
            Goal.TAKE_MESSAGE: "Thanks for calling. Goodbye.",
            Goal.GIVE_DELIVERY_INSTRUCTIONS: "Thanks for calling. Goodbye.",
        },
    )


def _hindi(owner: OwnerProfile) -> FixedLines:
    delivery = owner.delivery_instructions.strip()
    templates = {
        Goal.LEARN_IDENTITY: "क्या आप अपना पूरा नाम बता सकते हैं?",
        Goal.LEARN_PURPOSE: "किस बारे में बात करनी है?",
        Goal.DISAMBIGUATE_IDENTITY: "माफ़ कीजिए, आपका पूरा नाम क्या है?",
        Goal.CONFIRM_NEW_NUMBER: "क्या आपसे इसी नंबर पर बात हो सकती है?",
        Goal.GIVE_DELIVERY_INSTRUCTIONS: f"{delivery} क्या इससे काम हो जाएगा?",
        Goal.TAKE_MESSAGE: (
            f"{first_name(owner.spoken_name)} अभी व्यस्त हैं। आप चाहें तो उनके लिए "
            "मैसेज ले लेते हैं। क्या बताना चाहेंगे?"
        ),
        Goal.MESSAGE_SAVED: message_saved_line("hi"),
        Goal.MESSAGE_BUSY: "अभी व्यस्त हैं। आपका मैसेज पहुँचा देंगे। धन्यवाद, नमस्ते।",
        Goal.MESSAGE_FOLLOWUP: "ठीक है, ये बात भी पहुँचा देंगे। धन्यवाद, नमस्ते।",
        Goal.NEUTRAL_CLOSE: "आपका मैसेज पहुँचा देंगे। धन्यवाद, नमस्ते।",
        Goal.HOLD_FOR_OWNER: "एक पल रुकिए, देखते हैं कि वो बात कर सकते हैं या नहीं।",
        Goal.CONNECTING: "आपको अभी जोड़ रहे हैं।",
        Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE: (
            f"{first_name(owner.spoken_name)} अभी व्यस्त हैं। आप चाहें तो उनके लिए "
            "मैसेज ले लेते हैं। क्या बताना चाहेंगे?"
        ),
        Goal.DECLINE_POLITELY: "कॉल करने के लिए धन्यवाद, लेकिन अभी इसकी ज़रूरत नहीं है। नमस्ते।",
        Goal.END_CALL: "कॉल करने के लिए धन्यवाद। नमस्ते।",
        Goal.HANDLE_SILENCE: "हैलो, क्या आप लाइन पर हैं?",
        Goal.ACKNOWLEDGE_REPEAT_CALLER: "दोबारा कॉल करने के लिए धन्यवाद। बताइए, क्या बात है?",
        Goal.REJECT_BLOCKED: "माफ़ कीजिए, इस कॉल पर बात नहीं हो पाएगी। नमस्ते।",
        Goal.ACKNOWLEDGE: "ठीक है, समझ गए।",
        Goal.CLARIFY_RECIPIENT: (
            f"यह {first_name(owner.spoken_name)} का फ़ोन है। आप किससे बात करना चाहते हैं?"
        ),
        Goal.CALLBACK_REQUEST: (
            "इस कॉल पर आपको जोड़ नहीं पाएँगे, लेकिन आप call back चाहते हैं, ये बात आगे पहुँचा सकते हैं।"
        ),
        Goal.OPTIONS_DECLINED: (
            "समझ गए। इस कॉल पर आपको जोड़ नहीं पाएँगे, और इससे ज़्यादा कुछ नहीं कर पाएँगे। धन्यवाद, नमस्ते।"
        ),
        Goal.NO_MESSAGE_CLOSE: "कॉल करने के लिए धन्यवाद। नमस्ते।",
        Goal.CONFIRM_NAME: "माफ़ कीजिए, नाम एक बार फिर बताएँगे?",
    }
    return FixedLines(
        silence_goodbye="ठीक है, फिर बात करते हैं। नमस्ते।",
        call_limit_goodbye="इस कॉल का समय पूरा हो गया है। कॉल करने के लिए धन्यवाद। नमस्ते।",
        still_trying="बस एक पल, कोशिश जारी है।",
        connecting="आपको अभी जोड़ रहे हैं।",
        fillers=("हम्म।", "ओके।", "एक सेकंड।"),
        screening_retry="माफ़ कीजिए, समझ नहीं आया। क्या आप दोबारा बता सकते हैं?",
        disclosure_sentence=(
            f"यह {first_name(owner.spoken_name)} का AI असिस्टेंट है, जो उनकी ओर से जवाब दे रहा है।"
        ),
        templates=templates,
        closing_templates={
            Goal.TAKE_MESSAGE: "कॉल करने के लिए धन्यवाद। नमस्ते।",
            Goal.GIVE_DELIVERY_INSTRUCTIONS: "कॉल करने के लिए धन्यवाद। नमस्ते।",
        },
    )


def confirm_name_line(heard_spoken: str, field: ConfirmField, language: str) -> str:
    """The fixed confirmation (design §3.7). Its question is its only sentence, so it is
    made once heard in full. `field` is accepted for the company form, which says the same."""
    del field  # names and companies are confirmed with the same words
    if is_hindi(language):
        return f"माफ़ कीजिए, क्या वो {heard_spoken} था?"
    return f"Sorry, was that {heard_spoken}?"


def message_saved_line(language: str) -> str:
    """Acknowledge a durable message without reading internal records or phone numbers."""
    if is_hindi(language):
        return "आपका मैसेज पहुँचा देंगे। धन्यवाद, नमस्ते।"
    return "I'll pass your message on. Thank you, goodbye."


def is_hindi(language: str) -> bool:
    return language.casefold().startswith("hi")


def fixed_lines(language: str, owner: OwnerProfile) -> FixedLines:
    """Lines for the caller's language; Hindi for 'hi', English otherwise."""
    return _hindi(owner) if is_hindi(language) else _english(owner)
