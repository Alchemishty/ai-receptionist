"""The greeting, built from fixed switches (design §6.8), and the abort apology (§7.8).

The fixed pickup is followed by the disclosure before the receptionist asks a question or
helps the caller. The greeting never states the owner's availability (spec A5).
"""

from __future__ import annotations

from receptionist.core.fixed_lines import first_name, fixed_lines, is_hindi
from receptionist.core.models import CallerFile, OwnerProfile
from receptionist.core.triage.grant import CallbackGreeting

PICKUP_HELLO = "Hello?"

GENERIC_INTERNAL_ERROR_EN = "Sorry, something went wrong on my side. Please call again."
_INTERNAL_ERROR_HI = "माफ़ कीजिए, मेरी तरफ़ से कुछ गड़बड़ हो गई। कृपया दोबारा कॉल करें।"


def after_pickup(text: str) -> str:
    """The stored introduction, allowing the current and legacy pickup wording."""
    text = text.strip().casefold()
    for pickup in ("hello?", "hi,", "नमस्ते,"):
        if text.startswith(pickup):
            return text[len(pickup) :].lstrip()
    return text


def error_disclosure(owner: OwnerProfile | None, language: str) -> str:
    if owner is not None:
        return fixed_lines(language, owner).disclosure_sentence
    return "यह एक AI असिस्टेंट है।" if is_hindi(language) else "This is an AI assistant."


def internal_error_line(language: str) -> str:
    """The abort apology. Needs no owner profile, so an abort before the caller file still
    speaks. English unless the language is Hindi."""
    return _INTERNAL_ERROR_HI if is_hindi(language) else GENERIC_INTERNAL_ERROR_EN


def greeting(caller_file: CallerFile, callback: CallbackGreeting, language: str) -> str:
    """Disclosure plus opener for the preview and handoffs already authorized on pickup."""
    disclosure = fixed_lines(language, caller_file.owner).disclosure_sentence
    return f"{disclosure} {opening_line(caller_file, callback, language)}"


def opening_line(caller_file: CallerFile, callback: CallbackGreeting, language: str) -> str:
    """An opening question, or hold wording when there is an authorized ring."""
    owner = first_name(caller_file.owner.spoken_name)
    known = caller_file.contact is not None
    if is_hindi(language):
        if callback is CallbackGreeting.RING_AGAIN:
            return f"फिर से {owner} को कॉल लगा रहे हैं। कृपया लाइन पर रहें।"
        if callback is CallbackGreeting.ALWAYS_RING:
            return f"{owner} को कॉल लगा रहे हैं। कृपया लाइन पर रहें।"
        question = "बताइए, क्या बात है?" if known else "कौन बोल रहे हैं?"
        apology = "माफ़ कीजिए, पिछली बार कॉल कट गई थी। "
    else:
        if callback is CallbackGreeting.RING_AGAIN:
            return f"I'll try connecting you to {owner} again. Please hold."
        if callback is CallbackGreeting.ALWAYS_RING:
            return f"I'll connect you to {owner}. Please hold."
        question = "How can I help?" if known else "May I know who's calling?"
        apology = "Sorry we got cut off earlier. "
    return f"{apology}{question}" if callback is CallbackGreeting.CUT_OFF else question
