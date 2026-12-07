"""The policy engine's instruction to the Responder for its next utterance: what to say.
What the call does (ring, end) is the decision's actions (`core.policy_input`)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

DISCLOSABLE_ITEMS = frozenset({"delivery_instructions", "delivery_faq"})


class Goal(StrEnum):
    LEARN_IDENTITY = "learn_identity"
    LEARN_PURPOSE = "learn_purpose"
    DISAMBIGUATE_IDENTITY = "disambiguate_identity"
    CONFIRM_NEW_NUMBER = "confirm_new_number"
    GIVE_DELIVERY_INSTRUCTIONS = "give_delivery_instructions"
    TAKE_MESSAGE = "take_message"
    HOLD_FOR_OWNER = "hold_for_owner"
    CONNECTING = "connecting"
    OWNER_UNAVAILABLE_TAKE_MESSAGE = "owner_unavailable_take_message"
    DECLINE_POLITELY = "decline_politely"
    END_CALL = "end_call"
    HANDLE_SILENCE = "handle_silence"
    ACKNOWLEDGE_REPEAT_CALLER = "acknowledge_repeat_caller"
    REJECT_BLOCKED = "reject_blocked"
    ACKNOWLEDGE = "acknowledge"
    CONFIRM_NAME = "confirm_name"  # "Sorry, was that Rohit?" (identity design §3.7)
    MESSAGE_SAVED = "message_saved"  # brief acknowledgement after a durable save
    MESSAGE_BUSY = "message_busy"
    MESSAGE_FOLLOWUP = "message_followup"  # the message is already saved
    NEUTRAL_CLOSE = "neutral_close"  # high risk: pass it on calmly, then end
    # The caller asked for someone who isn't the owner or a known family member: say whose
    # phone this is and ask once who they are trying to reach.
    CLARIFY_RECIPIENT = "clarify_recipient"
    # The caller wants to talk, not leave a message (or asked for a callback, or for a family
    # member): explain that they can't be put through, and take or confirm a callback request.
    CALLBACK_REQUEST = "callback_request"
    # The caller turned down every option offered (message, call back): end with a fixed line
    # that promises, offers and asks nothing (the Responder kept re-offering, 2026-11-18).
    OPTIONS_DECLINED = "options_declined"
    # Message was selected but the caller gave nothing worth passing on: a fixed "thank you
    # for calling, goodbye"; nothing saved, only the post-call summary (owner, 2026-11-19).
    NO_MESSAGE_CLOSE = "no_message_close"


class Commitment(StrEnum):
    PASS_MESSAGE_ON = "pass_message_on"  # only with a saved message (disclosure-and-trust)
    RING_OWNER = "ring_owner"
    SHARE_DELIVERY_INSTRUCTIONS = "share_delivery_instructions"
    END_CALL = "end_call"


class Question(StrEnum):
    """What a reply may ask the caller. The response contract: anything else is a decision
    the Responder may not make (2026-11-18: it asked for names when told to close)."""

    NAME = "name"
    PURPOSE = "purpose"
    RECIPIENT = "recipient"  # who they are trying to reach
    CALLBACK_NUMBER = "callback_number"
    CONFIRMATION = "confirmation"  # whether instructions resolved it
    ADDITIONS = "additions"  # anything to add to what will be passed on
    CALLBACK_CHOICE = "callback_choice"  # whether they'd like a call back


class Offer(StrEnum):
    """What a reply may offer the caller (the response contract)."""

    MESSAGE = "message"
    CALLBACK = "callback"  # to pass on a call-back request (never to promise a call)


@dataclass(frozen=True)
class Directive:
    """The policy's decision for one reply: the authoritative response contract. The
    Responder chooses only wording and language; it may ask only `questions`, offer only
    `offers` and promise only `allowed_commitments` (enforced before speech by
    `core/speech_guard.py`)."""

    goal: Goal
    say_hint: str
    allowed_commitments: frozenset[Commitment]
    disclosable: frozenset[str]
    questions: frozenset[Question] = frozenset()
    offers: frozenset[Offer] = frozenset()

    def __post_init__(self) -> None:
        unknown = self.disclosable - DISCLOSABLE_ITEMS
        if unknown:
            raise ValueError(
                f"disclosable may only contain {sorted(DISCLOSABLE_ITEMS)}, got {sorted(unknown)}"
            )
