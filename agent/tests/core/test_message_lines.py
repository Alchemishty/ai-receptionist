from receptionist.core.directive import Goal
from receptionist.core.fixed_lines import fixed_lines, message_saved_line
from receptionist.core.triage.types import MessageBrief
from tests.core.factories import OWNER

BRIEF = MessageBrief("Ravi", "the invoice", "+919876543210")


def test_message_ack_never_reads_summary_or_callback() -> None:
    """A stored message must not turn into a spoken English record or digit confirmation."""
    assert message_saved_line("en") == "I'll pass your message on. Thank you, goodbye."
    assert message_saved_line("hi") == "आपका मैसेज पहुँचा देंगे। धन्यवाद, नमस्ते।"


def test_take_message_template_makes_no_promise() -> None:
    """Fails if the take-message fallback line promises to pass the message on (it is spoken
    before any message is saved)."""
    for language in ("en", "hi"):
        line = fixed_lines(language, OWNER).for_goal(Goal.TAKE_MESSAGE)
        assert "pass" not in line.casefold() and "पहुँचा" not in line


def test_not_set_up_line_discloses_ai_and_names_no_owner() -> None:
    """Fails if the before-onboarding line hides that it's an AI (disclosure) or invents an
    owner, an availability or a callback, which nothing has decided yet."""
    from receptionist.core.fixed_lines import NOT_SET_UP_LINE

    assert NOT_SET_UP_LINE == (
        "This is an AI assistant. I'm not set up to take calls yet, please try again later."
    )
    assert "AI assistant" in NOT_SET_UP_LINE
    assert not any(word in NOT_SET_UP_LINE.lower() for word in ("she", "he ", "call you back"))


def test_message_offer_fallback_names_owner_and_offers_before_asking() -> None:
    """Fails if fallback speech loses the busy context, first name or owner pronoun."""
    from dataclasses import replace

    for subject, obj in (("he", "him"), ("she", "her"), ("they", "them")):
        owner = replace(
            OWNER, spoken_name="Aditya Sharma", pronoun_subject=subject, pronoun_object=obj
        )
        for goal in (Goal.TAKE_MESSAGE, Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE):
            line = fixed_lines("en", owner).for_goal(goal)
            assert line.startswith(
                f"Aditya is currently busy, but I can take a message for {obj} if you want."
            )
            assert "Sharma" not in line
            assert line.endswith("?")
            hindi = fixed_lines("hi", owner).for_goal(goal)
            assert hindi.startswith("Aditya अभी व्यस्त हैं।")
            assert "मैसेज ले लेते हैं।" in hindi


def test_recipient_and_callback_fallbacks_exist_and_promise_nothing() -> None:
    """Fails if a Responder failure on the new goals has no fixed line (a live call would
    go silent), or the callback fallback promises a call back or says a message is saved."""
    from receptionist.core.directive import Goal
    from receptionist.core.fixed_lines import fixed_lines
    from tests.core.factories import OWNER

    for language in ("en", "hi"):
        lines = fixed_lines(language, OWNER)
        assert "Asha" in lines.for_goal(Goal.CLARIFY_RECIPIENT)
        assert lines.for_goal(Goal.OPTIONS_DECLINED, is_final_line=True)
        assert lines.for_goal(Goal.NO_MESSAGE_CLOSE, is_final_line=True)
        callback = lines.for_goal(Goal.CALLBACK_REQUEST).casefold()
        assert "will call" not in callback and "saved" not in callback
