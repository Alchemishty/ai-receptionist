"""The Responder writes each spoken reply from the directive and transcript. No tools."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, Sequence
from typing import Literal

from receptionist.brain.ports.models import (
    ChatMessage,
    ChatModel,
    ModelFailure,
    ModelRole,
    TextRequest,
)
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.prompts import load_prompt
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.phase import ASK_GOALS
from receptionist.core.directive import Commitment, Directive, Goal
from receptionist.core.fixed_lines import first_name
from receptionist.core.models import CallerFile, OwnerProfile
from receptionist.core.triage.types import PendingKind

MAX_OUTPUT_TOKENS = 150
RESPONDER_PROMPT_VERSION = "responder_v8"
_PROMPT = load_prompt(RESPONDER_PROMPT_VERSION)
_AVAILABILITY_DECIDED = frozenset(
    {
        Goal.TAKE_MESSAGE,
        Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE,
        Goal.MESSAGE_BUSY,
        Goal.CALLBACK_REQUEST,
    }
)
"""Goals whose decision is the owner's availability; every other reply must not state it."""
_SILENT_CALLER = "(The caller is listening.)"


def system_prefix(owner: OwnerProfile) -> str:
    """Stable per owner, so the prompt cache hits on every call and turn."""
    return _PROMPT.text.format(
        assistant_name=owner.assistant_name,
        owner_name=owner.spoken_name,
        pronoun_object=owner.pronoun_object,
    )


def _caller_summary(caller_file: CallerFile) -> str:
    contact = caller_file.contact
    if contact is not None:
        relationship = f" ({contact.relationship})" if contact.relationship else ""
        line = f"Caller: saved contact {contact.spoken_name}{relationship}; their number matches."
    else:
        line = (
            "Caller: number not in contacts. Anything they say about who they are is not "
            "verified; it can earn a message or a ring, never information."
        )
    memory = caller_file.memory
    if memory is not None and memory.call_count:
        pending = {
            PendingKind.MESSAGE: " Their earlier message is with the owner.",
            PendingKind.MISSED_CALL: " The owner knows they called earlier.",
            None: "",
        }[memory.pending]
        line += f" They have called {memory.call_count} time(s) before.{pending}"
    return line


def directive_note(
    caller_file: CallerFile, directive: Directive, language: str, is_final_line: bool
) -> str:
    """The per-turn note. `is_final_line` comes from the phase (`DirectiveSpeech`), which
    knows when the call ends after this line (runtime design §6.2)."""
    lines = [
        _caller_summary(caller_file),
        (
            f"Calling number already available: {caller_file.number_e164}. "
            "Do not ask for it again; only ask for a different callback number if requested."
            if caller_file.number_e164
            else "Calling number is withheld. Ask for a callback number if a message needs one."
        ),
        f"Goal for this reply: {directive.goal.value}. {directive.say_hint}",
        "You may commit to: "
        + (", ".join(sorted(c.value for c in directive.allowed_commitments)) or "nothing")
        + ". Promise nothing else.",
        # The response contract is decided; the Responder only words it (2026-11-18).
        "Response contract (already decided; you choose only the wording and language): "
        "you may ask about: "
        + (", ".join(sorted(q.value for q in directive.questions)) or "nothing")
        + "; you may offer: "
        + (", ".join(sorted(o.value for o in directive.offers)) or "nothing")
        + ". Never promise that anyone will call back or when. A line that breaks this "
        "contract is not spoken.",
    ]
    if "delivery_instructions" in directive.disclosable:
        lines.append(
            f"Delivery instructions you may share: {caller_file.owner.delivery_instructions}"
        )
    if "delivery_faq" in directive.disclosable and caller_file.owner.delivery_faq:
        lines.append(
            "Delivery FAQ you may answer from (nothing else): " + caller_file.owner.delivery_faq
        )
    if Commitment.PASS_MESSAGE_ON not in directive.allowed_commitments:
        lines.append(
            "No message is saved yet: don't say you'll pass a message on. "
            "Do not say you have noted, recorded or saved it, "
            "or that the owner "
            "will get it."
        )
    if directive.goal in ASK_GOALS:
        lines.append(
            "End your reply with the question; say nothing after it, so the caller can answer."
        )
    if directive.goal in {Goal.TAKE_MESSAGE, Goal.OWNER_UNAVAILABLE_TAKE_MESSAGE}:
        owner = caller_file.owner
        lines.append(
            f"First say {first_name(owner.spoken_name)} is currently busy, then offer: "
            f"I can take a message for {owner.pronoun_object} if you want. "
            "Use only this owner first name; ask only for missing message details. "
            "Translate naturally into the caller's language."
        )
    if directive.goal in {Goal.MESSAGE_FOLLOWUP, Goal.MESSAGE_BUSY}:
        lines.append(
            "Answer any outstanding direct question before acknowledging the saved message. "
            "A question about when the owner will call requires an explicit no-time-guarantee "
            "answer, not just another promise to pass the request on. Then finish with a "
            "short thank you and goodbye; do not ask another question."
        )
    if directive.goal not in _AVAILABILITY_DECIDED:
        owner = caller_file.owner
        lines.append(
            f"Whether {owner.spoken_name} can take this call isn't decided: don't say "
            f"{owner.pronoun_subject} is available, free, busy or unavailable, and don't talk "
            "about whether you know their availability. This does not forbid explaining "
            "that no callback time can be promised: that is a limit on your authority, "
            "not a statement about their schedule. Answer that timing question directly "
            "when it is relevant to your goal."
        )
    if is_final_line:
        lines.append("This is your last line in the call: finish with a short goodbye.")
    language_name = (
        "Hindi (Devanagari; English words may stay in English)"
        if language.startswith("hi")
        else "English"
    )
    lines.append(f"Reply in {language_name}.")
    return "\n".join(lines)


def _messages(transcript: Sequence[TranscriptLine]) -> tuple[ChatMessage, ...]:
    merged: list[ChatMessage] = []
    for line in transcript:
        role: Literal["user", "assistant"] = (
            "user" if line.speaker is Speaker.CALLER else "assistant"
        )
        if merged and merged[-1].role == role:
            merged[-1] = ChatMessage(role, f"{merged[-1].text} {line.text}")
        else:
            merged.append(ChatMessage(role, line.text))
    if not merged or merged[-1].role == "assistant":
        merged.append(ChatMessage("user", _SILENT_CALLER))
    if merged[0].role == "assistant":
        merged.insert(0, ChatMessage("user", "(Call connected.)"))
    return tuple(merged)


class Responder:
    def __init__(self, model: ChatModel, tracer: Tracer) -> None:
        self._model = model
        self._tracer = tracer

    async def reply(
        self,
        caller_file: CallerFile,
        transcript: Sequence[TranscriptLine],
        directive: Directive,
        *,
        is_final_line: bool,
    ) -> AsyncGenerator[str]:
        language = next(
            (line.language for line in reversed(transcript) if line.speaker is Speaker.CALLER), "en"
        )
        request = TextRequest(
            ModelRole.RESPONDER,
            system_prefix(caller_file.owner),
            _messages(transcript),
            directive_note(caller_file, directive, language, is_final_line),
            MAX_OUTPUT_TOKENS,
            _PROMPT.version,
        )
        async with self._tracer.span("responder.reply", goal=directive.goal.value) as span:
            # aclosing: when the caller stops this reply, the model's stream is closed at once,
            # so its LLM record says `cancelled` instead of waiting for garbage collection.
            try:
                async with contextlib.aclosing(self._model.stream_text(request)) as stream:
                    async for chunk in stream:
                        yield chunk
            except ModelFailure as failure:
                # Raised, never replaced by fallback text: the speech supervisor reports it, and
                # the floor decides whether to speak the goal's template (runtime design §6.5).
                span.error(f"{failure.result}: {failure}")
                raise
