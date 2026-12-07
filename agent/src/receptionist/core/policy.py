"""Scored call decisions: attention and resolution, then mode thresholds. Pure."""

from __future__ import annotations

from dataclasses import replace

from receptionist.core import directives
from receptionist.core.config import PolicyConfig
from receptionist.core.directive import Directive, Goal
from receptionist.core.fixed_lines import first_name
from receptionist.core.guards import apply_guards
from receptionist.core.identity.canonical import CanonicalClaim
from receptionist.core.identity.consistency import Consistent, NeedsConfirmation, spoken_of
from receptionist.core.message import UNKNOWN_CALLER, brief_from, is_complete
from receptionist.core.models import IdentityStatus, PurposeCategory, Resolution, RuleAction
from receptionist.core.policy_input import (
    Action,
    EndCallAction,
    PolicyDecision,
    PolicyInput,
    RingOwnerAction,
    SaveMessageAction,
)
from receptionist.core.rule_matching import RuleMatch, resolve_rules
from receptionist.core.triage.routing import route
from receptionist.core.triage.scoring import assess, concrete_emergency, full_name
from receptionist.core.triage.types import (
    EmergencySeverity,
    HoldEnd,
    MessageBrief,
    Route,
    Urgency,
)

__all__ = ["PolicyDecision", "PolicyInput", "decide", "initial_directive"]


def _needs_rescore(
    policy_input: PolicyInput, resolution_score: float, config: PolicyConfig
) -> bool:
    """Only new routing evidence reopens Message; paraphrases and corrections to its
    stored text do not. Handle is reassessed when independent resolution fails."""
    claim, previous = policy_input.claims, policy_input.outcome_claim
    if policy_input.outcome is None:
        return True
    if policy_input.outcome is Route.HANDLE:
        return resolution_score < config.handle_min
    if policy_input.outcome is not Route.MESSAGE or claim is None:
        return False
    intent = claim.intent
    immediate = intent.needs_owner and intent.urgency in (Urgency.NOW, Urgency.EMERGENCY)
    if previous is None:
        return immediate or intent.emergency_severity is not EmergencySeverity.NONE
    before = previous.intent
    emergency_changed = intent.emergency_severity != before.emergency_severity
    was_immediate = before.needs_owner and before.urgency in (Urgency.NOW, Urgency.EMERGENCY)
    return emergency_changed or (immediate and not was_immediate)


def rules_for_call(policy_input: PolicyInput) -> RuleMatch:
    """The owner rule for the call so far: the caller file, everything the caller has said
    and every company they claimed."""
    companies = tuple(
        dict.fromkeys(c.org.surface for c in policy_input.claims_history if c.org is not None)
    )
    texts = (*policy_input.caller_texts, *companies)
    return resolve_rules(policy_input.caller_file, texts)


def _ruled_outcome(rules: RuleMatch, policy_input: PolicyInput) -> Route | None:
    """The outcome an owner rule sets, overriding scores and emergency claims; None when no
    rule sets one. Never ring only removes Ring, so it is applied after scoring.

    Always ring overrides the mode and every deduction, but an explicit decline hold still
    caps it at Message, except for concrete danger (owner, 2026-11-18)."""
    if rules.conflicts:
        return Route.MESSAGE  # the owner resolves the conflict; meanwhile, a message
    match rules.action:
        case RuleAction.ALWAYS_RING:
            held = policy_input.decline_hold_active and not concrete_emergency(policy_input.claims)
            return Route.MESSAGE if held else Route.RING
        case RuleAction.TAKE_MESSAGE:
            return Route.MESSAGE
        case RuleAction.DECLINE:
            return Route.DECLINE
        case RuleAction.NEVER_RING | None:
            return None


def _rule_reason(rules: RuleMatch) -> str | None:
    if rules.conflicts:
        return "rule_conflict:" + ",".join(rules.rule_ids)
    if rules.rule is not None:
        return f"rule:{rules.rule.action.value}:{rules.rule.rule_id}"
    return None


def decide(policy_input: PolicyInput, config: PolicyConfig) -> PolicyDecision:
    """Select one of four outcomes, then execute that outcome's conversation.

    An owner rule decides first; Ring, once selected, is frozen against later rule matches.
    Clarification precedes scored selection. Once selected, only decision-relevant
    urgency/emergency evidence or failed handling can reopen scored routing.
    """
    rules = rules_for_call(policy_input)
    ruled = None if policy_input.outcome is Route.RING else _ruled_outcome(rules, policy_input)
    scores = assess(
        policy_input.caller_file,
        policy_input.claims,
        policy_input.identity,
        policy_input.risk,
        config,
    )
    importance = scores.attention
    if policy_input.importance_floor > importance.score:
        importance = replace(importance, score=policy_input.importance_floor)
    rescoring = _needs_rescore(policy_input, scores.resolution, config)
    selected = policy_input.outcome
    if policy_input.hold_ended is not None:
        if policy_input.hold_ended not in (HoldEnd.OWNER_DECLINED, HoldEnd.TIMED_OUT):
            raise ValueError(f"no outcome follows hold_ended={policy_input.hold_ended.value}")
        selected = Route.MESSAGE
    elif ruled is not None:
        selected = ruled
    elif policy_input.screening_failed:
        selected = Route.MESSAGE
        scores = replace(scores, resolution=0.0)
        importance = replace(
            importance, reasons=(*importance.reasons, "screening_failure_fallback")
        )
    elif rescoring:
        # Independent handling has precedence over attention thresholds.
        selected = (
            Route.HANDLE
            if scores.resolution >= config.handle_min
            else route(
                importance.score,
                policy_input.mode,
                policy_input.decline_hold_active,
                concrete_emergency(policy_input.claims),
                config,
            )
        )
        # A Message question cannot turn an already-taken message into independent Handle.
        if policy_input.outcome is Route.MESSAGE and selected is not Route.RING:
            selected = Route.MESSAGE
        if rules.action is RuleAction.NEVER_RING and selected is Route.RING:
            selected = Route.MESSAGE
    if selected is None:
        raise ValueError("outcome selection produced no outcome")
    if (
        selected is Route.DECLINE
        and ruled is None
        and policy_input.claims is not None
        and policy_input.claims.intent.requested_person_known
        and not _unwanted(policy_input.claims)
    ):
        selected = Route.MESSAGE  # a call for family is passed on, never declined (2026-11-18)
    reason = _rule_reason(rules)
    if reason is not None:
        importance = replace(importance, reasons=(*importance.reasons, reason))
    ruled_call = bool(rules.conflicts) or (rules.rule is not None and ruled is not None)
    actions: tuple[Action, ...] = ()
    if policy_input.wrap_up is not None and policy_input.caller_acknowledged:
        directive = directives.close_call()
        actions = (*_added_details(policy_input, config), EndCallAction(policy_input.wrap_up))
    elif policy_input.hold_ended is not None:
        brief = brief_from(policy_input.caller_file, policy_input.claims_history, config)
        if is_complete(brief):
            actions = (SaveMessageAction(brief),)
        directive = directives.owner_unavailable(
            policy_input.hold_ended, message_saved=bool(actions)
        )
    elif (
        selected is Route.HANDLE
        and policy_input.outcome is Route.HANDLE
        and policy_input.claims is not None
        and policy_input.claims.intent.request_resolved
        and not concrete_emergency(policy_input.claims)
        and scores.resolution == 1.0
    ):
        directive = directives.close_call()
        actions = (EndCallAction(Resolution.DELIVERY_RESOLVED),)
    elif (goodbye := _goodbye(policy_input, selected, config)) is not None:
        directive, actions = goodbye
    elif not ruled_call and (recipient := _recipient_question(policy_input)) is not None:
        directive = recipient
        if policy_input.outcome is None:
            selected = None  # asked before routing, like any clarification
    elif not ruled_call and selected is not Route.RING and _wrong_recipient(policy_input):
        # Still someone the owner doesn't know after asking once: nothing can reach them from
        # here, so no message is saved for the owner (owner, 2026-11-18).
        directive, selected = _decline(policy_input), Route.DECLINE
        actions = (EndCallAction(Resolution.DECLINED),)
    elif (
        policy_input.outcome is None
        and not policy_input.screening_failed
        and selected is not Route.HANDLE
        and not ruled_call
        and not (
            selected is Route.MESSAGE
            and policy_input.claims is not None
            and policy_input.claims.intent.has_concrete_reason
            and policy_input.claims.intent.message_requested
            and is_complete(
                brief_from(policy_input.caller_file, policy_input.claims_history, config)
            )
            and not isinstance(policy_input.consistency, NeedsConfirmation)
            and not policy_input.claims.intent.needs_owner
        )
        and (question := _question(policy_input, config)) is not None
        and not (
            selected is Route.DECLINE
            and policy_input.claims is not None
            and (
                policy_input.claims.intent.has_concrete_reason
                or policy_input.claims.intent.requests
            )
        )
    ):
        directive, selected = question, None
    elif selected is Route.RING:
        importance = replace(
            importance, reasons=(*importance.reasons, f"ring_mode:{policy_input.mode.value}")
        )
        directive, actions = directives.hold_for_owner(), (RingOwnerAction(),)
    elif selected is Route.DECLINE:
        directive = _decline(policy_input)
        actions = (EndCallAction(Resolution.DECLINED),)
    elif selected is Route.HANDLE:
        directive = directives.give_delivery_instructions(
            followup=policy_input.outcome is Route.HANDLE
        )
    else:
        directive, actions = _message_flow(
            policy_input, config, busy=rescoring and policy_input.outcome is Route.MESSAGE
        )
    directive, actions = apply_guards(directive, actions, policy_input, config)
    return PolicyDecision(
        directive,
        () if rules.conflicts else rules.rule_ids,
        rules.rule_ids if rules.conflicts else (),
        actions,
        importance,
        selected,
        importance.relationship,
        importance.need,
        scores.resolution,
    )


def _goodbye(
    policy_input: PolicyInput, selected: Route, config: PolicyConfig
) -> tuple[Directive, tuple[Action, ...]] | None:
    """The caller said goodbye: close at once, never with another question or offer. Anything
    worth passing on is saved first; concrete danger keeps the call open."""
    claim = policy_input.claims
    if (
        claim is None
        or policy_input.screening_failed
        or not claim.intent.caller_said_goodbye
        or concrete_emergency(claim)
    ):
        return None
    actions: list[Action] = []
    saved = policy_input.message is not None
    refused = (
        claim.intent.requested_person is not None
        and claim.intent.declined_message
        and not claim.intent.wants_callback
    )
    if (
        not _wrong_recipient(policy_input)
        and not refused
        and (saved or selected in (Route.MESSAGE, Route.RING))
    ):
        brief = brief_from(policy_input.caller_file, policy_input.claims_history, config)
        if is_complete(brief) and (
            policy_input.message is None or policy_input.message.brief != brief
        ):
            actions.append(SaveMessageAction(brief))
            saved = True
    if saved:
        resolution = Resolution.MESSAGE_SAVED
    elif policy_input.wrap_up is not None:
        resolution = policy_input.wrap_up
    elif policy_input.outcome is Route.DECLINE:  # acted on, not just scored this turn
        resolution = Resolution.DECLINED
    else:
        resolution = Resolution.UNRESOLVED
    closing = directives.message_saved() if saved else directives.close_call()
    return closing, (*actions, EndCallAction(resolution))


def _unwanted(claim: CanonicalClaim) -> bool:
    return claim.intent.sales_pitch or claim.intent.abuse_or_threat_only


def _for_someone_else(policy_input: PolicyInput) -> bool:
    """The caller wants someone other than the owner, and that is settled: a family member,
    or an unknown person they named again after being asked once."""
    claim = policy_input.claims
    return (
        claim is not None
        and claim.intent.requested_person is not None
        and (claim.intent.requested_person_known or policy_input.asks.recipient_made > 0)
    )


def _added_details(policy_input: PolicyInput, config: PolicyConfig) -> tuple[Action, ...]:
    """A closing turn can still add to a saved message ("move it to Tuesday, thanks, bye"):
    update it before the call ends, never drop it (2026-11-18 live run)."""
    saved = policy_input.message
    if saved is None or policy_input.screening_failed:
        return ()
    brief = brief_from(policy_input.caller_file, policy_input.claims_history, config)
    if is_complete(brief) and brief != saved.brief:
        return (SaveMessageAction(brief),)
    return ()


def _wrong_recipient(policy_input: PolicyInput) -> bool:
    """Asked once who they want, the caller still wants someone not on the owner's family
    list (concrete danger aside)."""
    claim = policy_input.claims
    return (
        _for_someone_else(policy_input)
        and claim is not None
        and not claim.intent.requested_person_known
        and not concrete_emergency(claim)
    )


def _decline(policy_input: PolicyInput) -> Directive:
    claim = policy_input.claims
    if _for_someone_else(policy_input) and claim is not None and claim.intent.requested_person:
        owner = first_name(policy_input.caller_file.owner.spoken_name)
        return directives.decline_wrong_recipient(owner, claim.intent.requested_person)
    return directives.decline_politely()


def _recipient_question(policy_input: PolicyInput) -> Directive | None:
    """Ask once who the caller is trying to reach when they asked for someone other than the
    owner, before anything is saved or routed. Family is asked too, with the same line, so a
    caller can't probe which names are the owner's family from the first reply (owner,
    2026-11-18: opener only; the handling after it still differs). Only an acted-on decline,
    a sales pitch or abuse skips it (a scored decline still waits for the answer)."""
    claim = policy_input.claims
    if claim is None or policy_input.screening_failed or concrete_emergency(claim):
        return None
    person = claim.intent.requested_person
    if (
        person is None
        or policy_input.asks.recipient_made
        or policy_input.outcome is Route.DECLINE
        or _unwanted(claim)
    ):
        return None
    return directives.clarify_recipient(
        first_name(policy_input.caller_file.owner.spoken_name), person
    )


def _question(policy_input: PolicyInput, config: PolicyConfig) -> Directive | None:
    """Clarify identity and reason before routing; concrete danger need not wait. A call for
    someone else skips them: the owner's routing isn't what the caller is asking about."""
    claim = policy_input.claims
    if concrete_emergency(claim) or _for_someone_else(policy_input):
        return None
    asks = policy_input.asks
    if claim is not None and claim.intent.purpose is PurposeCategory.DELIVERY:
        if (
            not claim.intent.has_concrete_reason
            and not claim.intent.reason_refused
            and asks.purpose_made < config.max_purpose_asks
            and asks.purpose_unheard < config.max_unheard_reasks
        ):
            return directives.learn_delivery_request()
        return None  # The next delivery decision does not depend on a surname.
    if claim is not None and claim.intent.sales_pitch:
        return None  # An explicit pitch does not need identity clarification.
    if isinstance(policy_input.consistency, NeedsConfirmation):
        consistency = policy_input.consistency
        return directives.confirm_name(spoken_of(consistency.heard), consistency.field)
    retained = policy_input.consistency
    name_known = full_name(claim) or (
        isinstance(retained, Consistent)
        and retained.accepted_name is not None
        and len(retained.accepted_name.tokens) >= 2
    )
    if (
        policy_input.caller_file.contact is None
        and not name_known
        and not (claim and claim.intent.identity_refused)
        and asks.identity_made < config.max_identity_clarifications
        and asks.identity_unheard < config.max_unheard_reasks
    ):
        return replace(
            (
                directives.disambiguate_identity()
                if policy_input.identity.status
                in (IdentityStatus.AMBIGUOUS, IdentityStatus.UNRESOLVED)
                else directives.learn_identity()
            ),
            say_hint="Ask for the caller's full name. Never suggest a saved name.",
        )
    if (
        not (claim and claim.intent.has_concrete_reason)
        and not (claim and claim.intent.reason_refused)
        and asks.purpose_made < config.max_purpose_asks
        and asks.purpose_unheard < config.max_unheard_reasks
    ):
        return directives.learn_purpose()
    return None


def _message_flow(
    policy_input: PolicyInput, config: PolicyConfig, *, busy: bool = False
) -> tuple[Directive, tuple[Action, ...]]:
    """Update the durable message independently of speech; never reconfirm its contents."""
    brief = brief_from(policy_input.caller_file, policy_input.claims_history, config)
    saved = policy_input.message
    if policy_input.screening_failed:
        # No model is needed to preserve the caller's actual words on a failed extraction.
        base = saved.brief if saved is not None else brief
        what = "\n".join(
            part for part in (base.what, *policy_input.unscreened_caller_texts) if part
        )
        brief = replace(base, what=what)
    actions: tuple[Action, ...] = ()
    if is_complete(brief) and (saved is None or saved.brief != brief):
        actions = (SaveMessageAction(brief),)
    claim = policy_input.claims
    if claim is not None and not policy_input.screening_failed:
        intent = claim.intent
        # A request beyond the message keeps the call open until it is handled: a saved
        # message alone doesn't complete it (owner, 2026-11-18).
        if (
            (
                intent.asked_to_be_connected
                and not (intent.message_requested and not intent.needs_owner)
            )
            or intent.declined_message
            or intent.wants_callback
            or intent.requested_person
        ):
            if intent.requested_person and not intent.wants_callback and saved is None:
                # A call for someone else is saved once the caller takes the call back, never
                # on an offer they may refuse (2026-11-18 conversation evals).
                actions = ()
            directive = directives.callback_request(
                first_name(policy_input.caller_file.owner.spoken_name),
                intent.requested_person,
                person_known=intent.requested_person_known,
                saved=bool(actions) or saved is not None,
                wants_callback=intent.wants_callback,
                declined_message=intent.declined_message,
                offered=policy_input.asks.callback_offered > 0,
            )
            if directive.goal is Goal.OPTIONS_DECLINED:  # refused everything else: end now
                ending = (
                    Resolution.MESSAGE_SAVED
                    if actions or saved is not None
                    else Resolution.UNRESOLVED
                )
                return directive, (*actions, EndCallAction(ending))
            return directive, actions
    if saved is None or policy_input.screening_failed:
        if (
            actions
            and not policy_input.screening_failed
            and claim is not None
            and claim.intent.needs_owner
        ):
            # Saving a question is not answering it. Keep the existing follow-up path
            # available to state the limit rather than force a fixed acknowledgement.
            return directives.message_followup(), actions
        if actions or saved:
            return directives.message_saved(), actions
        if not policy_input.screening_failed and _no_message_to_give(policy_input, config):
            return directives.no_message_close(), (EndCallAction(Resolution.RESOLVED),)
        return directives.take_message(name_missing=_name_askable(brief, policy_input, config)), ()
    return directives.message_followup(busy=busy), actions


def _no_message_to_give(policy_input: PolicyInput, config: PolicyConfig) -> bool:
    """Message was selected, yet nothing worth passing on can be saved: the caller refused
    to say why they called, or replied to a heard message offer and the purpose is still not
    confident (the unheard re-offers bounded too). The call ends with only the post-call
    summary for the owner (owner, 2026-11-19; the 2026-11-18 "how is your day" call)."""
    claim, asks = policy_input.claims, policy_input.asks
    return (
        (claim is not None and claim.intent.reason_refused)
        or asks.message_offers_heard >= config.max_message_offers
        or asks.message_offers_unheard >= config.max_unheard_reasks
    )


def _name_askable(brief: MessageBrief, policy_input: PolicyInput, config: PolicyConfig) -> bool:
    """The message offer may still ask for a name: none is known and the identity asks
    aren't used up or refused (after that the brief says "An unknown caller")."""
    claim = policy_input.claims
    return (
        brief.who == UNKNOWN_CALLER
        and not (claim is not None and claim.intent.identity_refused)
        and policy_input.asks.identity_made < config.max_identity_clarifications
    )


def initial_directive() -> Directive:
    """Directive used before the first screening result arrives."""
    return directives.learn_purpose()
