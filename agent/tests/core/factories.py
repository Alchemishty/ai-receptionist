"""Small builders for core tests."""

from collections.abc import Sequence

from receptionist.core.config import PolicyConfig
from receptionist.core.identity.canonical import CanonicalClaim, NameConfirmation, canonicalise
from receptionist.core.identity.name_index import NameIndex, build_name_index
from receptionist.core.ids import ContactId, NumberE164, RuleId
from receptionist.core.models import (
    CallerFile,
    Claims,
    Contact,
    OwnerMode,
    OwnerProfile,
    PurposeCategory,
    RestrictedRequest,
    Rule,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.orgs import OrgIndex, build_org_index
from receptionist.core.triage.types import EmergencySeverity, Urgency

CONFIG = PolicyConfig(config_version="test-v1")


def contact(
    contact_id: str,
    display_name: str,
    relationship: str | None = None,
    tags: tuple[str, ...] = (),
    is_vip: bool = False,
    notes: str | None = None,
) -> Contact:
    return Contact(
        ContactId(contact_id), display_name, (), display_name, relationship, tags, is_vip, notes
    )


def raw_claims(
    name: str | None = None,
    surname: str | None = None,
    relationship: str | None = None,
    org_name: str | None = None,
    context_details: tuple[str, ...] = (),
    requests: frozenset[RestrictedRequest] = frozenset(),
    purpose: PurposeCategory = PurposeCategory.PERSONAL,
    purpose_confidence: float = 0.9,
    mentions_emergency: bool = False,
    urgency: Urgency = Urgency.NONE,
    needs_owner: bool = False,
    purpose_summary: str = "",
    callback_digits: str | None = None,
    is_closing_acknowledgement: bool = False,
    emergency_severity: EmergencySeverity | None = None,
    has_concrete_reason: bool | None = None,
    sales_pitch: bool = False,
    abuse_or_threat_only: bool = False,
    identity_refused: bool = False,
    reason_refused: bool = False,
) -> Claims:
    return Claims(
        name,
        surname,
        relationship,
        org_name,
        context_details,
        requests,
        purpose,
        purpose_summary,
        purpose_confidence,
        "en",
        mentions_emergency,
        callback_digits,
        urgency,
        needs_owner,
        is_closing_acknowledgement,
        emergency_severity
        if emergency_severity is not None
        else (
            EmergencySeverity.CRITICAL
            if purpose is PurposeCategory.EMERGENCY
            or mentions_emergency
            or urgency is Urgency.EMERGENCY
            else EmergencySeverity.NONE
        ),
        has_concrete_reason
        if has_concrete_reason is not None
        else purpose is not PurposeCategory.UNKNOWN,
        sales_pitch,
        abuse_or_threat_only,
        identity_refused,
        reason_refused,
    )


def index_for(contacts: Sequence[Contact] = ()) -> NameIndex:
    """A name index over these contacts' display names, with no token rows."""
    return build_name_index((), (), contacts)


EMPTY_NAMES = index_for()
EMPTY_ORGS = build_org_index(())


def claims(
    name: str | None = None,
    surname: str | None = None,
    relationship: str | None = None,
    org_name: str | None = None,
    context_details: tuple[str, ...] = (),
    requests: frozenset[RestrictedRequest] = frozenset(),
    purpose: PurposeCategory = PurposeCategory.PERSONAL,
    purpose_confidence: float = 0.9,
    mentions_emergency: bool = False,
    names: NameIndex = EMPTY_NAMES,
    name_confirmation: NameConfirmation = NameConfirmation.NONE,
    orgs: OrgIndex = EMPTY_ORGS,
    urgency: Urgency = Urgency.NONE,
    needs_owner: bool = False,
    purpose_summary: str = "",
    callback_digits: str | None = None,
    is_closing_acknowledgement: bool = False,
    emergency_severity: EmergencySeverity | None = None,
    has_concrete_reason: bool | None = None,
    sales_pitch: bool = False,
    abuse_or_threat_only: bool = False,
    identity_refused: bool = False,
    reason_refused: bool = False,
) -> CanonicalClaim:
    """A canonical claim, as the screener's step ①½ builds it (an empty index by default)."""
    raw = raw_claims(
        name,
        surname,
        relationship,
        org_name,
        context_details,
        requests,
        purpose,
        purpose_confidence,
        mentions_emergency,
        urgency,
        needs_owner,
        purpose_summary,
        callback_digits,
        is_closing_acknowledgement,
        emergency_severity
        if emergency_severity is not None
        else (
            EmergencySeverity.CRITICAL
            if purpose is PurposeCategory.EMERGENCY
            or mentions_emergency
            or urgency is Urgency.EMERGENCY
            else EmergencySeverity.NONE
        ),
        has_concrete_reason
        if has_concrete_reason is not None
        else purpose is not PurposeCategory.UNKNOWN,
        sales_pitch,
        abuse_or_threat_only,
        identity_refused,
        reason_refused,
    )
    return canonicalise(raw, names, orgs, name_confirmation)


OWNER = OwnerProfile(
    "Asha Rao",
    "Asha Rao",
    "she",
    "her",
    "Asha's assistant",
    OwnerMode.NORMAL,
    "Leave parcels with security at gate 2.",
)


def caller_file(
    known_contact: Contact | None = None,
    is_blocked: bool = False,
    owner: OwnerProfile = OWNER,
    number: str = "+919990000001",
) -> CallerFile:
    return CallerFile(
        NumberE164(number),
        number,
        known_contact,
        None,
        (),
        (),
        (),
        owner,
        is_blocked,
        (),
    )


RAHUL_SHARMA = contact("c-rs", "Rahul Sharma", "friend", ("college", "IIT batch"))
RAHUL_VERMA = contact("c-rv", "Rahul Verma", "colleague", ("office",))
RAHUL_GUPTA = contact("c-rg", "Rahul Gupta", "gym", ("gym",))
SURESH_UNCLE = contact("c-su", "Suresh Iyer", "uncle", ("family",))


_DEFAULT_TARGETS = {RuleScope.NUMBER: "+919990000001", RuleScope.CONTACT: "c-rs"}


def rule(
    scope: RuleScope,
    action: RuleAction,
    target: str | None = None,
    rule_id: str = "r1",
    instruction: str = "",
) -> Rule:
    """An active owner rule. Without a target: the default caller's number, or Rahul Sharma
    for a contact rule; a word rule must name its word."""
    if target is None:
        if scope not in _DEFAULT_TARGETS:
            raise ValueError(f"a {scope.value} test rule needs its target")
        target = _DEFAULT_TARGETS[scope]
    return Rule(
        RuleId(rule_id), scope, target, action, instruction, RuleStatus.ACTIVE, "owner", None
    )
