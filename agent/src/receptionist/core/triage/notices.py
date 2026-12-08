"""Owner notices decided when a call ends (spec §7.5): one call notice at most, plus the
automatic mode step's notice. Pure; keys are deterministic, so a retried finish is a no-op."""

from __future__ import annotations

from dataclasses import dataclass

from receptionist.core.ids import CallId
from receptionist.core.message import UNKNOWN_CALLER
from receptionist.core.models import EndedBy, Resolution
from receptionist.core.triage.mode import ModeStep, NoStep, StepToBusy, SuggestDnd
from receptionist.core.triage.types import (
    HoldEnd,
    MessageBrief,
    NoticeChoice,
    NoticeKind,
    SavedMessage,
)


@dataclass(frozen=True)
class OwnerNotice:
    notice_key: str
    kind: NoticeKind
    text: str
    number_e164: str | None
    flags: tuple[str, ...]
    brief: MessageBrief | None
    options: tuple[NoticeChoice, ...]


@dataclass(frozen=True)
class EndFacts:
    call_id: CallId
    resolution: Resolution
    ended_by: EndedBy
    reached_ring: bool
    hold_end: HoldEnd | None
    message: SavedMessage | None
    flags: tuple[str, ...]  # red flags only
    missing: frozenset[str]  # caller-file facts that were late or failed
    number_e164: str | None
    used_grant_of: CallId | None
    card_text: str | None  # the handoff card's one-line summary, when the owner was rung
    context_brief: MessageBrief | None = None  # learned facts, not a promise to save a message


@dataclass(frozen=True)
class NoticeOutcome:
    notices: tuple[OwnerNotice, ...]
    supersedes_call_id: CallId | None  # that call's unseen notices are merged into this one


_ANSWERED = frozenset({HoldEnd.CONNECTED, HoldEnd.OWNER_DECLINED})
# Calls the agent settled itself: the owner still gets a notice with what was learned
# (scoring.md: "Handled and declined calls produce post-call notices").
_HANDLED_OUTCOMES = {
    Resolution.DECLINED: "Declined call",
    Resolution.DELIVERY_RESOLVED: "Handled delivery",
    Resolution.DELIVERY_INSTRUCTIONS_GIVEN: "Gave delivery instructions",
    Resolution.RESOLVED: "Handled call, nothing to pass on",
}


def _caller(facts: EndFacts) -> str:
    """Who called: the brief's name, else the card's label, else the number. A brief that
    knows no name ("An unknown caller") gives way to the number."""
    if facts.message is not None and facts.message.brief.who != UNKNOWN_CALLER:
        return facts.message.brief.who
    if facts.card_text:
        return facts.card_text
    return facts.number_e164 or "a withheld number"


def _said(brief: MessageBrief) -> str:
    """ ": what they said. Call back on N." (each part only if known)."""
    what = f": {brief.what}" if brief.what else ""
    callback = f" Call back on {brief.callback_e164}." if brief.callback_e164 else ""
    return f"{what}.{callback}"


def _brief_text(brief: MessageBrief) -> str:
    what = f": {brief.what}" if brief.what else ""
    callback = f" Call back on {brief.callback_e164}." if brief.callback_e164 else ""
    return f"{brief.who}{what}.{callback}"


def call_notices(facts: EndFacts) -> NoticeOutcome:
    """One call notice: saved message, missed ring, error/degraded check, then flags."""
    key = f"{facts.call_id}:call"
    brief = facts.message.brief if facts.message is not None else facts.context_brief

    def notice(kind: NoticeKind, text: str) -> OwnerNotice:
        return OwnerNotice(key, kind, text, facts.number_e164, facts.flags, brief, ())

    chosen: OwnerNotice | None = None
    if facts.message is not None and brief is not None:
        chosen = notice(NoticeKind.MESSAGE, f"Message: {_brief_text(brief)}")
    elif facts.reached_ring and facts.hold_end not in _ANSWERED:
        said = _said(brief) if brief is not None else "."
        text = f"Missed call from {_caller(facts)}{said}"
        chosen = notice(NoticeKind.MISSED_CALL, text)
    elif facts.ended_by is EndedBy.ERROR:
        chosen = notice(
            NoticeKind.ERROR,
            f"A call from {_caller(facts)}: this call ended on an error on my side.",
        )
    elif facts.missing:
        chosen = notice(
            NoticeKind.ERROR,
            f"A call from {_caller(facts)}: I couldn't check this caller's history.",
        )
    elif facts.flags:
        chosen = notice(
            NoticeKind.FLAGGED,
            f"A call from {_caller(facts)} was flagged: {', '.join(facts.flags)}.",
        )
    if chosen is None and facts.resolution in _HANDLED_OUTCOMES:
        outcome = _HANDLED_OUTCOMES[facts.resolution]
        detail = _brief_text(brief) if brief is not None else _caller(facts)
        chosen = notice(NoticeKind.SYSTEM, f"{outcome}: {detail}")
    notices = (chosen,) if chosen is not None else ()
    # A callback merges the earlier call's notice into its own, or the owner took it; with
    # neither, the earlier notice stays (never miss an important call silently).
    merges = bool(notices) or facts.hold_end is HoldEnd.CONNECTED
    return NoticeOutcome(notices, facts.used_grant_of if merges else None)


def mode_notices(step: ModeStep, call_id: CallId) -> tuple[OwnerNotice, ...]:
    key = f"{call_id}:mode"
    match step:
        case StepToBusy(expires_at):
            text = (
                "You declined calls in quick succession, so I've set you to Busy until "
                f"{expires_at:%H:%M} UTC. Keep it, or revert to Normal?"
            )
            options = (NoticeChoice.KEEP, NoticeChoice.REVERT)
            return (
                OwnerNotice(
                    key,
                    NoticeKind.MODE_CHANGED,
                    text,
                    None,
                    (),
                    None,
                    options,
                ),
            )
        case SuggestDnd():
            text = "You're declining calls while Busy. Switch to Do Not Disturb?"
            options = (NoticeChoice.SWITCH_TO_DND, NoticeChoice.DISMISS)
            return (
                OwnerNotice(
                    key,
                    NoticeKind.MODE_SUGGESTION,
                    text,
                    None,
                    (),
                    None,
                    options,
                ),
            )
        case NoStep():
            return ()
