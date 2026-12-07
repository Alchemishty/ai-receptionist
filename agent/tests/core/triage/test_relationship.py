from receptionist.core.models import IdentityStatus, PurposeCategory, RuleAction, RuleScope
from receptionist.core.triage.relationship import relationship_of
from receptionist.core.triage.types import Relationship
from tests.core.factories import claims, rule
from tests.core.triage.helpers import (
    FLAGGED_LOW,
    NO_RISK,
    NONE_ID,
    STRONG_ID,
    VIP,
    caller_file,
    saved,
    stranger,
    with_rules,
    word_rule,
)

BUSINESS = claims(name="Ravi", purpose=PurposeCategory.BUSINESS_SERVICE)


def _row(*args: object) -> Relationship:
    return relationship_of(*args)[0]  # type: ignore[arg-type]  # the stage's own arguments


def test_vip_row_is_only_an_owner_marked_vip() -> None:
    """Fails if anything but a contact the owner marked VIP uses the VIP row: an Always ring
    rule is a permission the policy applies, not identity evidence (owner, 2026-11-18)."""
    assert _row(caller_file(VIP), claims(), NONE_ID, NO_RISK) is Relationship.VIP
    always = rule(RuleScope.NUMBER, RuleAction.ALWAYS_RING, rule_id="n1")
    file = with_rules(stranger(), number_rules=(always,))
    assert _row(file, claims(), NONE_ID, NO_RISK) is Relationship.UNKNOWN
    assert _row(saved(), claims(), NONE_ID, NO_RISK) is Relationship.SAVED_CONTACT


def test_word_rules_never_change_the_row() -> None:
    """Fails if a matching word rule on the claimed company admits the caller to a better
    row (the allowed-company row is gone with company rules)."""
    allowed = with_rules(stranger(), word_rules=(word_rule(RuleAction.ALWAYS_RING),))
    company = claims(name="Ravi", org_name="Acme Finance", purpose=PurposeCategory.BUSINESS_SERVICE)
    assert _row(allowed, company, NONE_ID, NO_RISK) is Relationship.CLAIMED_NOT_ADMITTED


def test_claimed_contact_admitted_only_single_strong_no_flags() -> None:
    """Fails if a claim is admitted to the claimed-contact row without a single strong match,
    or with a red flag (a claim earns attention, never more, spec §7.3)."""
    named = claims(name="Rahul")
    assert _row(stranger(), named, STRONG_ID, NO_RISK) is Relationship.CLAIMED_ADMITTED
    assert _row(stranger(), named, STRONG_ID, FLAGGED_LOW) is Relationship.CLAIMED_NOT_ADMITTED
    ambiguous = STRONG_ID.__class__(IdentityStatus.AMBIGUOUS, STRONG_ID.verification, (), 0)
    assert _row(stranger(), named, ambiguous, NO_RISK) is Relationship.CLAIMED_NOT_ADMITTED
    assert _row(stranger(), claims(), NONE_ID, NO_RISK) is Relationship.UNKNOWN


def test_delivery_row() -> None:
    """Fails if a delivery caller isn't scored on the delivery row."""
    delivery = claims(purpose=PurposeCategory.DELIVERY)
    assert _row(stranger(), delivery, NONE_ID, NO_RISK) is Relationship.DELIVERY


def test_relationship_reasons_name_the_row() -> None:
    """Fails if the chosen row carries no reason, so the card and notices can't explain it."""
    relationship, reasons = relationship_of(saved(), claims(), NONE_ID, NO_RISK)
    assert (relationship, reasons) == (Relationship.SAVED_CONTACT, ("saved_contact",))


def test_context_only_caller_is_unknown() -> None:
    """Fails if a stranger offering only context ("your order from Swiggy"), with no name or
    relationship, is scored on the claimed-not-admitted row (tr-5 review I1): the row is for
    a claimed name or relationship, per spec §7.5."""
    context_only = claims(context_details=("your order from swiggy",))
    assert _row(stranger(), context_only, NONE_ID, NO_RISK) is Relationship.UNKNOWN
    related = claims(relationship="my cousin")
    assert _row(stranger(), related, NONE_ID, NO_RISK) is Relationship.CLAIMED_NOT_ADMITTED
