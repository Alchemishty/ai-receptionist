"""Per-call context (call id, config version, write sink, turn) for logs and records, via
contextvars."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import structlog

from receptionist.brain.ports.call_runtime import WriteSink
from receptionist.core.ids import CallId

current_call_id: ContextVar[CallId | None] = ContextVar("current_call_id", default=None)
current_config_version: ContextVar[str | None] = ContextVar("current_config_version", default=None)
current_write_sink: ContextVar[WriteSink | None] = ContextVar("current_write_sink", default=None)
"""The call's write queue (runtime design §7.6). The call actor binds it (`bind_call`) around
everything the call does, so every task of the call inherits it. Unset outside a call
(imports, post-call), where adapters keep their own background writes."""


@contextmanager
def bind_call(
    call_id: CallId, config_version: str, write_sink: WriteSink | None = None
) -> Iterator[None]:
    """Bind the call to logs and records. The trace id is the call id (spec §9). A live call
    passes its write queue as `write_sink`; post-call and other work outside a call don't."""
    token = current_call_id.set(call_id)
    version_token = current_config_version.set(config_version)
    sink_token = current_write_sink.set(write_sink) if write_sink is not None else None
    with structlog.contextvars.bound_contextvars(
        call_id=call_id, trace_id=call_id, config_version=config_version
    ):
        try:
            yield
        finally:
            current_call_id.reset(token)
            current_config_version.reset(version_token)
            if sink_token is not None:
                current_write_sink.reset(sink_token)


@contextmanager
def bind_turn(turn_index: int) -> Iterator[None]:
    with structlog.contextvars.bound_contextvars(turn_index=turn_index):
        yield
