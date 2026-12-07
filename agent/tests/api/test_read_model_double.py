"""StaticCallReadModel must page and filter like PostgresCallReadModel, or route tests lie."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from receptionist.brain.ports.read_model import CallListFilter, LabelFilter
from receptionist.brain.ports.storage import Verdict
from receptionist.core.ids import CallId
from receptionist.core.models import Resolution
from tests.api.read_model_double import StaticCallReadModel, call_trace, trace_label

T0 = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


async def test_keyset_pages_break_started_at_ties_by_call_id() -> None:
    """Fails if the double's paging differs from the adapter's on calls sharing a started_at."""
    reader = StaticCallReadModel(
        [
            call_trace("call-a", T0),
            call_trace("call-b", T0),
            call_trace("call-c", T0 - timedelta(hours=1)),
        ]
    )
    first = await reader.list_calls(CallListFilter(limit=2))
    assert [r.call_id for r in first.rows] == ["call-b", "call-a"]
    assert first.next_before == (T0, CallId("call-a"))
    second = await reader.list_calls(CallListFilter(limit=2, before=first.next_before))
    assert [r.call_id for r in second.rows] == ["call-c"]
    assert second.next_before is None


async def test_label_filters_use_latest_label() -> None:
    """Fails if the double matches a relabelled fail→pass call on the fail filter."""
    relabelled = call_trace(
        "call-relabelled",
        T0,
        labels=[
            trace_label("call-relabelled", Verdict.FAIL, T0),
            trace_label("call-relabelled", Verdict.PASS, T0 + timedelta(minutes=1)),
        ],
    )
    fresh = call_trace("call-fresh", T0 - timedelta(minutes=1))
    reader = StaticCallReadModel([relabelled, fresh])

    async def ids(label: LabelFilter) -> list[str]:
        return [r.call_id for r in (await reader.list_calls(CallListFilter(label=label))).rows]

    assert await ids(LabelFilter.FAIL) == []
    assert await ids(LabelFilter.PASS) == ["call-relabelled"]
    assert await ids(LabelFilter.UNLABELLED) == ["call-fresh"]


async def test_field_and_time_filters() -> None:
    """Fails if the double ignores a filter or treats the window as anything but [from, to)."""
    reader = StaticCallReadModel(
        [
            call_trace("call-blocked", T0, resolution=Resolution.BLOCKED),
            call_trace(
                "call-voice",
                T0 + timedelta(hours=1),
                category="delivery",
                config_version="v+voice-1",
            ),
            call_trace("call-late", T0 + timedelta(hours=2)),
        ]
    )

    async def ids(filters: CallListFilter) -> list[str]:
        return [r.call_id for r in (await reader.list_calls(filters)).rows]

    assert await ids(CallListFilter(resolution=Resolution.BLOCKED)) == ["call-blocked"]
    assert await ids(CallListFilter(category="delivery")) == ["call-voice"]
    assert await ids(CallListFilter(config_version="v+voice-1")) == ["call-voice"]
    window = CallListFilter(started_from=T0, started_to=T0 + timedelta(hours=2))
    assert await ids(window) == ["call-voice", "call-blocked"]


async def test_unknown_call_raises_key_error_naming_it() -> None:
    """Fails if the double hides a missing call that the adapter reports as KeyError."""
    reader = StaticCallReadModel([call_trace("call-a", T0)])
    assert (await reader.call_trace(CallId("call-a"))).call.call_id == "call-a"
    with pytest.raises(KeyError, match="call-missing"):
        await reader.call_trace(CallId("call-missing"))
