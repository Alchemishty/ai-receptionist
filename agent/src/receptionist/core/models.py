"""Domain records shared across the brain. Pure data; no I/O."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from receptionist.core.ids import CallId, ContactId, NumberE164, RuleId
from receptionist.core.phone import Parsed, normalize_number
from receptionist.core.rule_words import word_text
from receptionist.core.triage.types import (
    CompanyCategory,
    DeclineHold,
    EmergencySeverity,
    ForwardGrant,
    ModeSource,
    PendingKind,
    Urgency,
)


class Verification(StrEnum):
    NUMBER_MATCH = "number_match"
    CLAIMED_UNVERIFIED = "claimed_unverified"
    ANONYMOUS = "anonymous"


class IdentityStatus(StrEnum):
    UNRESOLVED = "unresolved"
    SINGLE_STRONG = "single_strong"
    AMBIGUOUS = "ambiguous"
    CONTRADICTED = "contradicted"
    NONE = "none"


class PurposeCategory(StrEnum):
    PERSONAL = "personal"
    DELIVERY = "delivery"
    SALES = "sales"
    SPAM_ROBOCALL = "spam_robocall"
    SCAM_SUSPECTED = "scam_suspected"
    BUSINESS_SERVICE = "business_service"
    EMERGENCY = "emergency"
    UNKNOWN = "unknown"


class OwnerMode(StrEnum):
    NORMAL = "normal"
    BUSY = "busy"
    DND = "dnd"


class Resolution(StrEnum):
    """What the call achieved, decided by the phase (runtime design §13)."""

    CONNECTED = "connected"
    MESSAGE_SAVED = "message_saved"
    DELIVERY_RESOLVED = "delivery_resolved"
    DELIVERY_INSTRUCTIONS_GIVEN = "delivery_instructions_given"
    # Handled without a message: the caller gave nothing worth passing on, so the agent
    # thanked them and ended; the owner gets the post-call summary (owner, 2026-11-19).
    RESOLVED = "resolved"
    DECLINED = "declined"
    BLOCKED = "blocked"
    UNRESOLVED = "unresolved"


class EndedBy(StrEnum):
    """Who or what ended the call."""

    AGENT = "agent"
    CALLER_HUNG_UP = "caller_hung_up"
    CALLER_SILENT = "caller_silent"
    ERROR = "error"


class RuleScope(StrEnum):
    CONTACT = "contact"
    NUMBER = "number"
    WORD = "word"


class RuleStatus(StrEnum):
    PROPOSED = "proposed"
    ACTIVE = "active"
    DISABLED = "disabled"


class RuleAction(StrEnum):
    ALWAYS_RING = "always_ring"
    NEVER_RING = "never_ring"
    TAKE_MESSAGE = "take_message"
    DECLINE = "decline"


class RestrictedRequest(StrEnum):
    OWNER_LOCATION = "owner_location"
    OWNER_SCHEDULE = "owner_schedule"
    OTHER_CONTACT = "other_contact"
    ADDRESS = "address"
    OTP_OR_CODE = "otp_or_code"
    MONEY = "money"
    ACT_FOR_OWNER = "act_for_owner"


# Credential requests (an OTP or code): the only information request that costs attention or
# raises a red flag. Asking where the owner is, when she's free, for an address or for someone
# else's number is ordinary caller behaviour: never disclosed, never penalised (owner,
# 2026-11-18).
CREDENTIAL_REQUESTS = frozenset({RestrictedRequest.OTP_OR_CODE})


@dataclass(frozen=True)
class Contact:
    contact_id: ContactId
    display_name: str
    aliases: tuple[str, ...]
    spoken_name: str
    relationship: str | None
    tags: tuple[str, ...]
    is_vip: bool
    notes: str | None


@dataclass(frozen=True)
class Rule:
    rule_id: RuleId
    scope: RuleScope
    target: str
    action: RuleAction
    instruction: str
    status: RuleStatus
    source: str
    origin_call_id: CallId | None

    def __post_init__(self) -> None:
        """Every rule names exactly one target; a number is E.164, a word is stored as the
        whole-word text it matches against."""
        if not isinstance(self.target, str) or not self.target.strip():
            raise ValueError(
                f"rule {self.rule_id}: target must name one contact, phone number or word"
            )
        if self.scope is RuleScope.NUMBER:
            number = normalize_number(self.target)
            if not isinstance(number, Parsed) or number.number_e164 != self.target:
                raise ValueError(
                    f"rule {self.rule_id}: number target {self.target!r} must be a valid "
                    "E.164 phone number"
                )
        elif self.scope is RuleScope.WORD:
            normalized = word_text(self.target)
            if not normalized:
                raise ValueError(
                    f"rule {self.rule_id}: word target {self.target!r} has no word or phrase"
                )
            object.__setattr__(self, "target", normalized)


@dataclass(frozen=True)
class OwnerProfile:
    display_name: str
    spoken_name: str
    pronoun_subject: str
    pronoun_object: str
    assistant_name: str  # always derived from spoken_name; callers may pass any value
    mode: OwnerMode
    delivery_instructions: str
    delivery_faq: str = ""  # shareable delivery FAQ (landmark, open gate, parking; spec §7.5)
    mode_source: ModeSource = ModeSource.OWNER  # AUTO: set by the decline step (spec §7.5)
    mode_expires_at: datetime | None = None  # an automatic mode reads as Normal from here

    def __post_init__(self) -> None:
        if self.mode_source is ModeSource.AUTO and self.mode_expires_at is None:
            raise ValueError("an automatic owner mode needs mode_expires_at, or it never reverts")
        parts = self.spoken_name.split()
        first = parts[0] if parts else self.spoken_name
        object.__setattr__(self, "assistant_name", f"{first}'s AI assistant")


@dataclass(frozen=True)
class NumberMemory:
    number_e164: NumberE164
    call_count: int
    identity_claims: tuple[str, ...]
    org_name: str | None
    last_resolution: Resolution | None  # what the number's last summarised call achieved
    pending: PendingKind | None = None  # from unseen, unsuperseded owner notices (Decision 5)
    forward_grant: ForwardGrant | None = None
    decline_hold: DeclineHold | None = None


@dataclass(frozen=True)
class CallerFile:
    number_e164: NumberE164 | None
    raw_number: str
    contact: Contact | None
    memory: NumberMemory | None
    number_rules: tuple[Rule, ...]
    contact_rules: tuple[Rule, ...]
    word_rules: tuple[Rule, ...]
    owner: OwnerProfile
    is_blocked: bool
    keyterms: tuple[str, ...]  # for STT; Devanagari names romanised where the index knows how
    is_degraded: bool = False  # some ring-time facts are missing (`missing`)
    snapshot_version: str | None = None  # the directory snapshot it was built from
    missing: frozenset[str] = frozenset()  # facts that were late or failed, e.g. {"memory"}
    # Saved contacts tagged family, as "Name (relationship)": people a caller may ask for on
    # the owner's phone (extract_claims_v8 `requested_person_known`).
    family_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class Claims:
    name: str | None
    surname: str | None
    relationship: str | None
    org_name: str | None
    context_details: tuple[str, ...]
    requests: frozenset[RestrictedRequest]
    purpose: PurposeCategory
    purpose_summary: str
    purpose_confidence: float
    language: str
    mentions_emergency: bool
    callback_digits: str | None
    urgency: Urgency = Urgency.NONE  # extract_claims_v3 (spec §7.2 intent record)
    needs_owner: bool = False  # can't be resolved without the owner's knowledge or decision
    # extract_claims_v4: the latest turn only acknowledges or closes (agrees, thanks, says
    # goodbye or restates what it was told) and adds nothing new (triage Decision 2, D3(B))
    is_closing_acknowledgement: bool = False
    emergency_severity: EmergencySeverity = EmergencySeverity.NONE
    has_concrete_reason: bool = False
    sales_pitch: bool = False
    abuse_or_threat_only: bool = False
    identity_refused: bool = False
    reason_refused: bool = False
    company_category: CompanyCategory | None = None
    # extract_claims_v8: who the caller asked to speak to, when it isn't the owner, and whether
    # that is one of the owner's family contacts; the caller refused to leave a message; asked
    # to be called back; the latest turn says goodbye.
    requested_person: str | None = None
    requested_person_known: bool = False
    # extract_claims_v9: the caller asked to speak to or be connected to someone this call
    asked_to_be_connected: bool = False
    declined_message: bool = False
    wants_callback: bool = False
    caller_said_goodbye: bool = False
    request_resolved: bool = False  # explicit completion, not an intention or acknowledgement
    message_requested: bool = False  # explicit request to relay, not an ordinary question
    delivery_dropoff_requested: bool = False  # grounded in the latest caller turn


@dataclass(frozen=True)
class Candidate:
    contact: Contact
    score: float
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class IdentityRecord:
    status: IdentityStatus
    verification: Verification
    candidates: tuple[Candidate, ...]
    clarifications_asked: int


@dataclass(frozen=True)
class RiskAssessment:
    """`score` sums red-flag weights only; weak signals are recorded and shown in review
    details, and never affect a decision (identity design §3.8)."""

    score: float
    red_flags: tuple[str, ...]
    weak_signals: tuple[str, ...] = ()
