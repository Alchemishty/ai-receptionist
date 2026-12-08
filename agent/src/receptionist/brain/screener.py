"""The screener chain: extract claims → canonicalise (step ①½) → find candidates in the
directory snapshot (step ②) → score → adjudicate.

Risk and consistency are not computed here: the phase computes them from its history
(identity design §3.5). Every failure is raised as a `ScreenerError` naming its stage, never
turned into empty claims (runtime design §7.7). The claimed company's rules come from the
snapshot, so screening makes no store query."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import replace

import httpx
from pydantic import ValidationError

from receptionist.brain.directory import Directory
from receptionist.brain.llm_schemas import (
    Adjudication,
    ExtractedClaims,
    SparseClaimEdits,
    SparseClaimUpdate,
)
from receptionist.brain.one_model import OneModel
from receptionist.brain.ports.directory import DirectorySnapshot
from receptionist.brain.ports.models import (
    ChatModel,
    InvalidModelOutput,
    ModelFailure,
    ModelRole,
    ModelTimeout,
    StructuredRequest,
)
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.prompts import load_prompt
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.events import ScreenerStage, ScreeningCompleted
from receptionist.core.call.turn_plan import ConversationState
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.identity.canonical import (
    CanonicalClaim,
    NameConfirmation,
    canonicalise,
    find_candidates,
    inferred_labels,
)
from receptionist.core.models import (
    CallerFile,
    Candidate,
    Claims,
    Contact,
    IdentityRecord,
    IdentityStatus,
    OwnerProfile,
    PurposeCategory,
    RuleAction,
    Verification,
)
from receptionist.core.phone import digits_from_speech
from receptionist.core.rule_matching import resolve_rules
from receptionist.core.scoring import score_candidates
from receptionist.core.triage.scoring import can_answer_dropoff

_EXTRACT = load_prompt("extract_claim_updates_v1")
_ADJUDICATE = load_prompt("adjudicate_v1")
MAX_TRANSCRIPT_CHARACTERS = 4000


class ScreenerError(Exception):
    """A screening that produced no result. `stage` becomes the ScreeningFailed cause."""

    def __init__(self, stage: ScreenerStage, detail: str) -> None:
        super().__init__(f"screening failed at {stage.value}: {detail}")
        self.stage = stage


def _render(transcript: Sequence[TranscriptLine]) -> str:
    lines = [
        f"{'Caller' if line.speaker is Speaker.CALLER else 'Receptionist'}: {line.text}"
        for line in transcript
    ]
    return "\n".join(lines)[-MAX_TRANSCRIPT_CHARACTERS:]


class Screener:
    def __init__(
        self,
        model: ChatModel,
        directory: Directory,
        config: PolicyConfig,
        timeouts: TimeoutConfig,
        tracer: Tracer,
        one_model: OneModel | None = None,
    ) -> None:
        self._model = model
        self._directory = directory
        self._config = config
        self._timeouts = timeouts
        self._tracer = tracer
        self._one_model = one_model

    @property
    def one_model(self) -> OneModel | None:
        return self._one_model

    async def screen(
        self,
        turn_index: int,
        transcript: Sequence[TranscriptLine],
        caller_file: CallerFile,
        pending_confirmation: str | None = None,
        prior: Claims | None = None,
        on_sentence: Callable[[str], None] | None = None,
        *,
        conversation: ConversationState | None = None,
    ) -> ScreeningCompleted:
        """Screen one turn. `pending_confirmation` is the name a confirmation just asked
        about ("Sorry, was that Rohit?"), if one is pending (design §3.7)."""
        if self._one_model is not None:
            try:
                async with self._tracer.span("screener.one_model"):
                    plan, claims = await self._one_model.propose(
                        transcript,
                        caller_file,
                        prior,
                        self._timeouts.screener_call_seconds,
                        on_sentence,
                        conversation,
                        turn_index,
                    )
            except httpx.TimeoutException as error:
                raise ScreenerError(ScreenerStage.TIMEOUT, "turn model timed out") from error
            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValidationError) as error:
                raise ScreenerError(ScreenerStage.INVALID_OUTPUT, "turn model failed") from error
            snapshot = self._directory.current()
            claim = canonicalise(claims, snapshot.names, snapshot.org_index, NameConfirmation.NONE)
            verification = (
                Verification.NUMBER_MATCH if caller_file.contact else Verification.ANONYMOUS
            )
            identity = IdentityRecord(IdentityStatus.NONE, verification, (), 0)
            return ScreeningCompleted(turn_index, claim, identity, plan)
        latest = next((t for t in reversed(transcript) if t.speaker is Speaker.CALLER), None)
        spoken_digits = digits_from_speech(latest.text) if latest else None
        extracted = await self._extract(
            transcript,
            caller_file,
            pending_confirmation,
            prior,
            latest.language if latest else "en",
        )
        # Callback evidence must come from a caller turn, never our own readback.
        caller_digits = {
            digits
            for line in transcript
            if line.speaker is Speaker.CALLER
            and (digits := digits_from_speech(line.text)) is not None
        }
        callback = digits_from_speech(extracted.callback_digits or "")
        if callback not in caller_digits:
            callback = None
        requested = extracted.requested_person
        if requested is not None and names_owner(requested, caller_file.owner):
            # The model named the owner as the person wanted (golden run, 2026-11-18): that is
            # a call for the owner, never a recipient question.
            requested = None
        claims = extracted.model_copy(
            update={"callback_digits": callback, "requested_person": requested}
        ).to_claims(spoken_digits)
        quote = " ".join((extracted.delivery_dropoff_quote or "").casefold().split())
        if (
            claims.purpose is PurposeCategory.DELIVERY
            and latest is not None
            and quote
            and quote in " ".join(latest.text.casefold().split())
        ):
            claims = replace(
                claims,
                delivery_dropoff_requested=True,
                has_concrete_reason=True,
                request_resolved=False,
            )
        # With nothing pending, a stray "yes" can't resolve a pair (review I12).
        confirmation = (
            extracted.name_confirmation if pending_confirmation else NameConfirmation.NONE
        )
        snapshot = self._directory.current()
        claim = canonicalise(claims, snapshot.names, snapshot.org_index, confirmation)
        identity = await self._identify(claim, transcript, caller_file, snapshot)
        return ScreeningCompleted(turn_index, claim, identity)

    async def _extract(
        self,
        transcript: Sequence[TranscriptLine],
        caller_file: CallerFile,
        pending_confirmation: str | None,
        prior: Claims | None,
        language: str,
    ) -> ExtractedClaims:
        stored = json.dumps(SparseClaimUpdate.stored_facts(prior), ensure_ascii=False)
        rendered = (
            f"Stored caller facts: {stored}\n\n"
            + _render(transcript)
            + _delivery_section(caller_file)
            + _people_section(caller_file)
        )
        if pending_confirmation:
            rendered += (
                f'\n\nPending name confirmation: the receptionist asked "Sorry, was that '
                f'{pending_confirmation}?"'
            )
        request = StructuredRequest(
            ModelRole.SCREENER,
            _EXTRACT.text,
            rendered,
            SparseClaimEdits,
            self._timeouts.screener_call_seconds,
            _EXTRACT.version,
        )
        async with self._tracer.span("screener.extract") as span:
            try:
                edits = await self._model.structured(request)
                extracted = edits.to_update().apply(prior, language)
            except ValueError as failure:
                span.error("invalid sparse claim edit")
                raise ScreenerError(
                    ScreenerStage.INVALID_OUTPUT, "claim edits did not validate"
                ) from failure
            except ModelFailure as failure:
                span.error(f"{failure.result}: {failure}")
                raise ScreenerError(
                    _extract_stage(failure), f"claim extraction failed ({failure.result})"
                ) from failure
            span.set(purpose=extracted.purpose.value, confidence=extracted.purpose_confidence)
            return extracted

    async def _identify(
        self,
        claim: CanonicalClaim,
        transcript: Sequence[TranscriptLine],
        caller_file: CallerFile,
        snapshot: DirectorySnapshot,
    ) -> IdentityRecord:
        if caller_file.contact is not None:
            saved = Candidate(caller_file.contact, 1.0, ("saved number",))
            return IdentityRecord(
                IdentityStatus.SINGLE_STRONG, Verification.NUMBER_MATCH, (saved,), 0
            )
        names = snapshot.names
        if claim.name is None:
            return score_candidates(claim, [], names, self._config)
        async with self._tracer.span("screener.candidates") as span:
            ids = find_candidates(claim.name, claim.surname, names, self._config.candidate_limit)
            contacts = [snapshot.contacts_by_id[contact_id] for contact_id in ids]
            identity = score_candidates(claim, contacts, names, self._config)
            span.set(candidates=len(contacts), status=identity.status.value)
        if identity.status not in (IdentityStatus.AMBIGUOUS, IdentityStatus.CONTRADICTED):
            return identity
        if can_answer_dropoff(caller_file, claim):
            caller_turns = [line.text for line in transcript if line.speaker is Speaker.CALLER]
            if len(caller_turns) == 1:
                rule = resolve_rules(
                    caller_file, caller_turns, claim.org.surface if claim.org else None
                )
                if not rule.conflicts and rule.action in (None, RuleAction.NEVER_RING):
                    # An initial drop-off can skip identity adjudication when owner rules
                    # cannot redirect the call to a handoff or message.
                    return identity
        return await self._adjudicate(identity, transcript)

    async def _adjudicate(
        self, identity: IdentityRecord, transcript: Sequence[TranscriptLine]
    ) -> IdentityRecord:
        described = "\n".join(
            f"- {c.contact.display_name}: relationship={c.contact.relationship or 'unknown'}, "
            f"tags={', '.join(c.contact.tags) or 'none'}, notes={c.contact.notes or 'none'}, "
            # Inferred from the saved name, not stated by the owner (owner, 2026-11-18).
            "labels inferred from saved name="
            f"{', '.join(sorted(_labels(c.contact))) or 'none'}, "
            f"evidence={', '.join(c.evidence)}"
            for c in identity.candidates
        )
        request = StructuredRequest(
            ModelRole.SCREENER,
            _ADJUDICATE.text,
            f"Candidates:\n{described}\n\nCall so far:\n{_render(transcript)}",
            Adjudication,
            self._timeouts.screener_call_seconds,
            _ADJUDICATE.version,
        )
        async with self._tracer.span("screener.adjudicate") as span:
            try:
                verdict = await self._model.structured(request)
            except ModelFailure as failure:
                span.error(f"{failure.result}: {failure}")
                return identity
            span.set(verdict=verdict.verdict)
        return _apply_verdict(identity, verdict)


def _labels(contact: Contact) -> frozenset[str]:
    return inferred_labels((contact.display_name, *contact.aliases))


def _delivery_section(caller_file: CallerFile) -> str:
    """The owner's delivery instructions and FAQ, so the screener can tell whether a rider's
    question is answered by them or `needs_owner` (spec §7.5 Delivery). Shareable text only."""
    owner = caller_file.owner
    return (
        "\n\nDelivery instructions and FAQ (judge needs_owner for delivery calls):\n"
        f"Instructions: {owner.delivery_instructions or '(none)'}\n"
        f"FAQ: {owner.delivery_faq or '(none)'}"
    )


_TITLES = frozenset({"sir", "madam", "maam", "ma'am", "ji", "mr", "mrs", "ms", "miss"})


def names_owner(requested_person: str, owner: OwnerProfile) -> bool:
    """True when every word of the requested name (titles aside) is a word of the owner's
    display or spoken name: "Meera", "Meera ji", "Meera Iyer", "Iyer madam"."""
    owner_words = {
        w.strip(".,").casefold() for w in f"{owner.display_name} {owner.spoken_name}".split()
    }
    words = [w.strip(".,").casefold() for w in requested_person.split()]
    named = [w for w in words if w and w not in _TITLES]
    return bool(named) and all(w in owner_words for w in named)


def _people_section(caller_file: CallerFile) -> str:
    """Whose phone this is and the family on their contacts, so the screener can tell when
    the caller asks for someone else, and whether that person is known (extract_claims_v8)."""
    family = "\n".join(f"- {name}" for name in caller_file.family_names) or "(none)"
    return (
        f"\n\nPhone owner: {caller_file.owner.spoken_name}"
        f"\nFamily on the owner's contacts:\n{family}"
    )


def _extract_stage(failure: ModelFailure) -> ScreenerStage:
    if isinstance(failure, InvalidModelOutput):
        return ScreenerStage.INVALID_OUTPUT
    if isinstance(failure, ModelTimeout):
        return ScreenerStage.TIMEOUT
    return ScreenerStage.EXTRACT


def _apply_verdict(identity: IdentityRecord, verdict: Adjudication) -> IdentityRecord:
    if verdict.verdict == "doubtful":
        return replace(identity, status=IdentityStatus.CONTRADICTED)
    if verdict.verdict == "chosen":
        chosen = [
            c for c in identity.candidates if c.contact.display_name == verdict.chosen_display_name
        ]
        if len(chosen) == 1:
            others = tuple(c for c in identity.candidates if c is not chosen[0])
            return replace(
                identity, status=IdentityStatus.SINGLE_STRONG, candidates=(chosen[0], *others)
            )
    return identity
