"""Serialise domain events to a kind and a JSON-safe payload for the event log, and back.

The kind is the event's class name (`"CallerFileReady"`), so post-call keeps reading the log
it reads today. Decoding is registry based, keyed by module-qualified class name; a stored
kind resolves to the call events in `core/call/events.py`. A field whose type is a union
of dataclasses (an utterance's end reason, a speech failure's cause) is written with a `type`
tag naming the member.
"""

from __future__ import annotations

import dataclasses
import functools
import types
import typing
from collections.abc import Mapping
from datetime import datetime
from enum import Enum

from receptionist.core.call import events as call_events
from receptionist.core.identity.canonical import Intent
from receptionist.core.models import Claims

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None

_TYPE_TAG = "type"
_LOG_FIELDS = ("event_id", "occurred_at")  # stored in their own columns, not in the payload


def _qualified_name(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _union_members(alias: typing.TypeAliasType) -> tuple[type, ...]:
    return tuple(member for member in typing.get_args(alias.__value__))


_TAGGED_TYPES: frozenset[type] = frozenset(
    (
        *_union_members(call_events.UtteranceEndReason),
        *_union_members(call_events.SpeechFailureCause),
    )
)
# Fields each prompt version added, oldest first: a payload recorded before it can't be
# replayed (replay supports calls recorded with the same prompt version only).
_CLAIM_FIELDS_BY_PROMPT: tuple[tuple[str, frozenset[str]], ...] = (
    ("extract_claims_v3", frozenset({"urgency", "needs_owner"})),
    ("extract_claims_v4", frozenset({"is_closing_acknowledgement"})),
    (
        "extract_claims_v5",
        frozenset(
            {
                "emergency_severity",
                "has_concrete_reason",
                "sales_pitch",
                "abuse_or_threat_only",
                "identity_refused",
                "reason_refused",
                "company_category",
            }
        ),
    ),
    (
        "extract_claims_v8",
        frozenset(
            {
                "requested_person",
                "requested_person_known",
                "declined_message",
                "wants_callback",
                "caller_said_goodbye",
            }
        ),
    ),
    ("extract_claims_v9", frozenset({"asked_to_be_connected"})),
    ("extract_claims_v10", frozenset({"request_resolved", "message_requested"})),
)
_ADDED_BY_PROMPT: dict[type, tuple[tuple[str, frozenset[str]], ...]] = {
    Claims: _CLAIM_FIELDS_BY_PROMPT,
    Intent: _CLAIM_FIELDS_BY_PROMPT,
}
# Event fields added after rows were stored: an older payload without one decodes to the
# field's default. Listed one by one, so every other missing field still fails loudly.
_ADDED_WITH_DEFAULT: dict[type, frozenset[str]] = {
    call_events.ScreeningCompleted: frozenset({"plan"}),
    call_events.CallerSpeechEnded: frozenset({"without_words"}),
    Claims: frozenset({"delivery_dropoff_requested"}),
    Intent: frozenset({"delivery_dropoff_requested"}),
}
_EVENT_REGISTRY: dict[str, type] = {
    _qualified_name(cls): cls for cls in _union_members(call_events.Event)
}


# --- Encoding ---------------------------------------------------------------------------


def _to_json(value: object) -> JsonValue:
    if isinstance(value, Enum):
        return _to_json(value.value)
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        encoded: dict[str, JsonValue] = {}
        if type(value) in _TAGGED_TYPES:
            encoded[_TYPE_TAG] = type(value).__name__
        for f in dataclasses.fields(value):
            encoded[f.name] = _to_json(getattr(value, f.name))
        return encoded
    if isinstance(value, frozenset | set):
        return sorted((_to_json(v) for v in value), key=str)
    if isinstance(value, tuple | list):
        return [_to_json(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _to_json(v) for k, v in value.items()}
    raise TypeError(f"cannot serialise {type(value).__name__} in an event payload")


def encode_event(event: call_events.Event) -> tuple[str, dict[str, JsonValue]]:
    payload = {
        f.name: _to_json(getattr(event, f.name))
        for f in dataclasses.fields(event)
        if f.name not in _LOG_FIELDS
    }
    return type(event).__name__, payload


# --- Decoding ---------------------------------------------------------------------------


class _KeywordConstructor(typing.Protocol):
    """A dataclass seen as a constructor taking its fields by keyword."""

    def __call__(self, **fields: object) -> object: ...


class _DecodeError(Exception):
    """A payload value that doesn't fit its field; `path` names the field."""

    def __init__(self, path: str, problem: str) -> None:
        super().__init__(f"{path}: {problem}")
        self.path = path
        self.problem = problem


def decode_event(
    kind: str,
    payload: Mapping[str, object],
    *,
    event_id: str,
    occurred_at: datetime | None,
) -> call_events.Event:
    """Rebuild a call event from its stored row: kind, payload and the two log columns.

    `event_id` and `occurred_at` are required so a replayed event keeps its identity and its
    time; they live in their own columns, not in the payload. Raises `ValueError` naming the
    kind, and the field, when the kind is unknown or the payload doesn't fit the event.
    """
    cls = _EVENT_REGISTRY.get(f"{call_events.__name__}.{kind}")
    if cls is None:
        raise ValueError(f"cannot decode event kind {kind!r}: not a call event")
    try:
        event = _dataclass_from_json(
            cls,
            payload,
            path="",
            optional_fields=_LOG_FIELDS,
            log_columns={"event_id": event_id, "occurred_at": occurred_at},
        )
    except _DecodeError as error:
        problem = f"cannot decode {kind} event: field {error.path}: {error.problem}"
        raise ValueError(problem) from None
    return typing.cast(call_events.Event, event)


@functools.cache
def _field_types(cls: type) -> dict[str, object]:
    return dict(typing.get_type_hints(cls))


def _object_path(path: str, cls: type) -> str:
    """The object's own field path for an error: `path` is its fields' prefix (`a.b.`), so the
    trailing dot is dropped; the top-level event has no path and is named by its class."""
    return path.removesuffix(".") or cls.__name__


def _dataclass_from_json(
    cls: type,
    value: object,
    path: str,
    optional_fields: tuple[str, ...] = (),
    log_columns: Mapping[str, object] | None = None,
) -> object:
    if not isinstance(value, Mapping):
        raise _DecodeError(_object_path(path, cls), f"expected an object, got {_kind_of(value)}")
    field_types = _field_types(cls)
    expected = {f.name for f in dataclasses.fields(cls) if f.name not in optional_fields}
    given = {str(k) for k in value if k != _TYPE_TAG}
    if missing := expected - given - _ADDED_WITH_DEFAULT.get(cls, frozenset()):
        problem = f"missing {sorted(missing)}"
        predates = _predated_prompt(cls, missing)
        if predates is not None:
            problem += f": the event predates {predates} (replay needs the same prompt version)"
        raise _DecodeError(_object_path(path, cls), problem)
    if unexpected := given - expected:
        raise _DecodeError(_object_path(path, cls), f"unexpected {sorted(unexpected)}")
    arguments = {  # field order, so the first error reported is always the same one
        name: _from_json(value[name], field_types[name], f"{path}{name}")
        for name in (f.name for f in dataclasses.fields(cls))
        if name in expected and name in given
    }
    return typing.cast(_KeywordConstructor, cls)(**arguments, **(log_columns or {}))


def _predated_prompt(cls: type, missing: set[str]) -> str | None:
    """The oldest prompt version that added one of the `missing` fields, when every missing
    field was added by a prompt version; otherwise None (the payload is simply incomplete)."""
    versions = _ADDED_BY_PROMPT.get(cls, ())
    if not missing <= {field for _, fields in versions for field in fields}:
        return None
    return next(prompt for prompt, fields in versions if fields & missing)


def _from_json(value: object, hint: object, path: str) -> object:
    if isinstance(hint, typing.TypeAliasType):
        return _from_json(value, hint.__value__, path)
    if isinstance(hint, typing.NewType):
        return _from_json(value, hint.__supertype__, path)
    origin = typing.get_origin(hint)
    if origin is types.UnionType or origin is typing.Union:
        return _union_from_json(value, typing.get_args(hint), path)
    if origin is tuple:
        return tuple(_items_from_json(value, typing.get_args(hint)[0], path))
    if origin is frozenset:
        return frozenset(_items_from_json(value, typing.get_args(hint)[0], path))
    if origin is Mapping:
        key_hint, value_hint = typing.get_args(hint)
        if not isinstance(value, Mapping):
            raise _DecodeError(path, f"expected an object, got {_kind_of(value)}")
        return {
            _from_json(k, key_hint, f"{path}.{k}"): _from_json(v, value_hint, f"{path}.{k}")
            for k, v in value.items()
        }
    if hint is type(None):
        if value is not None:
            raise _DecodeError(path, f"expected null, got {_kind_of(value)}")
        return None
    if not isinstance(hint, type):
        raise _DecodeError(path, f"unsupported field type {hint!r}")
    if issubclass(hint, Enum):
        try:
            return hint(value)
        except ValueError:
            raise _DecodeError(path, f"{value!r} is not a {hint.__name__}") from None
    if dataclasses.is_dataclass(hint):
        return _dataclass_from_json(hint, value, f"{path}.")
    return _scalar_from_json(value, hint, path)


def _union_from_json(value: object, members: tuple[object, ...], path: str) -> object:
    if value is None and type(None) in members:
        return None
    options = [m for m in members if m is not type(None)]
    if len(options) == 1:
        return _from_json(value, options[0], path)
    if not isinstance(value, Mapping) or not isinstance(value.get(_TYPE_TAG), str):
        raise _DecodeError(path, f"expected an object with a {_TYPE_TAG!r} tag")
    tag = value[_TYPE_TAG]
    for option in options:
        if isinstance(option, type) and option.__name__ == tag:
            return _dataclass_from_json(option, value, f"{path}.")
    raise _DecodeError(path, f"{_TYPE_TAG} {tag!r} is not one of {_names(options)}")


def _items_from_json(value: object, item_hint: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise _DecodeError(path, f"expected a list, got {_kind_of(value)}")
    return [_from_json(item, item_hint, f"{path}[{i}]") for i, item in enumerate(value)]


def _scalar_from_json(value: object, hint: type, path: str) -> object:
    if hint is bool:
        if isinstance(value, bool):
            return value
    elif hint is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    elif hint is float:
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    elif hint is str:
        if isinstance(value, str):
            return value
    else:
        raise _DecodeError(path, f"unsupported field type {hint.__name__}")
    raise _DecodeError(path, f"expected {hint.__name__}, got {_kind_of(value)}")


def _kind_of(value: object) -> str:
    return "null" if value is None else type(value).__name__


def _names(options: list[object]) -> list[str]:
    return [o.__name__ if isinstance(o, type) else repr(o) for o in options]
