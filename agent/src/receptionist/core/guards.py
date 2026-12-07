"""Hard guards applied to every policy decision. No rule can override these (spec §7.5)."""

from __future__ import annotations

from dataclasses import replace

from receptionist.core.config import PolicyConfig
from receptionist.core.directive import Commitment, Directive, Goal
from receptionist.core.models import PurposeCategory
from receptionist.core.policy_input import (
    Action,
    PolicyInput,
    RingOwnerAction,
    SaveMessageAction,
)


def apply_guards(
    directive: Directive,
    actions: tuple[Action, ...],
    policy_input: PolicyInput,
    config: PolicyConfig,
) -> tuple[Directive, tuple[Action, ...]]:
    """Restrict disclosure and promises to authorised effects; never override scoring."""
    is_delivery = (
        policy_input.claims is not None
        and policy_input.claims.intent.purpose is PurposeCategory.DELIVERY
    )
    commitments = set(directive.allowed_commitments)
    disclosable = directive.disclosable
    # Approved delivery information may answer a message caller's question, but not one who
    # needs the owner herself (an OTP): there it only contradicts them (2026-11-18 evals).
    needs_owner = policy_input.claims is not None and policy_input.claims.intent.needs_owner
    message_reply = (
        directive.goal in (Goal.MESSAGE_FOLLOWUP, Goal.MESSAGE_BUSY, Goal.CALLBACK_REQUEST)
        and policy_input.message is not None
        and not needs_owner
    )
    if message_reply:
        disclosable = frozenset({"delivery_instructions", "delivery_faq"})
    if not is_delivery and not message_reply:
        disclosable = frozenset()
        commitments.discard(Commitment.SHARE_DELIVERY_INSTRUCTIONS)
    if RingOwnerAction() not in actions:
        commitments.discard(Commitment.RING_OWNER)
    saved = policy_input.message is not None or any(
        isinstance(a, SaveMessageAction) for a in actions
    )
    if saved:
        commitments.add(Commitment.PASS_MESSAGE_ON)
    else:
        commitments.discard(Commitment.PASS_MESSAGE_ON)
    guarded = replace(
        directive, allowed_commitments=frozenset(commitments), disclosable=disclosable
    )
    return guarded, actions
