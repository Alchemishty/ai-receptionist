"""Pydantic request and response models: the API's HTTP contract."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, JsonValue, StringConstraints, model_validator

from receptionist.api.ring_view import RingDisplay
from receptionist.brain.ports.live import RingAnswer, RingStatus
from receptionist.brain.ports.storage import EntryPoint, Speaker, StepKind, Verdict
from receptionist.core.lifecycles import ReviewStatus
from receptionist.core.models import (
    EndedBy,
    OwnerMode,
    Resolution,
    RuleAction,
    RuleScope,
    RuleStatus,
)
from receptionist.core.triage.types import (
    ModeSource,
    NoticeChoice,
    NoticeKind,
)


class ErrorResponse(BaseModel):
    error: str  # a stable machine-readable code, e.g. call_not_found
    detail: str  # names the input and the problem


class VoiceWorkerHealth(BaseModel):
    last_seen_at: datetime | None  # the newest worker heartbeat; null if none ever beat
    is_alive: bool  # a heartbeat within the last 45 s


class HealthResponse(BaseModel):
    status: str
    owner_profile: bool  # false until onboarding saves the owner profile (L14)
    setup_complete: bool  # onboarding finished (redesign spec §6); false with no profile
    voice_worker: VoiceWorkerHealth


# --- trace reader (Plan 3a) ---------------------------------------------------------------
# JSON columns (event payloads, span attributes, post-call output) cross as stored (L40).


class LabelView(BaseModel):
    label_id: str
    verdict: Verdict
    note: str
    labeller: str
    created_at: datetime  # UTC
    step_kind: StepKind | None  # null: the call's verdict
    step_ref: str | None


class TraceListItem(BaseModel):
    call_id: str
    started_at: datetime  # UTC
    ended_at: datetime | None  # null: unfinished (crashed or still live)
    number_e164: str | None
    raw_number: str
    contact_id: str | None
    contact_name: str | None
    resolution: Resolution | None
    ended_by: EndedBy | None
    was_answered: bool
    category: str | None
    summary_line: str | None
    importance_score: float | None
    cost_usd: float | None = Field(
        description=(
            "cost saved by post-call (excludes post-call's own model call;"
            " null until post-call runs)"
        )
    )
    entry_point: EntryPoint
    config_version: str
    turn_count: int
    latest_label: LabelView | None
    labelled_steps: int  # distinct steps labelled (latest per step)
    has_failed_step: bool


class TraceListResponse(BaseModel):
    rows: list[TraceListItem]
    next_before: str | None  # opaque cursor "<started_at ISO>|<call_id>"; null on the last page


class TurnLineView(BaseModel):
    turn_seq: int
    speaker: Speaker
    text: str
    language: str
    was_interrupted: bool
    latency_ms: dict[str, int]  # per stage, e.g. {"stt_ms": 120}


class DecisionView(BaseModel):
    decision_seq: int
    turn_index: int
    goal: str
    say_hint: str
    rules_fired: list[str]
    identity_status: str
    verification: str
    risk_score: float
    risk_flags: list[str]
    purpose: str | None
    purpose_confidence: float | None
    conflicting_rules: list[str]
    weak_signals: list[str]
    relationship: str | None
    need: str | None
    importance: float | None
    mode: str | None
    actions: list[str]


class EventView(BaseModel):
    event_id: str
    kind: str
    payload: dict[str, JsonValue]  # as stored; never decoded with the event codec
    occurred_at: datetime | None
    seq: int


class SpanView(BaseModel):
    span_id: str
    parent_span_id: str | None
    name: str
    attributes: dict[str, JsonValue]
    started_at: datetime
    ended_at: datetime | None
    error: str | None


class LlmCallView(BaseModel):
    llm_call_id: str
    role: str
    model: str
    prompt_version: str
    config_version: str | None
    system_text: str
    messages: list[dict[str, str]]
    output: dict[str, JsonValue] | str | None  # null on timeout/refusal/error; text: Responder
    result: str  # ok | timeout | refusal | invalid_output | error | cancelled
    stop_reason: str | None
    latency_ms: int
    first_token_ms: int | None
    tokens_in: int
    tokens_out: int
    cache_read_tokens: int
    fallback_used: bool
    started_at: datetime
    cost_usd: float | None  # brain.pricing for this one call; null when the model has no price
    turn_index: int  # latest CallerTurnFinal at or before started_at; 0 before any caller turn


class NoticeView(BaseModel):
    notice_id: str
    kind: str
    text: str
    flags: list[str]
    created_at: datetime
    seen_at: datetime | None
    superseded_at: datetime | None


class TurnView(BaseModel):
    turn_index: int
    caller: list[TurnLineView]
    screening: list[EventView]  # ScreeningCompleted / ScreeningFailed for this turn
    decisions: list[DecisionView]
    agent: list[TurnLineView]
    spans: list[SpanView]


class EvalScoreView(BaseModel):
    check_name: str
    verdict: str
    detail: str
    scored_at: str


class TraceDetailResponse(BaseModel):
    call: TraceListItem
    summary: str | None
    entities: dict[str, JsonValue] | None
    saved_message: dict[str, JsonValue] | None
    importance_reasons: JsonValue
    relationship: str | None
    need: str | None
    timeline: list[TurnView]  # by turn_index; turn 0 holds the greeting decision
    unattached_decisions: list[DecisionView]  # turn index matches no turn
    llm_calls: list[LlmCallView]
    spans: list[SpanView]  # not grouped under a turn
    events: list[EventView]  # not grouped under a turn
    notices: list[NoticeView]
    labels: list[LabelView]  # history, oldest first
    eval_scores: list[EvalScoreView] = Field(default_factory=list)
    total_llm_cost_usd: float = Field(description="sum of priced LLM calls in this trace")
    unpriced_models: list[str]  # sorted, unique; their calls have cost_usd null


class LabelRequest(BaseModel):
    verdict: Verdict
    note: str = Field(max_length=2000)
    labeller: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    # Both or neither: a label on one step of the call (redesign spec §9); neither is the
    # call's verdict.
    step_kind: StepKind | None = None
    step_ref: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def _step_named_fully(self) -> LabelRequest:
        if (self.step_kind is None) != (self.step_ref is None):
            raise ValueError("step_kind and step_ref: give both to label a step, or neither")
        return self


class LabelCreatedResponse(BaseModel):
    label_id: str


class PromoteRequest(BaseModel):
    tags: list[str] = Field(default_factory=list)


class PromoteResponse(BaseModel):
    case_id: str


class RingAnswerRequest(BaseModel):
    answer: RingAnswer


class RingAnswerResponse(BaseModel):
    ring_id: str
    status: RingStatus


class RingCardFields(BaseModel):
    caller_label: str
    number_e164: str | None
    verification: str
    purpose_line: str
    risk_flags: list[str]


class RingCardResponse(RingCardFields):
    ring_id: str
    call_id: str
    attempt: int
    display: RingDisplay
    label: str
    created_at: datetime
    answered_at: datetime | None


class RingListResponse(BaseModel):
    rings: list[RingCardResponse]


class NoticeResponse(BaseModel):
    notice_id: str
    call_id: str | None
    kind: NoticeKind
    text: str
    flags: list[str]
    options: list[NoticeChoice]
    created_at: datetime
    seen_at: datetime | None
    response: NoticeChoice | None
    response_reply: str | None


class NoticeListResponse(BaseModel):
    notices: list[NoticeResponse]


class NoticeRespondRequest(BaseModel):
    choice: NoticeChoice


class OwnerModeRequest(BaseModel):
    mode: OwnerMode


class OwnerModeResponse(BaseModel):
    mode: OwnerMode  # effective: an automatic mode past its expiry reads as normal
    mode_source: ModeSource
    mode_expires_at: datetime | None


class TextCallRequest(BaseModel):
    caller_number: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)
    ]


class TextCallResponse(BaseModel):
    call_id: str
    answered: bool  # false: a blocked number, already finished as blocked


class TextLineRequest(BaseModel):
    text: Annotated[str, StringConstraints(max_length=500)]  # blank → 422 invalid_line


class PickerContactResponse(BaseModel):
    contact_id: str
    display_name: str
    numbers_e164: list[str]


class PickerContactsResponse(BaseModel):
    contacts: list[PickerContactResponse]


class TranscriptTurn(BaseModel):
    turn_seq: int
    turn_index: int
    speaker: Speaker
    text: str
    language: str
    was_interrupted: bool


class TranscriptDecision(BaseModel):
    """What the receptionist decided on one turn, for the Behind the scenes line."""

    turn_index: int
    goal: str
    relationship: str | None
    need: str | None
    importance: float | None
    mode: str | None
    verification: str
    purpose: str | None
    actions: list[str]


class TranscriptResponse(BaseModel):
    call_id: str
    turns: list[TranscriptTurn]
    decisions: list[TranscriptDecision]  # the latest per turn, by turn index
    resolution: Resolution | None  # null while the call is live
    ended_by: EndedBy | None
    ended_at: datetime | None


class VoiceCallResponse(BaseModel):
    room_name: str
    participant_token: str  # short-lived, for this room only; never a LiveKit secret
    livekit_url: str
    # The reserved capacity slot's permit (null when guardrails are off): the browser uses
    # it only to cancel a ticket it gave up on before an agent joined.
    permit_id: str | None
    agent_wait_seconds: int  # give up (and cancel the ticket) if no agent joined by then


class VoiceTicketCancelResponse(BaseModel):
    cancelled: bool  # False: already lapsed or cancelled, or claimed by a running call


# --- owner's call log and reviews (Plan 3c) -------------------------------------------------


class OwnerCallRowResponse(BaseModel):
    """A blocked attempt carries only call_id, started_at, the number and `blocked` (A6)."""

    call_id: str
    started_at: datetime  # UTC
    ended_at: datetime | None
    number_e164: str | None
    raw_number: str
    contact_name: str | None
    resolution: Resolution | None
    ended_by: EndedBy | None
    category: str | None
    summary_line: str | None
    importance_score: float | None
    has_saved_message: bool
    open_review_count: int
    is_aborted: bool  # ended by an internal error (L32)
    was_answered: bool  # false: a blocked attempt, shown as a minimal record


class OwnerCallListResponse(BaseModel):
    rows: list[OwnerCallRowResponse]
    next_before: str | None  # opaque cursor "<started_at ISO>|<call_id>"; null on the last page


class ReviewCallerResponse(BaseModel):
    """What a review card shows about the caller (redesign spec §8.1)."""

    number_e164: str | None
    name_given: str | None  # the name they gave, as post-call read it
    said: str | None  # the caller's longest line, at most 240 characters
    outcome: Resolution | None
    call_count: int | None
    called_at: datetime


class ReviewResponse(BaseModel):
    review_id: str
    call_id: str
    question: str
    options: list[str]  # choice values as stored, e.g. "block+decline_org"
    context: dict[str, str]
    status: ReviewStatus
    answer_choice: str | None  # the owner's stored choice; null while open
    caller: ReviewCallerResponse | None  # null when its call can't be read


class OwnerCallDetailResponse(BaseModel):
    row: OwnerCallRowResponse
    summary: str | None
    saved_message: dict[str, JsonValue] | None  # who, what, callback number, as stored
    turns: list[TranscriptTurn]  # as heard, in write order
    notices: list[NoticeResponse]
    cost_usd: float | None = Field(
        description=(
            "cost saved by post-call (excludes post-call's own model call;"
            " null until post-call runs)"
        )
    )
    reviews: list[ReviewResponse]  # open first


class FalseEmergencyRate(BaseModel):
    not_emergency: int  # answered "not an emergency"
    answered: int  # answered either way; "no change" counts toward neither


class CallStatsResponse(BaseModel):
    false_emergency: FalseEmergencyRate = Field(
        description=(
            "Over every 'Was it really an emergency?' review. Withheld numbers are never"
            " asked, so their emergency claims are not counted (L38)."
        )
    )


class ReviewListResponse(BaseModel):
    reviews: list[ReviewResponse]  # open reviews, newest first


class ReviewAnswerRequest(BaseModel):
    choice: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    free_text: Annotated[str, StringConstraints(max_length=500)] | None = None  # for "custom"
    contact_id: str | None = None  # for "add_to_contact"


class RuleResponse(BaseModel):
    rule_id: str
    scope: RuleScope
    target: str  # a contact id, an E.164 number or a word/phrase, by scope
    action: RuleAction
    instruction: str
    status: RuleStatus
    source: str
    origin_call_id: str | None  # the call the rule came from, if any
    replaces: str | None  # a proposed replacement names the rule it would replace
    replaced_by: str | None  # the rule that replaced this one


class ReviewAnswerResponse(BaseModel):
    rules: list[RuleResponse]  # a custom answer's parsed rule comes back proposed (A7)
    replaced: list[str]  # rule ids this answer replaced
    already_applied: bool  # true: an earlier answer won; this is its stored result


class RuleListResponse(BaseModel):
    rules: list[RuleResponse]  # every status; by scope (contact, number, word), newest first


class RuleInstructionRequest(BaseModel):
    instruction: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]


class ReplacementConfirmedResponse(BaseModel):
    rule: RuleResponse  # the replacement, now active
    replaced: RuleResponse  # the old rule, now disabled, with replaced_by set


# --- Rules & Memory (Plan 3c Task 5) ---------------------------------------------------------


class OrgResponse(BaseModel):
    org_id: str
    name: str
    aliases: list[str]  # confirmed by the owner
    rejected_aliases: list[str]  # stored by key
    linked_numbers: list[str]  # learned by post-call; shown, never a rule
    alias_questions_enabled: bool


class BlockedNumberResponse(BaseModel):
    number_e164: str
    blocked_at: datetime
    origin_call_id: str | None


class BlockedNumberListResponse(BaseModel):
    numbers: list[BlockedNumberResponse]  # most recently blocked first


class OrgListResponse(BaseModel):
    orgs: list[OrgResponse]


class OrgCreateRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class OrgCreatedResponse(BaseModel):
    org_id: str
    name: str
    aliases: list[str]


class AliasSuggestionsResponse(BaseModel):
    suggestions: list[str]  # safe aliases for one-tap confirmation


class AliasRequest(BaseModel):
    alias: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class NumberMemoryResponse(BaseModel):
    number_e164: str
    call_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    identity_claims: list[str]
    org_name: str | None
    last_resolution: Resolution | None
    forward_grant_expires_at: datetime | None  # only while active
    decline_hold_expires_at: datetime | None  # only while active


class NumberMemoryListResponse(BaseModel):
    numbers: list[NumberMemoryResponse]  # newest last_seen_at first


class ContactResponse(BaseModel):
    contact_id: str
    display_name: str
    aliases: list[str]
    numbers_e164: list[str]
    relationship: str | None
    tags: list[str]
    is_vip: bool
    notes: str | None
    spoken_form_override: str | None
    spoken_name: str  # how the call says it


class ContactListResponse(BaseModel):
    contacts: list[ContactResponse]


class ContactEditRequest(BaseModel):
    display_name: Annotated[str, StringConstraints(max_length=200)]  # blank → 422
    relationship: Annotated[str, StringConstraints(max_length=100)] | None
    tags: list[Annotated[str, StringConstraints(max_length=50)]] = Field(max_length=20)
    is_vip: bool
    notes: Annotated[str, StringConstraints(max_length=1000)] | None
    spoken_form_override: Annotated[str, StringConstraints(max_length=200)] | None


class NameTokenResponse(BaseModel):
    token: str
    is_name: bool
    devanagari: str | None
    spoken_form: str
    source: str  # llm | owner | eval_fix | romanised_fallback
    contact_count: int  # contacts one fix changes


class NameTokenListResponse(BaseModel):
    tokens: list[NameTokenResponse]


class NameTokenEditRequest(BaseModel):
    devanagari: Annotated[str, StringConstraints(max_length=100)] | None
    spoken_form: Annotated[str, StringConstraints(max_length=100)]  # blank → 422


class SpeechPreviewRequest(BaseModel):
    # Up to four 200-character onboarding fields plus the fixed disclosure and opener.
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


# --- onboarding (Plan 3c Task 7) ---------------------------------------------------------

_Field200 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ProfileRequest(BaseModel):
    display_name: _Field200
    spoken_name: _Field200  # how the call voice says the owner's name
    pronoun_subject: _Field200
    pronoun_object: _Field200
    assistant_name: str = ""  # ignored; always derived from spoken_name
    delivery_instructions: _Field200
    delivery_faq: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class GreetingPreviewRequest(ProfileRequest):
    caller_name: Annotated[str, StringConstraints(max_length=200)] | None  # null: unknown caller


class GreetingPreviewResponse(BaseModel):
    text: str  # what the call would say first (core.greeting.greeting)


class OwnerProfileResponse(BaseModel):
    display_name: str
    spoken_name: str
    pronoun_subject: str
    pronoun_object: str
    assistant_name: str
    delivery_instructions: str
    delivery_faq: str
    mode: OwnerMode  # as stored; a new profile starts normal
    mode_source: ModeSource
    mode_expires_at: datetime | None


class SkippedRow(BaseModel):
    row: int  # the file's row (CSV: line number; vCard: card number)
    reason: str


class ContactImportResponse(BaseModel):
    imported: int
    skipped: list[SkippedRow]  # every row not imported (or imported with a number dropped)
    duplicate_numbers: list[str]  # numbers another contact already has
    queued_tokens: list[str]  # names sent for transliteration


class DemoResetResponse(BaseModel):
    imported: int  # demo contacts written


class ReadyResponse(BaseModel):
    status: Literal["ok"]
