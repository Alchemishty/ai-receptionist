from receptionist.core import directives
from receptionist.core.directive import Commitment, Directive, Goal
from receptionist.core.guards import apply_guards
from receptionist.core.models import PurposeCategory, RiskAssessment
from receptionist.core.policy_input import RingOwnerAction, SaveMessageAction
from receptionist.core.triage.types import MessageBrief
from tests.core.factories import CONFIG, claims
from tests.core.test_policy import _SAVED, policy_input

RISKY = RiskAssessment(0.9, ("money_urgency",))
EMERGENCY = claims(purpose=PurposeCategory.EMERGENCY, mentions_emergency=True)


def _directive(goal: Goal, commitments: set[Commitment], disclosable: set[str]) -> Directive:
    return Directive(goal, "", frozenset(commitments), frozenset(disclosable))


def test_guards_strip_disclosure_for_non_delivery_purpose() -> None:
    """Fails if delivery instructions can be disclosed to a caller who isn't delivering."""
    directive = _directive(
        Goal.GIVE_DELIVERY_INSTRUCTIONS,
        {Commitment.SHARE_DELIVERY_INSTRUCTIONS},
        {"delivery_instructions", "delivery_faq"},
    )
    guarded, _ = apply_guards(directive, (), policy_input(claims=claims(name="Rahul")), CONFIG)
    assert guarded.disclosable == frozenset()
    assert Commitment.SHARE_DELIVERY_INSTRUCTIONS not in guarded.allowed_commitments


def test_guards_keep_delivery_disclosure_for_delivery() -> None:
    """Fails if a delivery rider loses the owner's instructions or FAQ."""
    directive = directives.give_delivery_instructions()
    delivery = policy_input(claims=claims(purpose=PurposeCategory.DELIVERY))
    guarded, _ = apply_guards(directive, (), delivery, CONFIG)
    assert guarded.disclosable == frozenset({"delivery_instructions", "delivery_faq"})


def test_guards_do_not_override_scored_ring() -> None:
    """Fails if disclosure guards silently replace a scored ring with a risk close."""
    directive = directives.hold_for_owner()
    guarded, actions = apply_guards(
        directive, (RingOwnerAction(),), policy_input(risk=RISKY), CONFIG
    )
    assert guarded.goal is Goal.HOLD_FOR_OWNER
    assert actions == (RingOwnerAction(),)


def test_high_risk_emergency_ring_kept() -> None:
    """Fails if the guard closes an emergency on risk (spec §7.5: never)."""
    guarded, actions = apply_guards(
        directives.hold_for_owner(),
        (RingOwnerAction(),),
        policy_input(risk=RISKY, claims=EMERGENCY),
        CONFIG,
    )
    assert guarded.goal is Goal.HOLD_FOR_OWNER and actions == (RingOwnerAction(),)


def test_ring_commitment_only_with_ring_action() -> None:
    """Fails if the Responder may say it's getting the owner when no ring was decided."""
    directive = _directive(Goal.TAKE_MESSAGE, {Commitment.RING_OWNER}, set())
    guarded, _ = apply_guards(directive, (), policy_input(), CONFIG)
    assert Commitment.RING_OWNER not in guarded.allowed_commitments


def test_pass_message_on_only_with_saved_message() -> None:
    """Fails if the promise to pass a message on is kept without a save in this decision or
    an earlier one, or dropped when there is one (enforcement/disclosure-and-trust.md)."""
    promising = _directive(Goal.TAKE_MESSAGE, {Commitment.PASS_MESSAGE_ON}, set())
    stripped, _ = apply_guards(promising, (), policy_input(), CONFIG)
    assert Commitment.PASS_MESSAGE_ON not in stripped.allowed_commitments
    save = SaveMessageAction(
        MessageBrief("R", "x", "+919990000001"),
    )
    plain = _directive(Goal.MESSAGE_SAVED, set(), set())
    granted, _ = apply_guards(plain, (save,), policy_input(), CONFIG)
    assert Commitment.PASS_MESSAGE_ON in granted.allowed_commitments
    kept, _ = apply_guards(plain, (), policy_input(message=_SAVED), CONFIG)
    assert Commitment.PASS_MESSAGE_ON in kept.allowed_commitments
