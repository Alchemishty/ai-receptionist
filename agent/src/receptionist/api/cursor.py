"""The keyset cursor the call lists share (/api/traces, /api/calls): "<started_at>|<call_id>"."""

from __future__ import annotations

from datetime import datetime

from receptionist.core.ids import CallId

_CURSOR_SEPARATOR = "|"


def format_cursor(started_at: datetime, call_id: CallId) -> str:
    return f"{started_at.isoformat()}{_CURSOR_SEPARATOR}{call_id}"


def parse_cursor(cursor: str) -> tuple[datetime, CallId]:
    """`"<started_at ISO>|<call_id>"` as given in `next_before`; raises ValueError naming
    `before`. A naive time passes here and is refused by the list filter."""
    started_at_text, separator, call_id = cursor.partition(_CURSOR_SEPARATOR)
    problem = ValueError(f"before: expected '<started_at ISO>|<call_id>', got {cursor!r}")
    if not separator or not call_id:
        raise problem
    try:
        started_at = datetime.fromisoformat(started_at_text)
    except ValueError as error:
        raise problem from error
    return started_at, CallId(call_id)
