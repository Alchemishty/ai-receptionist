"""After a call: summary, entities, cost, number memory and the owner's learning questions
(spec §7.7). It never records the message or decides whether the owner is notified."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from receptionist.brain.llm_schemas import PostCallAnalysis
from receptionist.brain.ports.call_context import bind_call
from receptionist.brain.ports.models import ChatModel, ModelRole, StructuredRequest
from receptionist.brain.ports.storage import (
    CallBundle,
    CallStore,
    MemoryUpdate,
    NewReviewItem,
    NumberMemoryStore,
    OrgStore,
    PostCallReport,
    ReviewStore,
    Speaker,
    StoredAnalysis,
)
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.pricing import cost_usd
from receptionist.brain.prompts import load_prompt
from receptionist.core.call.events import CallerFileReady
from receptionist.core.config import TimeoutConfig
from receptionist.core.event_codec import decode_event
from receptionist.core.ids import CallId
from receptionist.core.models import CREDENTIAL_REQUESTS, PurposeCategory, Resolution
from receptionist.core.phone import callback_e164
from receptionist.core.review_flow import next_review
from receptionist.core.triage.types import Need

_PROMPT = load_prompt("post_call_v4")


class QuestionKind(StrEnum):
    """The learning questions (spec §7.7); each is asked at most once per call."""

    RISK_FLAGGED = "risk_flagged"
    IDENTITY_CHECK = "identity_check"
    PRIOR_CONTACT = "prior_contact"
    NEW_NUMBER_PERSONAL = "new_number_personal"
    EMERGENCY_CHECK = "emergency_check"
    NUMBER_HANDLING = "number_handling"
    COMPANY_HANDLING = "company_handling"
    RULE_CONFLICT = "rule_conflict"  # same-precedence rules disagreed: the owner resolves it


@dataclass(frozen=True)
class ReviewQuestion:
    kind: QuestionKind
    question: str
    options: tuple[str, ...]
    context: Mapping[str, str] = field(default_factory=dict)  # what the answer acts on

    def key_for(self, call_id: CallId) -> str:
        return f"{call_id}:review-v2:0"


def _saved_contact_context(bundle: CallBundle) -> str:
    """Use the recorded call-time identity, independent of later contact edits."""
    for stored in bundle.events:
        if stored.kind != "CallerFileReady":
            continue
        event = decode_event(
            stored.kind,
            stored.payload,
            event_id=stored.event_id,
            occurred_at=stored.occurred_at,
        )
        assert isinstance(event, CallerFileReady)
        contact = event.caller_file.contact
        if contact is None:
            return "none"
        return json.dumps(
            {"display_name": contact.display_name, "relationship": contact.relationship},
            ensure_ascii=False,
        )
    return "unavailable (no recorded caller file)"


def _render(bundle: CallBundle) -> str:
    transcript = "\n".join(
        f"{'Caller' if t.speaker is Speaker.CALLER else 'Receptionist'} "
        f"[turn {t.turn_index}]: {t.text}"
        for t in bundle.turns
    )
    decisions = "\n".join(
        f"turn {d.turn_index}: {d.goal} (purpose={d.purpose}, risk={d.risk_flags or 'none'})"
        for d in bundle.decisions
    )
    call = bundle.call
    resolution = call.resolution.value if call.resolution else "unknown"
    ended_by = call.ended_by.value if call.ended_by else "unknown"
    return (
        f"Saved contact at call time: {_saved_contact_context(bundle)}\n"
        f"Resolution: {resolution} (ended by {ended_by})\n\nTranscript:\n{transcript}"
        f"\n\nDecisions:\n{decisions}"
    )


def _restricted_quotes(bundle: CallBundle, analysis: PostCallAnalysis) -> tuple[str, ...]:
    """Require review evidence to come verbatim from the specified caller turn."""
    quotes: list[str] = []
    for evidence in analysis.restricted_request_evidence:
        if not evidence.quote.strip() or not any(
            t.speaker is Speaker.CALLER
            and t.turn_index == evidence.turn_index
            and evidence.quote in t.text
            for t in bundle.turns
        ):
            raise ValueError(
                f"restricted_request_evidence: quote for caller turn {evidence.turn_index} "
                "does not match the transcript"
            )
        quotes.append(evidence.quote)
    return tuple(dict.fromkeys(quotes))


def _flagged(bundle: CallBundle, analysis: PostCallAnalysis) -> ReviewQuestion | None:
    # Live risk is a routing input and audit trail, not proof that an owner question is needed.
    # Reassess restricted requests over the whole transcript in the existing post-call pass.
    flags = {f for d in bundle.decisions for f in d.risk_flags} - {"requests_restricted_info"}
    _restricted_quotes(bundle, analysis)  # every quote must still match the transcript
    # Only credential requests are suspicious; asking where the owner is, when she's free, for
    # an address or someone's number is ordinary (owner, 2026-11-18).
    quotes = tuple(
        dict.fromkeys(
            e.quote
            for e in analysis.restricted_request_evidence
            if e.request in CREDENTIAL_REQUESTS
        )
    )
    if quotes:
        flags.add("requests_restricted_info")
    if not flags:
        return None
    evidence = " Caller asked: " + " / ".join(f"“{quote}”" for quote in quotes) if quotes else ""
    return ReviewQuestion(
        QuestionKind.RISK_FLAGGED,
        f"Flagged ({', '.join(sorted(flags))}): {analysis.summary_line}.{evidence}",
        ("risk_yes", "risk_no", "risk_unsure"),
    )


def _prior_contact(bundle: CallBundle, analysis: PostCallAnalysis) -> ReviewQuestion | None:
    was_connected = bundle.call.resolution is Resolution.CONNECTED  # the owner knows
    if bundle.call.contact_id or was_connected:
        return None
    if not (analysis.claims_prior_contact and analysis.org_name):
        return None
    return ReviewQuestion(
        QuestionKind.PRIOR_CONTACT,
        f"{analysis.org_name} says you contacted them. Did you?",
        ("prior_yes", "prior_no", "prior_unsure"),
    )


def _identity_check(bundle: CallBundle, analysis: PostCallAnalysis) -> ReviewQuestion | None:
    if (
        bundle.call.contact_id
        or not analysis.caller_name
        or (
            analysis.category
            not in (
                PurposeCategory.PERSONAL,
                PurposeCategory.EMERGENCY,
                PurposeCategory.BUSINESS_SERVICE,
            )
            and _emergency(bundle, analysis) is None
        )
    ):
        return None
    relationship = f" ({analysis.claimed_relationship})" if analysis.claimed_relationship else ""
    return ReviewQuestion(
        QuestionKind.IDENTITY_CHECK,
        f"Was this really {analysis.caller_name}{relationship}?",
        ("identity_confirmed", "identity_incorrect", "no_change"),
    )


def _predicted_severity(bundle: CallBundle) -> str | None:
    # Use recorded, acting screening results, not a second model's hindsight judgement.
    acted = {d.turn_index for d in bundle.decisions}
    latest: str | None = None
    for event in bundle.events:
        if event.kind != "ScreeningCompleted" or event.payload.get("turn_index") not in acted:
            continue
        claim = event.payload.get("claim")
        intent = claim.get("intent") if isinstance(claim, dict) else None
        severity = intent.get("emergency_severity") if isinstance(intent, dict) else None
        if severity in ("extreme", "critical", "claimed"):
            latest = str(severity)
    return latest


def _emergency(bundle: CallBundle, analysis: PostCallAnalysis) -> ReviewQuestion | None:
    severity = _predicted_severity(bundle)
    if severity is None and not any(d.need == Need.EMERGENCY.value for d in bundle.decisions):
        return None
    predicted = severity or "claimed"
    return ReviewQuestion(
        QuestionKind.EMERGENCY_CHECK,
        f"Was this a real emergency? I classified this as {predicted} emergency severity: "
        f"{analysis.summary_line}. "
        "What severity should it have been?",
        ("severity_extreme", "severity_critical", "severity_claimed", "severity_none", "no_change"),
        {"predicted_severity": predicted, "feedback_purpose": "evaluation_and_tuning"},
    )


def _rule_conflict(bundle: CallBundle) -> ReviewQuestion | None:
    conflicting = tuple(
        dict.fromkeys(rule_id for d in bundle.decisions for rule_id in d.conflicting_rules)
    )
    if not conflicting:
        return None
    return ReviewQuestion(
        QuestionKind.RULE_CONFLICT,
        "Two of your rules matched this call and disagreed. Which should remain active? "
        "I will show the effects before you confirm any changes.",
        (*(f"prefer_rule:{rule_id}" for rule_id in conflicting), "custom", "no_change"),
        {"conflicting_rules": ",".join(conflicting)},
    )


def learning_questions(
    bundle: CallBundle, analysis: PostCallAnalysis
) -> tuple[ReviewQuestion, ...]:
    """The owner's learning questions about one call, at most one of each kind, in the
    spec's order (§7.7). Post-call never asks about messages, errors or degraded checks:
    the call's own notice tells the owner about those (§7.5)."""
    context = {
        k: v
        for k, v in {
            "number_e164": bundle.call.number_e164,
            "caller_name": analysis.caller_name,
            "org_name": analysis.org_name,
            "summary_line": analysis.summary_line,
        }.items()
        if v
    }
    for key, candidate in (
        ("emergency_question", _emergency(bundle, analysis)),
        ("risk_question", _flagged(bundle, analysis)),
        ("identity_question", _identity_check(bundle, analysis)),
        ("prior_contact_question", _prior_contact(bundle, analysis)),
        ("conflict_question", _rule_conflict(bundle)),
    ):
        if candidate is not None:
            context[key] = candidate.question
            if key == "emergency_question":
                context.update(candidate.context)
            if key == "conflict_question":
                context.update(candidate.context)
    if not any(key.endswith("_question") for key in context):
        return ()
    first = next_review(bundle.call.call_id, context)
    if first is None:
        return ()
    return (
        ReviewQuestion(
            QuestionKind(first.context["review_stage"]),
            first.question,
            first.options,
            first.context,
        ),
    )


class PostCallWorker:
    def __init__(
        self,
        model: ChatModel,
        calls: CallStore,
        memory: NumberMemoryStore,
        orgs: OrgStore,
        reviews: ReviewStore,
        timeouts: TimeoutConfig,
        tracer: Tracer,
    ) -> None:
        self._model = model
        self._calls = calls
        self._memory = memory
        self._orgs = orgs
        self._reviews = reviews
        self._timeouts = timeouts
        self._tracer = tracer

    async def mark_unavailable(self, call_id: CallId) -> None:
        """Post-call failed for good: the owner still sees the call, with the transcript."""
        bundle = await self._calls.load_for_post_call(call_id)
        await self._reviews.create(
            NewReviewItem(
                call_id,
                "Call summary unavailable: open the transcript to see what happened.",
                ("no_change",),
                {"number_e164": bundle.call.number_e164} if bundle.call.number_e164 else {},
                f"{call_id}:summary_unavailable",  # one item even if this runs twice (S10)
            )
        )

    async def process(self, call_id: CallId) -> PostCallReport:
        bundle = await self._calls.load_for_post_call(call_id)
        with bind_call(call_id, bundle.call.config_version):
            return await self._process(call_id, bundle)

    async def _process(self, call_id: CallId, bundle: CallBundle) -> PostCallReport:
        resolution = bundle.call.resolution
        if resolution is None:
            raise ValueError(
                f"call {call_id} has no resolution; it never ended, so it can't be summarised"
            )
        analysis = await self._analysis(call_id, bundle)
        report = self._report(bundle, analysis, resolution)
        await self._calls.save_post_call(call_id, report)
        number = bundle.call.number_e164
        if number is not None:
            await self._memory.record_call(
                call_id, MemoryUpdate(number, analysis.caller_name, analysis.org_name, resolution)
            )
            if analysis.org_name:
                org = await self._orgs.get_or_create(analysis.org_name)
                await self._orgs.link_number(org.org_id, number)
        context = {
            k: v
            for k, v in {
                "number_e164": number,
                "org_name": analysis.org_name,
                "caller_name": analysis.caller_name,
                "summary_line": analysis.summary_line,
            }.items()
            if v
        }
        for question in learning_questions(bundle, analysis):
            # A dedupe key already taken (this call's question on a retry) creates nothing.
            await self._reviews.create(
                NewReviewItem(
                    call_id,
                    question.question,
                    question.options,
                    {**context, **question.context},
                    question.key_for(call_id),
                )
            )
        return report

    async def _analysis(self, call_id: CallId, bundle: CallBundle) -> PostCallAnalysis:
        """The checkpoint: reuse the analysis saved under the current prompt version, else
        ask Sonnet and save its answer before any other effect (at-least-once runs)."""
        stored = await self._calls.load_analysis(call_id)
        if stored is not None and stored.prompt_version == _PROMPT.version:
            analysis = PostCallAnalysis.model_validate(stored.analysis)
            _restricted_quotes(bundle, analysis)
            return analysis
        async with self._tracer.span("post_call.process", call_id=call_id):
            analysis = await self._model.structured(
                StructuredRequest(
                    ModelRole.POST_CALL,
                    _PROMPT.text,
                    _render(bundle),
                    PostCallAnalysis,
                    self._timeouts.post_call_seconds,
                    _PROMPT.version,
                    max_output_tokens=4000,
                )
            )
            _restricted_quotes(bundle, analysis)  # reject fabricated evidence before checkpointing
        await self._calls.save_analysis(
            call_id, StoredAnalysis(analysis.model_dump(mode="json"), _PROMPT.version)
        )
        return analysis

    def _report(
        self, bundle: CallBundle, analysis: PostCallAnalysis, resolution: Resolution
    ) -> PostCallReport:
        entities = {
            k: v
            for k, v in {
                "caller_name": analysis.caller_name,
                "org_name": analysis.org_name,
                "callback_number": callback_e164(analysis.callback_number or ""),
                "deadline": analysis.deadline,
                "claimed_relationship": analysis.claimed_relationship,
            }.items()
            if v
        }
        return PostCallReport(
            analysis.summary_line,
            analysis.summary,
            analysis.category.value,
            resolution,
            entities,
            cost_usd(bundle.llm_calls),
        )
