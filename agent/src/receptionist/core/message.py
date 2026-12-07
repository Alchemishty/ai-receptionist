"""The one-note message brief, assembled in code from the screened claims (Decision 1)."""

from __future__ import annotations

from collections.abc import Sequence

from receptionist.core.config import PolicyConfig
from receptionist.core.identity.canonical import CanonicalClaim, CanonicalName
from receptionist.core.models import CallerFile
from receptionist.core.phone import callback_e164
from receptionist.core.triage.types import MessageBrief

UNKNOWN_CALLER = "An unknown caller"


def _said(name: CanonicalName) -> str:
    return " ".join(token.surface for token in name.tokens)


def _who(caller_file: CallerFile, history: Sequence[CanonicalClaim]) -> str:
    if caller_file.contact is not None:
        return caller_file.contact.display_name
    named = next((c for c in reversed(history) if c.name is not None), None)
    company = next((c.org for c in reversed(history) if c.org is not None), None)
    if named is not None and named.name is not None:
        surname = f" {_said(named.surname)}" if named.surname is not None else ""
        from_company = f" from {company.surface}" if company is not None else ""
        return f"{_said(named.name)}{surname}{from_company}"
    if company is not None:
        return company.surface
    return UNKNOWN_CALLER


def brief_from(
    caller_file: CallerFile, claims_history: Sequence[CanonicalClaim], config: PolicyConfig
) -> MessageBrief:
    """Who called, what they said (the newest confident purpose), and the number to call
    back: the newest valid spoken number, else the calling number (None if withheld)."""
    what = next(
        (
            c.intent.purpose_summary
            for c in reversed(claims_history)
            if c.intent.purpose_confidence >= config.purpose_confidence_min
            and c.intent.purpose_summary
        ),
        "",
    )
    spoken = next(
        (
            number
            for c in reversed(claims_history)
            if c.intent.callback_digits
            and (number := callback_e164(c.intent.callback_digits)) is not None
        ),
        None,
    )
    return MessageBrief(_who(caller_file, claims_history), what, spoken or caller_file.number_e164)


def is_complete(brief: MessageBrief) -> bool:
    """A stated request can be passed on even when the caller withholds their number."""
    return bool(brief.what)
