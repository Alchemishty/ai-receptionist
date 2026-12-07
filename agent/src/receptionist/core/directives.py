"""Builders for the directives the policy engine issues. A builder grants only its goal's
own commitments; the guards add `PASS_MESSAGE_ON` exactly when a message is saved."""

from __future__ import annotations

from receptionist.core.directive import Commitment, Directive, Goal, Offer, Question
from receptionist.core.identity.consistency import ConfirmField
from receptionist.core.triage.types import HoldEnd, PendingKind

_END = Commitment.END_CALL


_N, _P = Question.NAME, Question.PURPOSE
# Each goal's response contract unless its builder says otherwise: what it may ask and offer.
_QUESTIONS: dict[Goal, frozenset[Question]] = {
    Goal.LEARN_IDENTITY: frozenset({_N}),
    Goal.DISAMBIGUATE_IDENTITY: frozenset({_N}),
    Goal.CONFIRM_NAME: frozenset({_N}),
    Goal.LEARN_PURPOSE: frozenset({_P}),
    Goal.ACKNOWLEDGE_REPEAT_CALLER: frozenset({_P}),
    Goal.CONFIRM_NEW_NUMBER: frozenset({Question.CALLBACK_NUMBER}),
    Goal.GIVE_DELIVERY_INSTRUCTIONS: frozenset({Question.CONFIRMATION}),
    Goal.TAKE_MESSAGE: frozenset({_N, _P}),  # at most; `take_message` narrows it to what's missing
    Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE: frozenset({_N, _P, Question.ADDITIONS}),
    Goal.CLARIFY_RECIPIENT: frozenset({Question.RECIPIENT}),
}
_OFFERS: dict[Goal, frozenset[Offer]] = {
    Goal.TAKE_MESSAGE: frozenset({Offer.MESSAGE}),
    Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE: frozenset({Offer.MESSAGE}),
}


def goal_contract(goal: Goal) -> tuple[frozenset[Question], frozenset[Offer]]:
    """A goal's response contract as recorded decisions can rebuild it (only the goal is
    stored). Exact for questions, except a message offer, which asks only for what the message
    lacks (given at most); a callback offer may also offer a message unless the caller refused
    one, so its offers are given at most."""
    if goal is Goal.CALLBACK_REQUEST:
        return (
            frozenset({Question.CALLBACK_CHOICE, Question.ADDITIONS}),
            frozenset({Offer.CALLBACK, Offer.MESSAGE}),
        )
    return _QUESTIONS.get(goal, frozenset()), _OFFERS.get(goal, frozenset())


def build(
    goal: Goal,
    say_hint: str,
    commitments: frozenset[Commitment] = frozenset(),
    disclosable: frozenset[str] = frozenset(),
    ends_call: bool = False,
    questions: frozenset[Question] | None = None,
    offers: frozenset[Offer] | None = None,
) -> Directive:
    """A directive with its response contract: the goal's questions and offers unless given
    (none for a goal not listed: a closing or acknowledgement asks and offers nothing)."""
    allowed = commitments | ({_END} if ends_call else frozenset())
    return Directive(
        goal,
        say_hint,
        allowed,
        disclosable,
        _QUESTIONS.get(goal, frozenset()) if questions is None else questions,
        _OFFERS.get(goal, frozenset()) if offers is None else offers,
    )


def hold_for_owner(hint: str = "Say you'll check if they're free; ask them to hold.") -> Directive:
    return build(Goal.HOLD_FOR_OWNER, hint, frozenset({Commitment.RING_OWNER}))


def take_message(*, name_missing: bool = False) -> Directive:
    """Offer to take a message, asking only for what it lacks: what it's about, and the
    caller's name while that can still be asked. The calling number is the callback, so no
    number is asked for (owner, 2026-11-19)."""
    missing = "their name and what it's about" if name_missing else "what it's about"
    return build(
        Goal.TAKE_MESSAGE,
        f"Ask only for what the message still lacks: {missing}. "
        "Don't promise to pass anything on yet.",
        questions=frozenset({_N, _P}) if name_missing else frozenset({_P}),
    )


def no_message_close() -> Directive:
    """Message was selected but the caller gave nothing worth passing on: thank them and end.
    Nothing is saved; the owner sees only the post-call summary (owner, 2026-11-19)."""
    return build(
        Goal.NO_MESSAGE_CLOSE,
        "Say only: thank you for calling, goodbye. Don't say anything will be passed on.",
        ends_call=True,
    )


def message_saved() -> Directive:
    return build(Goal.MESSAGE_SAVED, "Briefly acknowledge that the message will be passed on.")


def message_followup(*, busy: bool = False) -> Directive:
    hint = (
        "The owner is busy at the moment. Say the message will be passed on."
        if busy
        else "The message is saved. Briefly acknowledge any added details. Answer simple questions "
        "only from approved information. If asked when the owner will call back, say you "
        "cannot promise a time but will let the owner know. Do not prolong the call or ask "
        "whether there is anything else. Never read the summary or phone number aloud."
    )
    return build(Goal.MESSAGE_BUSY if busy else Goal.MESSAGE_FOLLOWUP, hint)


def neutral_close() -> Directive:
    return build(
        Goal.NEUTRAL_CLOSE,
        "Calmly say you'll pass the message on, then say goodbye. Don't accuse or argue.",
        ends_call=True,
    )


def close_call() -> Directive:
    return build(Goal.END_CALL, "Thank them and say goodbye in one short line.", ends_call=True)


def decline_politely() -> Directive:
    return build(
        Goal.DECLINE_POLITELY,
        "Politely say they're not interested and ask them to stop calling; say goodbye.",
        ends_call=True,
    )


def decline_wrong_recipient(owner_first_name: str, person: str) -> Directive:
    """A declined call that was for someone not on the owner's contacts: say kindly whose
    phone this is; never tell a wrong-number caller to stop calling."""
    return build(
        Goal.DECLINE_POLITELY,
        "Respond first to what they just said. "
        f"Say kindly that this is {owner_first_name}'s phone, not {person}'s, so you can't reach "
        f"{person} or pass anything on to {person} from here. Promise nothing; don't ask them "
        "to stop calling. Say goodbye.",
        ends_call=True,
    )


def give_delivery_instructions(*, followup: bool = False) -> Directive:
    return build(
        Goal.GIVE_DELIVERY_INSTRUCTIONS,
        (
            "Answer the latest question from the approved instructions or FAQ. Do not repeat "
            "instructions already heard. Check whether this resolves the problem."
            if followup
            else "Give the approved delivery instructions and answer from the FAQ; ask whether "
            "this resolves the request. Do not say goodbye until they affirm it worked."
        ),
        frozenset({Commitment.SHARE_DELIVERY_INSTRUCTIONS}),
        frozenset({"delivery_instructions", "delivery_faq"}),
    )


def learn_delivery_request() -> Directive:
    return build(Goal.LEARN_PURPOSE, "Ask how you can help with the delivery.")


def learn_purpose() -> Directive:
    return build(Goal.LEARN_PURPOSE, "Gently ask what the call is regarding.")


def learn_identity() -> Directive:
    return build(
        Goal.LEARN_IDENTITY,
        "Ask who's calling, warmly and briefly, as an open question ('Haan ji, kaun bol rahe "
        "hain?'); a name or what it's about both answer it.",
    )


def disambiguate_identity() -> Directive:
    return build(
        Goal.DISAMBIGUATE_IDENTITY,
        "Ask an open question to tell which person they are (e.g. 'Rahul who?'). "
        "Never list or hint at names you know.",
    )


def owner_unavailable(hold_end: HoldEnd, *, message_saved: bool = False) -> Directive:
    """A failed Ring offers Message and preserves any reason already given."""
    if hold_end not in (HoldEnd.OWNER_DECLINED, HoldEnd.TIMED_OUT):
        raise ValueError(f"message fallback needs a declined/timed-out ring, got {hold_end}")
    hint = "Say you could not connect them just now. "
    hint += (
        "Say you will pass on what they have told you and offer a chance to add a message."
        if message_saved
        else "Offer to take a message."
    )
    return build(Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE, hint)


def acknowledge_repeat_caller(pending: PendingKind) -> Directive:
    """Decision 5: an earlier message is "with the owner"; a missed call is only known."""
    if pending is PendingKind.MESSAGE:
        hint = "Tell them their earlier message is with the owner, then ask how you can help."
    else:
        hint = "Tell them the owner knows you called earlier, then ask how you can help."
    return build(Goal.ACKNOWLEDGE_REPEAT_CALLER, hint)


def reject_blocked() -> Directive:
    """Blocked company: the fixed blocked-number one-liner, then end."""
    return build(Goal.REJECT_BLOCKED, "Fixed blocked line.", ends_call=True)


def confirm_name(heard_spoken: str, field: ConfirmField) -> Directive:
    """Confirm a possible mishearing back, once. Spoken as a fixed line
    (`fixed_lines.confirm_name_line`), never by the Responder."""
    what = "company" if field is ConfirmField.ORG else "name"
    return build(Goal.CONFIRM_NAME, f'Check the {what} you heard: "{heard_spoken}".')


def acknowledge() -> Directive:
    """Bridge while screening catches up: no question, no promise."""
    return build(
        Goal.ACKNOWLEDGE,
        "Briefly acknowledge what they said in a few words. Don't ask anything; promise nothing.",
    )


def clarify_recipient(owner_first_name: str, person: str) -> Directive:
    """The caller asked for someone other than the owner: say whose phone this is and ask,
    once, who they are trying to reach. The same line whether or not that person is family,
    so it reveals nothing about the owner's contacts."""
    return build(
        Goal.CLARIFY_RECIPIENT,
        f'The caller asked for "{person}", who is not {owner_first_name}. Say briefly that this '
        f"is {owner_first_name}'s phone, then ask who they are trying to reach. Don't say "
        "whether you know that person; don't take a message or promise anything.",
    )


_NO_PROMISES = (
    " Don't promise a call back, a time, or anything you can't give (such as an OTP or code)."
)


def callback_request(
    owner_first_name: str,
    person: str | None,
    *,
    person_known: bool,
    saved: bool,
    wants_callback: bool,
    declined_message: bool,
    offered: bool = False,
) -> Directive:
    """The caller has a request beyond a message (to be connected, a call back, someone
    else): say plainly why they can't be put through, acknowledge what they need, and offer
    once to pass on what they said (with additions, or a call-back request). Never ask again
    for a message they refused; promise only to pass it on, never a call back, a time or
    access to anything (such as an OTP).

    The offer (`CALLBACK_REQUEST`) waits for the caller's answer: a saved message alone does
    not complete a call with an outstanding request. Once the offer has been made, the reply
    to the caller's answer is a `MESSAGE_FOLLOWUP`, which closes once heard."""
    plainly = "say so in those words, not that anyone is unavailable or busy"
    if person is None:
        why = (
            f"Say plainly that you can't connect them to {owner_first_name} on this call, "
            f"because {owner_first_name} can't take calls right now."
        )
        passed_on = f"let {owner_first_name} know"
    elif person_known:
        why = (
            f"This is {owner_first_name}'s phone; you can't connect them to {person} or put "
            f"{person} on this call; {plainly}. You can only pass on a call-back request or a "
            f"message for {person}."
        )
        passed_on = f"pass it on for {person}"
    else:
        why = (
            f"This is {owner_first_name}'s phone, not {person}'s, and you can't connect them "
            f"to {person}; {plainly}. Don't treat {owner_first_name} and {person} as the same "
            "person."
        )
        passed_on = f"let {owner_first_name} know they called for {person}"
    if saved and wants_callback:
        then = (
            "Answer their latest question first. If they ask when a callback will happen, "
            "say explicitly that you cannot promise a time. "
            "Confirm they want a call back; don't promise when, or that it will happen. "
            f"Tell {owner_first_name} that the caller asked "
            f"{owner_first_name} to call the caller back; "
            "do not reverse who is calling whom or guarantee the callback. "
            "The Hindi meaning is: आपको वापस कॉल करने का आपका अनुरोध उन तक पहुँचा दूँगी। "
            "Then thank them and say goodbye; ask nothing."
        )
        return build(Goal.MESSAGE_FOLLOWUP, then)  # the limit was explained when offered
    if offered and declined_message and not wants_callback:
        # They refused a message and didn't take the call back offered: never offer either
        # again or say anything will be passed on.
        return build(  # spoken as a fixed line; the policy ends the call
            Goal.OPTIONS_DECLINED,
            "Fixed line: you can't connect them or do more on this call; thank them; goodbye.",
            ends_call=True,
        )
    if offered and saved:
        then = (
            "You already made the offer: don't offer a call back or a message again. Briefly "
            f"acknowledge anything they added and say you'll {passed_on} what they told you, "
            f"then thank them and say goodbye; ask nothing.{_NO_PROMISES}"
        )
        return build(Goal.MESSAGE_FOLLOWUP, then)  # the request is handled: this line closes
    if offered:
        then = (
            "You already offered a call back: don't offer it or a message again, and promise "
            "nothing. Answer briefly what they just said."
        )
        return build(Goal.MESSAGE_FOLLOWUP, f"{why} {then}")
    if saved and declined_message:
        then = (
            f"Acknowledge in a few words what they need. Say you'll {passed_on} that they "
            "called, and ask once whether they'd like a call back instead; end with that "
            f"question. They refused a message: don't ask for one.{_NO_PROMISES}"
        )
    elif saved:
        then = (
            f"Acknowledge in a few words what they need. Say you'll {passed_on} what they've "
            "told you, and ask once whether they'd like to add anything or be called back; end "
            f"with that question.{_NO_PROMISES}"
        )
    elif declined_message:
        then = (
            "Offer to pass on a request to call them back. They refused to leave a message: "
            "don't ask for one again. Promise nothing yet."
        )
    else:
        then = "Offer to pass on a call-back request or a message. Promise nothing yet."
    offers = frozenset({Offer.CALLBACK} if declined_message else {Offer.CALLBACK, Offer.MESSAGE})
    questions = frozenset(
        {Question.CALLBACK_CHOICE}
        if declined_message
        else {Question.CALLBACK_CHOICE, Question.ADDITIONS}
    )
    return build(Goal.CALLBACK_REQUEST, f"{why} {then}", questions=questions, offers=offers)
