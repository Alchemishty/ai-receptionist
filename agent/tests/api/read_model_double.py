"""StaticCallReadModel: an in-memory CallReadModel for the API route tests.

It applies the Postgres adapter's ordering (`started_at DESC, call_id DESC`), filters and
keyset cursor in Python, so route tests see the same pages the real reader would return.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from receptionist.brain.ports.read_model import (
    ActiveRing,
    CallListFilter,
    CallListPage,
    CallListRow,
    CallTrace,
    CallTranscript,
    LabelFilter,
    PickerContact,
    ReviewCaller,
    check_recent_notices_args,
)
from receptionist.brain.ports.storage import (
    DecisionRecord,
    EntryPoint,
    StoredNotice,
    TraceLabel,
    Verdict,
)
from receptionist.core.ids import CallId, NumberE164


class StaticCallReadModel:
    def __init__(
        self,
        traces: Sequence[CallTrace] = (),
        *,
        rings: Sequence[ActiveRing] = (),
        notices: Sequence[StoredNotice] = (),
        contacts: Sequence[PickerContact] = (),
        transcripts: Sequence[CallTranscript] = (),
        worker_heartbeats: Sequence[tuple[str, datetime]] = (),  # (agent name, last seen)
        review_callers: Sequence[ReviewCaller] = (),
    ) -> None:
        self._review_callers = {caller.call_id: caller for caller in review_callers}
        self._traces = {trace.call.call_id: trace for trace in traces}
        self._rings = tuple(rings)
        self._notices = tuple(notices)
        self._contacts = tuple(contacts)
        self._transcripts = {transcript.call_id: transcript for transcript in transcripts}
        self._heartbeats = tuple(worker_heartbeats)

    async def review_callers(self, call_ids: Sequence[CallId]) -> dict[CallId, ReviewCaller]:
        return {i: self._review_callers[i] for i in call_ids if i in self._review_callers}

    async def worker_last_seen(self, agent_name: str) -> datetime | None:
        seen = [at for name, at in self._heartbeats if name == agent_name]
        return max(seen) if seen else None

    async def contacts_for_picker(self) -> tuple[PickerContact, ...]:
        return tuple(
            sorted(
                (replace(c, numbers_e164=tuple(sorted(c.numbers_e164))) for c in self._contacts),
                key=lambda c: (c.display_name.lower(), c.contact_id),
            )
        )

    async def call_transcript(self, call_id: CallId) -> CallTranscript:
        transcript = self._transcripts.get(call_id)
        if transcript is None:
            raise KeyError(f"no call with id {call_id}")
        latest: dict[int, DecisionRecord] = {}
        for decision in sorted(transcript.decisions, key=lambda d: d.decision_seq):
            latest[decision.turn_index] = decision
        return replace(
            transcript,
            turns=tuple(sorted(transcript.turns, key=lambda t: t.turn_seq)),
            decisions=tuple(latest[index] for index in sorted(latest)),
        )

    async def recent_notices(self, seen_since: datetime, limit: int) -> tuple[StoredNotice, ...]:
        check_recent_notices_args(seen_since, limit)
        matching = (
            notice
            for notice in self._notices
            if notice.superseded_at is None
            and (notice.seen_at is None or notice.seen_at > seen_since)
        )
        ordered = sorted(matching, key=lambda n: (n.created_at, n.notice_id), reverse=True)
        return tuple(ordered[:limit])

    async def active_rings(self, since: datetime) -> tuple[ActiveRing, ...]:
        if since.utcoffset() is None:
            raise ValueError("since: expected timezone-aware UTC timestamp")
        return tuple(
            sorted(
                (ring for ring in self._rings if ring.created_at > since),
                key=lambda ring: (ring.created_at, ring.ring_id),
                reverse=True,
            )
        )

    async def list_calls(self, filters: CallListFilter) -> CallListPage:
        matching = sorted(
            (trace for trace in self._traces.values() if _matches(trace, filters)),
            key=lambda trace: (trace.call.started_at, trace.call.call_id),
            reverse=True,
        )
        page = tuple(trace.call for trace in matching[: filters.limit])
        has_more = len(matching) > filters.limit
        next_before = (page[-1].started_at, page[-1].call_id) if has_more else None
        return CallListPage(page, next_before)

    async def call_trace(self, call_id: CallId) -> CallTrace:
        try:
            return self._traces[call_id]
        except KeyError:
            raise KeyError(f"no call with id {call_id}") from None


def _matches(trace: CallTrace, filters: CallListFilter) -> bool:
    call = trace.call
    return (
        (filters.resolution is None or call.resolution == filters.resolution)
        and (filters.category is None or call.category == filters.category)
        and (filters.entry_point is None or call.entry_point == filters.entry_point)
        and (filters.config_version is None or call.config_version == filters.config_version)
        and (filters.started_from is None or call.started_at >= filters.started_from)
        and (filters.started_to is None or call.started_at < filters.started_to)
        and (filters.before is None or (call.started_at, call.call_id) < filters.before)
        and _label_matches(trace, call, filters.label)
    )


def _label_matches(trace: CallTrace, call: CallListRow, label: LabelFilter | None) -> bool:
    match label:
        case None:
            return True
        case LabelFilter.UNLABELLED:
            return not trace.labels
        case LabelFilter.PASS | LabelFilter.FAIL:
            return call.latest_label is not None and call.latest_label.verdict.value == label.value
        case LabelFilter.HAS_FAIL:
            latest_steps: dict[object, Verdict] = {}
            for each in trace.labels:
                if each.step is not None:
                    latest_steps[each.step] = each.verdict
            verdict = call.latest_label.verdict if call.latest_label else None
            verdict_failed = verdict is Verdict.FAIL
            return verdict_failed or Verdict.FAIL in latest_steps.values()


def call_trace(
    call_id: str,
    started_at: datetime,
    *,
    labels: Sequence[TraceLabel] = (),
    **row_fields: Any,
) -> CallTrace:
    """A minimal unfinished-call trace (no turns or post-call output); `row_fields` override
    `CallListRow` fields. `latest_label` follows `labels`, as the Postgres reader's does."""
    row = CallListRow(
        call_id=CallId(call_id),
        started_at=started_at,
        ended_at=None,
        number_e164=NumberE164("+919800000001"),
        raw_number="+919800000001",
        contact_id=None,
        contact_name=None,
        resolution=None,
        ended_by=None,
        was_answered=True,
        category=None,
        summary_line=None,
        importance_score=None,
        cost_usd=None,
        config_version="triage-1+responder-haiku-4-5",
        entry_point=EntryPoint.TEXT,
        turn_count=0,
        latest_label=next((lab for lab in reversed(labels) if lab.step is None), None),
    )
    return CallTrace(
        call=replace(row, **row_fields),
        summary=None,
        entities=None,
        saved_message=None,
        importance_reasons=None,
        relationship=None,
        need=None,
        turns=(),
        decisions=(),
        events=(),
        llm_calls=(),
        spans=(),
        notices=(),
        labels=tuple(labels),
    )


def trace_label(call_id: str, verdict: Verdict, created_at: datetime) -> TraceLabel:
    return TraceLabel(
        f"label-{call_id}-{created_at.isoformat()}",
        CallId(call_id),
        verdict,
        "",
        "asha",
        created_at,
    )
