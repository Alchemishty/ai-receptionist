"""Pydantic schemas for structured LLM output, converted to core models at this boundary."""

from __future__ import annotations

from dataclasses import asdict
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from receptionist.core.identity.canonical import NameConfirmation
from receptionist.core.models import (
    Claims,
    PurposeCategory,
    RestrictedRequest,
    RuleAction,
    RuleScope,
)
from receptionist.core.triage.types import CompanyCategory, EmergencySeverity, Urgency


class AliasSuggestions(BaseModel):
    aliases: list[str] = Field(max_length=5)


class ExtractedClaims(BaseModel):
    name: str | None
    surname: str | None
    relationship: str | None
    org_name: str | None
    context_details: list[str]
    requests: list[RestrictedRequest]
    purpose: PurposeCategory
    purpose_summary: str
    purpose_confidence: float = Field(ge=0.0, le=1.0)
    language: str
    mentions_emergency: bool
    callback_digits: str | None
    name_confirmation: NameConfirmation  # meaningful only when a confirmation is pending
    urgency: Urgency
    needs_owner: bool
    is_closing_acknowledgement: bool  # required: a missing field fails validation (no default)
    emergency_severity: EmergencySeverity
    has_concrete_reason: bool
    sales_pitch: bool
    abuse_or_threat_only: bool
    identity_refused: bool
    reason_refused: bool
    company_category: CompanyCategory | None
    # extract_claims_v8; required like the fields above (a missing field fails validation)
    requested_person: str | None = Field(max_length=80)
    requested_person_known: bool
    asked_to_be_connected: bool  # extract_claims_v9
    declined_message: bool
    wants_callback: bool
    caller_said_goodbye: bool
    request_resolved: bool = Field(strict=True)  # extract_claims_v10: required completion evidence
    message_requested: bool = Field(strict=True)  # required current relay intent
    delivery_dropoff_quote: str | None = Field(default=None, max_length=240)

    def to_claims(self, fallback_callback_digits: str | None = None) -> Claims:
        return Claims(
            name=self.name,
            surname=self.surname,
            relationship=self.relationship,
            org_name=self.org_name,
            context_details=tuple(self.context_details),
            requests=frozenset(self.requests),
            purpose=self.purpose,
            purpose_summary=self.purpose_summary,
            purpose_confidence=self.purpose_confidence,
            language=self.language,
            mentions_emergency=self.mentions_emergency,
            callback_digits=self.callback_digits or fallback_callback_digits,
            urgency=self.urgency,
            needs_owner=self.needs_owner,
            is_closing_acknowledgement=self.is_closing_acknowledgement,
            emergency_severity=self.emergency_severity,
            has_concrete_reason=self.has_concrete_reason,
            sales_pitch=self.sales_pitch,
            abuse_or_threat_only=self.abuse_or_threat_only,
            identity_refused=self.identity_refused,
            reason_refused=self.reason_refused,
            company_category=self.company_category,
            requested_person=self.requested_person,
            requested_person_known=self.requested_person is not None
            and self.requested_person_known,
            asked_to_be_connected=self.asked_to_be_connected,
            declined_message=self.declined_message,
            wants_callback=self.wants_callback,
            caller_said_goodbye=self.caller_said_goodbye,
            request_resolved=self.request_resolved,
            message_requested=self.message_requested,
        )


ClaimFlag = Literal[
    "mentions_emergency",
    "needs_owner",
    "has_concrete_reason",
    "sales_pitch",
    "abuse_or_threat_only",
    "identity_refused",
    "reason_refused",
    "requested_person_known",
    "asked_to_be_connected",
    "declined_message",
    "wants_callback",
    "message_requested",
]
TurnSignal = Literal["is_closing_acknowledgement", "caller_said_goodbye", "request_resolved"]

_CLAIM_FLAGS = get_args(ClaimFlag)
_TURN_SIGNALS = get_args(TurnSignal)
_EMPTY_CLAIMS = Claims(
    name=None,
    surname=None,
    relationship=None,
    org_name=None,
    context_details=(),
    requests=frozenset(),
    purpose=PurposeCategory.UNKNOWN,
    purpose_summary="",
    purpose_confidence=0.0,
    language="en",
    mentions_emergency=False,
    callback_digits=None,
)


class SparseClaimUpdate(BaseModel):
    """Omission keeps a stored fact; an explicit default clears it. Turn signals always reset."""

    model_config = ConfigDict(extra="forbid")

    name: str = ""
    surname: str = ""
    relationship: str = ""
    org_name: str = ""
    context_details: list[str] = Field(default_factory=list)
    requests: list[RestrictedRequest] = Field(default_factory=list)
    purpose: PurposeCategory = PurposeCategory.UNKNOWN
    purpose_summary: str = ""
    purpose_confidence: float = Field(default=0, ge=0, le=1)
    callback_digits: str = ""
    urgency: Urgency = Urgency.NONE
    emergency_severity: EmergencySeverity = EmergencySeverity.NONE
    company_category: CompanyCategory | Literal["none"] = "none"
    requested_person: str = Field(default="", max_length=80)
    flags: list[ClaimFlag] = Field(default_factory=list)
    signals: list[TurnSignal] = Field(default_factory=list)
    name_confirmation: NameConfirmation = NameConfirmation.NONE
    delivery_dropoff_quote: str = Field(default="", max_length=240)

    @staticmethod
    def stored_facts(prior: Claims | None) -> dict[str, object]:
        """Give the model the accepted call state in the same vocabulary as its updates."""
        if prior is None:
            return {}
        facts = asdict(prior)
        defaults = asdict(_EMPTY_CLAIMS)
        return {
            **{
                field: sorted(prior.requests) if field == "requests" else facts[field]
                for field in SparseClaimUpdate.model_fields
                if field in facts and facts[field] != defaults[field]
            },
            "flags": [flag for flag in _CLAIM_FLAGS if facts[flag]],
        }

    def apply(self, prior: Claims | None, language: str) -> ExtractedClaims:
        defaults = asdict(_EMPTY_CLAIMS)
        values = asdict(prior) if prior is not None else defaults.copy()
        changes = self.model_dump(
            exclude_unset=True,
            exclude={"flags", "signals", "name_confirmation", "delivery_dropoff_quote"},
        )
        values.update(changes)
        for name in (
            "name",
            "surname",
            "org_name",
            "relationship",
            "callback_digits",
            "requested_person",
        ):
            values[name] = values[name] or None
        if values["company_category"] == "none":
            values["company_category"] = None
        if "flags" in self.model_fields_set:
            values.update({flag: flag in self.flags for flag in _CLAIM_FLAGS})
        values.update({signal: signal in self.signals for signal in _TURN_SIGNALS})
        if (
            "purpose" in changes
            and "purpose_confidence" not in changes
            and values["purpose"] != (prior.purpose if prior else PurposeCategory.UNKNOWN)
        ):
            values["purpose_confidence"] = 0.0
        if "purpose_summary" in changes and not values["purpose_summary"]:
            values["purpose_confidence"] = 0.0
            values["has_concrete_reason"] = False
        if values["requested_person"] is None or (
            "requested_person" in changes
            and "flags" not in self.model_fields_set
            and values["requested_person"] != (prior.requested_person if prior else None)
        ):
            values["requested_person_known"] = False
        return ExtractedClaims.model_validate(
            {
                **values,
                "language": language,
                "name_confirmation": self.name_confirmation,
                "delivery_dropoff_quote": self.delivery_dropoff_quote or None,
            }
        )


class ClaimEdit(BaseModel):
    """One changed field on the wire. Field-specific types are checked after parsing."""

    model_config = ConfigDict(extra="forbid")

    field: str
    value: str | float | list[str]


class SparseClaimEdits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edits: list[ClaimEdit]

    def to_update(self) -> SparseClaimUpdate:
        values: dict[str, str | float | list[str]] = {}
        for edit in self.edits:
            if edit.field in values:
                raise ValueError(f"duplicate claim edit for {edit.field}")
            values[edit.field] = edit.value
        return SparseClaimUpdate.model_validate(values)

    @classmethod
    def from_update(cls, update: SparseClaimUpdate) -> SparseClaimEdits:
        return cls(
            edits=[
                ClaimEdit(field=field, value=value)
                for field, value in update.model_dump(mode="json", exclude_unset=True).items()
            ]
        )


class Adjudication(BaseModel):
    verdict: Literal["chosen", "ambiguous", "doubtful"]
    chosen_display_name: str | None
    reason: str


class TokenTransliteration(BaseModel):
    token: str
    is_name: bool
    devanagari: str | None
    spoken_form: str


class TransliterationBatch(BaseModel):
    items: list[TokenTransliteration]


class RestrictedRequestEvidence(BaseModel):
    """An explicit request to disclose private information, grounded in one caller turn."""

    request: Literal[
        RestrictedRequest.OWNER_LOCATION,
        RestrictedRequest.OWNER_SCHEDULE,
        RestrictedRequest.OTHER_CONTACT,
        RestrictedRequest.ADDRESS,
        RestrictedRequest.OTP_OR_CODE,
    ]
    turn_index: int = Field(ge=0)
    quote: str = Field(min_length=1, max_length=500)


class PostCallAnalysis(BaseModel):
    summary_line: str
    summary: str
    category: PurposeCategory
    caller_name: str | None
    org_name: str | None
    callback_number: str | None
    deadline: str | None
    claimed_relationship: str | None
    claims_prior_contact: bool
    restricted_request_evidence: tuple[RestrictedRequestEvidence, ...] = Field(max_length=8)


class ParsedRule(BaseModel):
    scope: RuleScope
    target: str
    action: RuleAction
    summary: str
    unsupported: str | None  # why the instruction isn't one targeted rule (parse_rule_v4)
