"""Counts from the ask ledger that the policy's question limits read (spec §7.5)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from receptionist.core.directive import Goal

if TYPE_CHECKING:  # the ledger's entry type; state imports the policy, so no runtime import
    from receptionist.core.call.state import Ask


class AskStatus(StrEnum):
    """An ask's place in the ledger (runtime design §6.7); `core/call/state.py` re-exports it."""

    PENDING = "pending"  # the ask line hasn't ended yet
    MADE = "made"  # its question sentence was delivered in full
    NOT_MADE = "not_made"
    ANSWERED = "answered"
    UNANSWERED = "unanswered"


_PURPOSE = frozenset({Goal.LEARN_PURPOSE})
_IDENTITY = frozenset({Goal.LEARN_IDENTITY, Goal.DISAMBIGUATE_IDENTITY})
_RECIPIENT = frozenset({Goal.CLARIFY_RECIPIENT})
_CALLBACK = frozenset({Goal.CALLBACK_REQUEST})
_MESSAGE_OFFER = frozenset({Goal.TAKE_MESSAGE})


@dataclass(frozen=True)
class AskCounts:
    """Made asks (the question was heard, or is still playing) and unheard ones (talked over
    or failed), by kind. A name confirmation is neither (owner: never an identity question)."""

    purpose_made: int
    identity_made: int
    purpose_unheard: int
    identity_unheard: int
    recipient_made: int = 0  # "who are you trying to reach?" is asked at most once
    callback_offered: int = 0  # a call back is offered at most once
    # The offer to take a message, heard in full (a pending one doesn't count: the caller's
    # reply to a heard offer is what shows there is no message to give), and unheard ones.
    message_offers_heard: int = 0
    message_offers_unheard: int = 0


NO_ASKS = AskCounts(0, 0, 0, 0)


def ask_counts(asks: Sequence[Ask]) -> AskCounts:
    def made(goals: frozenset[Goal]) -> int:
        # A question still playing counts as made until it's known unheard, so no decision
        # or reply asks the same kind again meanwhile (tr-8 review).
        return sum(
            1 for a in asks if a.goal in goals and (a.delivered or a.status is AskStatus.PENDING)
        )

    def unheard(goals: frozenset[Goal]) -> int:
        # A pending ask hasn't finished playing yet; it's neither.
        return sum(
            1
            for a in asks
            if a.goal in goals and not a.delivered and a.status is not AskStatus.PENDING
        )

    def heard(goals: frozenset[Goal]) -> int:
        return sum(1 for a in asks if a.goal in goals and a.delivered)

    return AskCounts(
        made(_PURPOSE),
        made(_IDENTITY),
        unheard(_PURPOSE),
        unheard(_IDENTITY),
        made(_RECIPIENT),
        made(_CALLBACK),
        heard(_MESSAGE_OFFER),
        unheard(_MESSAGE_OFFER),
    )
